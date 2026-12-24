"""Network-isolated headless Chromium Card-to-PNG renderer.

Renders Perennote card drafts asynchronously off the FastAPI/uvicorn event loop
to exact ``1200x630`` (landscape) or ``1080x1080`` (square) PNG images verified
with Pillow, and persists the resulting PNG bytes strictly through
``MediaStoreAdapter`` alongside a workspace-scoped ``MediaAsset`` row.

Defense-in-depth isolation layers:
1. Strict Content Security Policy (CSP) injected into every rendered HTML
   document (``default-src 'none'; img-src data:; style-src 'unsafe-inline';
   script-src 'none'; connect-src 'none'; frame-src 'none'; object-src 'none';
   base-uri 'none';``).
2. JavaScript execution disabled (``java_script_enabled=False`` in Playwright
   and ``--blink-settings=scriptEnabled=false`` + CDP
   ``Emulation.setScriptExecutionDisabled`` in subprocess mode).
3. Ephemeral ``0700`` ``--user-data-dir`` created per render and removed in
   ``finally``, with ``--host-resolver-rules="MAP * ~NOTFOUND"``,
   ``--disable-extensions``, and ``--disable-background-networking``.
4. Offline mode plus route/fetch interception aborting all ``file://``,
   ``http://``, ``https://``, ``ws://``, ``wss://``, and other non-``data:``
   requests; host ``file://`` URLs are never passed to Chromium.
5. Configurable wall-clock timeout (default 20 s) with process-group
   ``SIGKILL`` / context teardown and configurable ``asyncio.Semaphore``
   concurrency cap (default 2).
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import os
import re
import secrets
import shutil
import signal
import struct
import tempfile
import weakref
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from PIL import Image, UnidentifiedImageError
from sqlalchemy import select

from . import card_renderer
from . import config as cfg_mod
from . import mailer
from .db_session import WorkspaceScopedSession
from .media_store import MediaStoreAdapter
from .models import CardDraft, MediaAsset, Workspace, new_id, utc_now

SUPPORTED_PNG_SIZES: dict[str, tuple[int, int]] = {
    "1200x630": (1200, 630),
    "1080x1080": (1080, 1080),
}
DEFAULT_PNG_SIZE = "1200x630"
DEFAULT_PNG_TIMEOUT_SECONDS = 20.0
DEFAULT_PNG_MAX_CONCURRENCY = 2
PNG_RENDER_ASSET_KIND = "png_render"

STRICT_PNG_CSP = (
    "default-src 'none'; "
    "img-src data:; "
    "style-src 'unsafe-inline'; "
    "script-src 'none'; "
    "connect-src 'none'; "
    "frame-src 'none'; "
    "object-src 'none'; "
    "base-uri 'none';"
)

_ISOLATION_CHROMIUM_ARGS: tuple[str, ...] = (
    "--host-resolver-rules=MAP * ~NOTFOUND",
    "--disable-extensions",
    "--disable-background-networking",
    "--disable-sync",
    "--disable-translate",
    "--disable-default-apps",
    "--disable-component-update",
    "--disable-domain-reliability",
    "--metrics-recording-only",
    "--mute-audio",
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-gpu",
    "--blink-settings=scriptEnabled=false",
)

_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
_WS_MAGIC_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class PngRenderError(RuntimeError):
    """Base error raised when isolated Card-to-PNG rendering fails."""


class PngRenderTimeoutError(PngRenderError, TimeoutError):
    """Raised when a Card-to-PNG render exceeds its configured wall-clock timeout."""


class ChromiumNotFoundError(PngRenderError):
    """Raised when no Chromium or Chrome executable can be discovered on the host."""


def parse_png_size(size: str | None) -> tuple[str, int, int]:
    """Validate and resolve a PNG size preset (``1200x630`` or ``1080x1080``)."""
    clean = str(size or DEFAULT_PNG_SIZE).strip().lower()
    dims = SUPPORTED_PNG_SIZES.get(clean)
    if dims is None:
        allowed = ", ".join(sorted(SUPPORTED_PNG_SIZES.keys()))
        raise ValueError(f"Unsupported PNG size {size!r}; expected one of: {allowed}.")
    return clean, dims[0], dims[1]


def sanitize_png_filename(slug: str | None, size_label: str) -> str:
    """Build a safe download filename for a rendered card PNG."""
    raw = str(slug or "card").strip().lower()
    cleaned = _SAFE_FILENAME_RE.sub("-", raw).strip(".-_") or "card"
    cleaned = cleaned[:64]
    return f"perennote-{cleaned}-{size_label}.png"


def _is_executable_file(path: Path) -> bool:
    try:
        return path.is_file() and os.access(path, os.X_OK)
    except OSError:
        return False


def discover_chromium_executable(explicit_path: str | Path | None = None) -> Path:
    """Discover a Chromium/Chrome binary without requiring Playwright at runtime.

    Search order:
    1. ``explicit_path`` argument (if given)
    2. ``PERENNOTE_CHROMIUM_PATH`` environment variable
    3. Playwright's bundled Chromium (if ``playwright`` is installed and the binary exists)
    4. ``/snap/bin/chromium``
    5. Standard system Chromium/Chrome paths and ``PATH`` lookup
    """
    candidates: list[Path] = []

    if explicit_path:
        candidates.append(Path(explicit_path).expanduser())

    env_path = (os.environ.get("PERENNOTE_CHROMIUM_PATH") or "").strip()
    if env_path:
        candidates.append(Path(env_path).expanduser())

    # Check Playwright's bundled browser cache if present on disk without launching Playwright.
    try:
        cache_root = Path(
            os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or (Path.home() / ".cache" / "ms-playwright")
        )
        if cache_root.is_dir():
            for pattern in (
                "chromium-*/chrome-linux*/chrome",
                "chromium_headless_shell-*/chrome-linux*/headless_shell",
                "chromium-*/chrome-mac*/Chromium.app/Contents/MacOS/Chromium",
                "chromium_headless_shell-*/chrome-mac*/chrome-headless-shell",
            ):
                for found in sorted(cache_root.glob(pattern), reverse=True):
                    candidates.append(found)
    except OSError:
        pass

    for system_path in (
        Path("/snap/bin/chromium"),
        Path("/usr/bin/chromium"),
        Path("/usr/bin/chromium-browser"),
        Path("/usr/bin/google-chrome"),
        Path("/usr/bin/google-chrome-stable"),
    ):
        candidates.append(system_path)

    for binary_name in ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable"):
        resolved = shutil.which(binary_name)
        if resolved:
            candidates.append(Path(resolved))

    seen: set[str] = set()
    for candidate in candidates:
        key = str(candidate)
        if key in seen:
            continue
        seen.add(key)
        if _is_executable_file(candidate):
            return candidate

    raise ChromiumNotFoundError(
        "No headless Chromium executable found. Set PERENNOTE_CHROMIUM_PATH, "
        "install Playwright Chromium, or install system chromium/google-chrome."
    )


def inject_isolation_csp(
    html_doc: str,
    *,
    width: int,
    height: int,
    apply_card_stage: bool = True,
) -> str:
    """Inject the strict isolation CSP meta tag and optional social-card framing styles."""
    csp_tag = f'<meta http-equiv="Content-Security-Policy" content="{STRICT_PNG_CSP}">'
    stage_css = ""
    if apply_card_stage:
        stage_css = (
            "<style>"
            f"html, body {{ width: {width}px !important; height: {height}px !important; "
            "margin: 0 !important; padding: 0 !important; overflow: hidden !important; }"
            "body > table { width: 100% !important; min-height: 100% !important; }"
            ".outer-cell { padding: 24px !important; vertical-align: middle !important; }"
            f".card-shell {{ max-width: {min(width - 80, 820)}px !important; margin: 0 auto !important; }}"
            "</style>"
        )

    injection = csp_tag + stage_css
    head_match = re.search(r"<head\b[^>]*>", html_doc, flags=re.IGNORECASE)
    if head_match:
        insert_at = head_match.end()
        return html_doc[:insert_at] + "\n" + injection + "\n" + html_doc[insert_at:]

    html_match = re.search(r"<html\b[^>]*>", html_doc, flags=re.IGNORECASE)
    if html_match:
        insert_at = html_match.end()
        return (
            html_doc[:insert_at]
            + f"\n<head><meta charset=\"utf-8\">{injection}</head>\n"
            + html_doc[insert_at:]
        )

    return f"<!DOCTYPE html><html><head><meta charset=\"utf-8\">{injection}</head><body>{html_doc}</body></html>"


def verify_png_bytes(png_bytes: bytes, *, expected_width: int, expected_height: int) -> tuple[int, int]:
    """Verify with Pillow that ``png_bytes`` is a valid PNG matching the exact requested dimensions."""
    if not png_bytes:
        raise PngRenderError("Headless Chromium produced empty PNG output.")
    try:
        with Image.open(io.BytesIO(png_bytes)) as img:
            img.load()
            if (img.format or "").upper() != "PNG":
                raise PngRenderError(f"Expected PNG output, got {img.format!r}.")
            width, height = img.size
            if (width, height) != (expected_width, expected_height):
                raise PngRenderError(
                    f"Rendered PNG dimensions {width}x{height} do not match "
                    f"requested {expected_width}x{expected_height}."
                )
            return width, height
    except UnidentifiedImageError as exc:
        raise PngRenderError("Rendered output is not a valid PNG image.") from exc


def _is_allowed_render_url(url: str) -> bool:
    """Permit only inline ``data:`` and ``about:`` URLs during isolated rendering."""
    lower = (url or "").strip().lower()
    return lower.startswith("data:") or lower.startswith("about:")


def _kill_process_group(proc: asyncio.subprocess.Process | None) -> None:
    if proc is None or proc.returncode is not None:
        return
    try:
        pgid = os.getpgid(proc.pid)
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except (ProcessLookupError, OSError):
            pass


# ---------------------------------------------------------------------------
# Minimal stdlib RFC 6455 asyncio WebSocket client for zero-dependency CDP
# ---------------------------------------------------------------------------


class _LoopbackCdpWebSocket:
    """Minimal loopback-only RFC 6455 client for driving local Chromium DevTools Protocol."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._reader = reader
        self._writer = writer
        self._next_id = 1

    @classmethod
    async def connect(cls, ws_url: str) -> "_LoopbackCdpWebSocket":
        parsed = urlparse(ws_url)
        host = parsed.hostname or "127.0.0.1"
        if host not in ("127.0.0.1", "::1", "localhost"):
            raise PngRenderError(f"Refusing non-loopback CDP WebSocket host {host!r}.")
        port = parsed.port or 80
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        reader, writer = await asyncio.open_connection(host, port)
        key = base64.b64encode(secrets.token_bytes(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        writer.write(req.encode("ascii"))
        await writer.drain()

        status_line = await reader.readline()
        if b"101" not in status_line:
            writer.close()
            raise PngRenderError(f"CDP WebSocket handshake failed: {status_line!r}")

        accept_expected = base64.b64encode(
            hashlib.sha1((key + _WS_MAGIC_GUID).encode("ascii")).digest()
        ).decode("ascii")
        accept_seen = ""
        while True:
            hdr = await reader.readline()
            if hdr in (b"\r\n", b"\n", b""):
                break
            decoded = hdr.decode("latin-1").strip()
            if decoded.lower().startswith("sec-websocket-accept:"):
                accept_seen = decoded.split(":", 1)[1].strip()
        if accept_seen != accept_expected:
            writer.close()
            raise PngRenderError("CDP WebSocket accept header mismatch.")
        return cls(reader, writer)

    async def close(self) -> None:
        try:
            self._writer.close()
            await self._writer.wait_closed()
        except Exception:
            pass

    async def _send_frame(self, opcode: int, payload: bytes) -> None:
        mask_key = secrets.token_bytes(4)
        length = len(payload)
        header = bytearray([0x80 | (opcode & 0x0F)])
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask_key)
        masked = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
        self._writer.write(bytes(header) + masked)
        await self._writer.drain()

    async def recv_json(self) -> dict[str, Any]:
        chunks: list[bytes] = []
        while True:
            head = await self._reader.readexactly(2)
            fin = bool(head[0] & 0x80)
            opcode = head[0] & 0x0F
            masked = bool(head[1] & 0x80)
            length = head[1] & 0x7F
            if length == 126:
                length = struct.unpack("!H", await self._reader.readexactly(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", await self._reader.readexactly(8))[0]
            mask = await self._reader.readexactly(4) if masked else b""
            data = await self._reader.readexactly(length) if length else b""
            if masked:
                data = bytes(b ^ mask[i & 3] for i, b in enumerate(data))

            if opcode == 0x8:  # close
                raise PngRenderError("CDP WebSocket closed unexpectedly.")
            if opcode == 0x9:  # ping -> pong
                await self._send_frame(0xA, data)
                continue
            if opcode == 0xA:  # pong
                continue
            chunks.append(data)
            if fin:
                return json.loads(b"".join(chunks).decode("utf-8"))

    async def send_command(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
    ) -> int:
        cmd_id = self._next_id
        self._next_id += 1
        payload: dict[str, Any] = {"id": cmd_id, "method": method}
        if params:
            payload["params"] = params
        if session_id:
            payload["sessionId"] = session_id
        await self._send_frame(0x1, json.dumps(payload, ensure_ascii=False).encode("utf-8"))
        return cmd_id

    async def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        cmd_id = await self.send_command(method, params, session_id=session_id)
        while True:
            msg = await self.recv_json()
            # Intercept and abort any unexpected Fetch.requestPaused events while waiting.
            if msg.get("method") == "Fetch.requestPaused":
                await self._handle_fetch_paused(msg)
                continue
            if msg.get("id") == cmd_id:
                if "error" in msg:
                    raise PngRenderError(f"CDP {method} failed: {msg['error']}")
                return dict(msg.get("result") or {})

    async def _handle_fetch_paused(self, msg: dict[str, Any]) -> None:
        sid = msg.get("sessionId")
        params = msg.get("params") or {}
        req_id = params.get("requestId")
        req_url = str((params.get("request") or {}).get("url") or "")
        if not req_id:
            return
        if _is_allowed_render_url(req_url):
            await self.send_command("Fetch.continueRequest", {"requestId": req_id}, session_id=sid)
        else:
            await self.send_command(
                "Fetch.failRequest",
                {"requestId": req_id, "errorReason": "BlockedByClient"},
                session_id=sid,
            )


# ---------------------------------------------------------------------------
# IsolatedPngRenderer
# ---------------------------------------------------------------------------


class IsolatedPngRenderer:
    """Async network-isolated headless Chromium renderer with bounded concurrency and timeout."""

    def __init__(
        self,
        *,
        chromium_path: str | Path | None = None,
        timeout_seconds: float = DEFAULT_PNG_TIMEOUT_SECONDS,
        max_concurrency: int = DEFAULT_PNG_MAX_CONCURRENCY,
        use_playwright: bool | None = None,
    ) -> None:
        self.chromium_path = chromium_path
        self.timeout_seconds = max(0.2, float(timeout_seconds))
        self.max_concurrency = max(1, int(max_concurrency))
        self.use_playwright = use_playwright

        # Track per-event-loop semaphores so separate asyncio.run() calls never collide.
        self._semaphores: weakref.WeakKeyDictionary[
            asyncio.AbstractEventLoop, asyncio.Semaphore
        ] = weakref.WeakKeyDictionary()
        self.active_renders: int = 0
        self.max_observed_concurrency: int = 0

    def _get_semaphore(self) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        sem = self._semaphores.get(loop)
        if sem is None:
            sem = asyncio.Semaphore(self.max_concurrency)
            self._semaphores[loop] = sem
        return sem

    def _should_use_playwright(self) -> bool:
        if self.use_playwright is False:
            return False
        try:
            import playwright.async_api  # noqa: F401

            return True
        except ImportError:
            if self.use_playwright is True:
                raise PngRenderError("Playwright async API requested but playwright is not installed.")
            return False

    async def render_html_to_png(
        self,
        html_doc: str,
        *,
        size: str = DEFAULT_PNG_SIZE,
        timeout_seconds: float | None = None,
        apply_card_stage: bool = True,
    ) -> bytes:
        """Render ``html_doc`` inside isolated headless Chromium to verified PNG bytes."""
        _, width, height = parse_png_size(size)
        effective_timeout = (
            max(0.2, float(timeout_seconds))
            if timeout_seconds is not None
            else self.timeout_seconds
        )
        secured_html = inject_isolation_csp(
            html_doc,
            width=width,
            height=height,
            apply_card_stage=apply_card_stage,
        )
        executable = discover_chromium_executable(self.chromium_path)

        sem = self._get_semaphore()
        async with sem:
            self.active_renders += 1
            if self.active_renders > self.max_observed_concurrency:
                self.max_observed_concurrency = self.active_renders
            try:
                if self._should_use_playwright():
                    png_bytes = await self._render_via_playwright(
                        executable=executable,
                        secured_html=secured_html,
                        width=width,
                        height=height,
                        timeout_seconds=effective_timeout,
                    )
                else:
                    png_bytes = await self._render_via_cdp_subprocess(
                        executable=executable,
                        secured_html=secured_html,
                        width=width,
                        height=height,
                        timeout_seconds=effective_timeout,
                    )
            finally:
                self.active_renders -= 1

        verify_png_bytes(png_bytes, expected_width=width, expected_height=height)
        return png_bytes

    async def _render_via_playwright(
        self,
        *,
        executable: Path,
        secured_html: str,
        width: int,
        height: int,
        timeout_seconds: float,
    ) -> bytes:
        from playwright.async_api import async_playwright

        user_data_dir = tempfile.mkdtemp(prefix="perennote-png-")
        os.chmod(user_data_dir, 0o700)
        ctx: Any = None
        pw_cm: Any = None

        async def _do_render() -> bytes:
            nonlocal ctx, pw_cm
            pw_timeout_ms = max(500, int(timeout_seconds * 1000))
            pw_cm = async_playwright()
            pw = await pw_cm.start()
            try:
                ctx = await pw.chromium.launch_persistent_context(
                    user_data_dir,
                    executable_path=str(executable),
                    headless=True,
                    offline=True,
                    java_script_enabled=False,
                    viewport={"width": width, "height": height},
                    device_scale_factor=1,
                    timeout=pw_timeout_ms,
                    args=list(_ISOLATION_CHROMIUM_ARGS),
                )

                async def _abort_external(route: Any) -> None:
                    req_url = str(route.request.url or "")
                    if _is_allowed_render_url(req_url):
                        await route.continue_()
                    else:
                        await route.abort("blockedbyclient")

                await ctx.route("**/*", _abort_external)
                page = ctx.pages[0] if ctx.pages else await ctx.new_page()
                await page.set_content(secured_html, wait_until="load", timeout=pw_timeout_ms)
                return bytes(
                    await page.screenshot(
                        type="png",
                        clip={"x": 0, "y": 0, "width": width, "height": height},
                        timeout=pw_timeout_ms,
                    )
                )
            finally:
                if ctx is not None:
                    try:
                        await asyncio.wait_for(ctx.close(), timeout=2.0)
                    except Exception:
                        pass
                    ctx = None
                try:
                    await asyncio.wait_for(pw.stop(), timeout=2.0)
                except Exception:
                    pass

        try:
            return await asyncio.wait_for(_do_render(), timeout=timeout_seconds)
        except TimeoutError as exc:
            if ctx is not None:
                try:
                    await asyncio.wait_for(ctx.close(), timeout=2.0)
                except Exception:
                    pass
            raise PngRenderTimeoutError(
                f"Card-to-PNG render timed out after {timeout_seconds:.1f}s."
            ) from exc
        except PngRenderError:
            raise
        except Exception as exc:
            raise PngRenderError(f"Playwright Card-to-PNG render failed: {exc}") from exc
        finally:
            shutil.rmtree(user_data_dir, ignore_errors=True)

    async def _render_via_cdp_subprocess(
        self,
        *,
        executable: Path,
        secured_html: str,
        width: int,
        height: int,
        timeout_seconds: float,
    ) -> bytes:
        user_data_dir = tempfile.mkdtemp(prefix="perennote-png-")
        os.chmod(user_data_dir, 0o700)
        proc: asyncio.subprocess.Process | None = None
        ws: _LoopbackCdpWebSocket | None = None

        async def _do_render() -> bytes:
            nonlocal proc, ws
            proc = await asyncio.create_subprocess_exec(
                str(executable),
                "--headless=new",
                "--remote-debugging-port=0",
                f"--user-data-dir={user_data_dir}",
                *_ISOLATION_CHROMIUM_ARGS,
                "about:blank",
                start_new_session=True,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )

            assert proc.stderr is not None
            ws_url = ""
            while True:
                line = await proc.stderr.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace")
                match = re.search(r"DevTools listening on (ws://\S+)", text)
                if match:
                    ws_url = match.group(1).strip()
                    break
            if not ws_url:
                raise PngRenderError("Headless Chromium exited before exposing DevTools endpoint.")

            ws = await _LoopbackCdpWebSocket.connect(ws_url)
            targets_res = await ws.call("Target.getTargets")
            page_targets = [
                t for t in targets_res.get("targetInfos", []) if t.get("type") == "page"
            ]
            if page_targets:
                target_id = page_targets[0]["targetId"]
            else:
                created = await ws.call("Target.createTarget", {"url": "about:blank"})
                target_id = created["targetId"]

            attach = await ws.call(
                "Target.attachToTarget",
                {"targetId": target_id, "flatten": True},
            )
            sid = attach["sessionId"]

            await ws.call("Page.enable", session_id=sid)
            await ws.call("Network.enable", session_id=sid)
            await ws.call(
                "Network.emulateNetworkConditions",
                {
                    "offline": True,
                    "latency": 0,
                    "downloadThroughput": 0,
                    "uploadThroughput": 0,
                },
                session_id=sid,
            )
            await ws.call("Fetch.enable", {"patterns": [{"urlPattern": "*"}]}, session_id=sid)
            await ws.call("Emulation.setScriptExecutionDisabled", {"value": True}, session_id=sid)
            await ws.call(
                "Emulation.setDeviceMetricsOverride",
                {
                    "width": width,
                    "height": height,
                    "deviceScaleFactor": 1,
                    "mobile": False,
                },
                session_id=sid,
            )
            frame_tree = await ws.call("Page.getFrameTree", session_id=sid)
            frame_id = frame_tree["frameTree"]["frame"]["id"]
            await ws.call(
                "Page.setDocumentContent",
                {"frameId": frame_id, "html": secured_html},
                session_id=sid,
            )
            shot = await ws.call(
                "Page.captureScreenshot",
                {
                    "format": "png",
                    "clip": {
                        "x": 0,
                        "y": 0,
                        "width": width,
                        "height": height,
                        "scale": 1,
                    },
                },
                session_id=sid,
            )
            return base64.b64decode(shot["data"])

        try:
            return await asyncio.wait_for(_do_render(), timeout=timeout_seconds)
        except TimeoutError as exc:
            _kill_process_group(proc)
            raise PngRenderTimeoutError(
                f"Card-to-PNG render timed out after {timeout_seconds:.1f}s."
            ) from exc
        except PngRenderError:
            raise
        except Exception as exc:
            raise PngRenderError(f"Subprocess Card-to-PNG render failed: {exc}") from exc
        finally:
            if ws is not None:
                await ws.close()
            _kill_process_group(proc)
            if proc is not None:
                try:
                    await asyncio.wait_for(proc.wait(), timeout=3.0)
                except Exception:
                    pass
            shutil.rmtree(user_data_dir, ignore_errors=True)

    async def render_card_draft_to_media_asset(
        self,
        session: WorkspaceScopedSession,
        draft: CardDraft,
        *,
        media_store: MediaStoreAdapter,
        paths: cfg_mod.PerennotePaths,
        size: str = DEFAULT_PNG_SIZE,
        omit_private_footer: bool = True,
        timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        """Render ``draft`` via ``card_renderer``, isolate Chromium, and persist via ``MediaStoreAdapter``."""
        size_label, width, height = parse_png_size(size)
        workspace_id = session.workspace_id
        draft_id = draft.id
        draft_slug = draft.slug or draft.id[:12]

        ws = session.scalars(select(Workspace).where(Workspace.id == workspace_id)).first()
        base_profile = cfg_mod.load_profile(paths)
        profile = json.loads(json.dumps(base_profile))
        if ws is not None:
            if ws.from_name:
                profile["from_name"] = ws.from_name
            if ws.from_email:
                profile["from_email"] = ws.from_email
            if ws.location:
                profile["location"] = ws.location
            if ws.default_footer_key:
                profile["default_footer"] = ws.default_footer_key
            try:
                settings = json.loads(ws.settings_json or "{}")
                if isinstance(settings, dict):
                    if isinstance(settings.get("footers"), dict):
                        profile["footers"] = settings["footers"]
                    if settings.get("signature_name"):
                        profile["signature_name"] = settings["signature_name"]
            except json.JSONDecodeError:
                pass

        try:
            paragraphs = json.loads(draft.paragraphs_json or "[]")
            if not isinstance(paragraphs, list):
                paragraphs = []
        except json.JSONDecodeError:
            paragraphs = []

        note_payload = {
            "slug": draft.slug,
            "template": draft.template,
            "subject": draft.subject,
            "title": draft.title,
            "subtitle": draft.subtitle,
            "salutation": draft.salutation,
            "paragraphs": paragraphs,
            "closing": draft.closing,
            "include_signature_image": bool(draft.include_signature_image),
            "footer_style": draft.footer_style,
        }
        note = mailer.normalize_note(
            note_payload,
            validate_slug_strict=False,
            default_footer=str(profile.get("default_footer") or "personal"),
        )
        location = str(profile.get("location") or "")
        template = mailer.get_template(
            note["template"],
            paths.templates_dir,
            location=location,
        )
        from_email = str(profile.get("from_email") or "").strip()
        signer_group_data = (
            card_renderer.load_signer_group_render_data(
                session,
                draft.signer_group_id,
                media_store,
            )
            if draft.signer_group_id
            else None
        )
        clean_layout = card_renderer.validate_photo_layout(draft.photo_layout or "none")
        photo_data = (
            card_renderer.load_photo_render_data(
                session,
                draft.photo_media_asset_id,
                media_store,
                caption_override=draft.photo_caption or "",
            )
            if draft.photo_media_asset_id and clean_layout != "none"
            else None
        )

        rendered = card_renderer.render_card_preview(
            note,
            template,
            profile,
            signer_group=signer_group_data,
            photo=photo_data,
            photo_layout=clean_layout,
            photo_caption=draft.photo_caption or "",
            from_email=from_email,
            assets_dir=paths.assets_dir,
            omit_private_footer=bool(omit_private_footer),
        )
        card_html = rendered["html"]
        card_subject = str(draft.subject or draft.title or "Card")

        # Release any read transaction snapshot before awaiting external Chromium rendering.
        session.rollback()

        png_bytes = await self.render_html_to_png(
            card_html,
            size=size_label,
            timeout_seconds=timeout_seconds,
            apply_card_stage=True,
        )
        verified_w, verified_h = verify_png_bytes(
            png_bytes,
            expected_width=width,
            expected_height=height,
        )

        asset_id = new_id()
        blob_key = f"png-renders/{asset_id}.png"
        sha256_hex = hashlib.sha256(png_bytes).hexdigest()
        filename = sanitize_png_filename(draft_slug, size_label)

        media_store.put_blob(
            workspace_id,
            blob_key,
            png_bytes,
            content_type="image/png",
            overwrite=True,
        )

        now = utc_now()
        try:
            asset = MediaAsset(
                id=asset_id,
                workspace_id=workspace_id,
                asset_kind=PNG_RENDER_ASSET_KIND,
                blob_key=blob_key,
                content_type="image/png",
                byte_size=len(png_bytes),
                width=verified_w,
                height=verified_h,
                sha256=sha256_hex,
                original_filename=filename,
                alt_text=f"{card_subject} ({size_label})",
                caption="",
                created_at=now,
                updated_at=now,
            )
            session.add(asset)
            session.commit()
        except Exception:
            session.rollback()
            try:
                media_store.delete_blob(workspace_id, blob_key)
            except Exception:
                pass
            raise

        return {
            "media_asset_id": asset_id,
            "card_draft_id": draft_id,
            "blob_key": blob_key,
            "content_type": "image/png",
            "byte_size": len(png_bytes),
            "width": verified_w,
            "height": verified_h,
            "size": size_label,
            "sha256": sha256_hex,
            "filename": filename,
            "omit_private_footer": bool(omit_private_footer),
            "download_url": f"api/png-renders/{asset_id}",
        }
