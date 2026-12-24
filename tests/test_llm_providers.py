"""Tests for Milestone 2b: net_guard SSRF/IP pinning, multi-backend LLM providers,
writing-style profiles, async generation_jobs + SSE, and studio UI verification.

Covers:
1. ``perennote/net_guard.py`` SSRF blocking (IPv4, IPv6, IPv4-mapped IPv6,
   loopback, link-local, RFC 1918, CGNAT, cloud metadata, ULA, unspecified,
   mixed public+private DNS, embedded credentials, non-HTTP schemes, 3xx
   redirects), hosted HTTPS enforcement vs. solo HTTP allowance, and validated-IP
   connection pinning preserving ``Host`` and TLS SNI.
2. ``perennote/llm_providers.py`` fail-closed ``PERENNOTE_MODE``, all five
   sandboxed local CLI drivers (``agy``, ``opencode``, ``kiro-cli``, ``claude``,
   ``codex``) with ``shell=False``, stdin / ``0600`` prompt file delivery (never
   ``argv``), ``opencode`` isolated minimal agent config, stripped secret env
   vars, option-injection model refusal, process-group timeout termination,
   stdout/stderr byte caps, strict 2-to-3 variant JSON validation, OpenAI-
   compatible + Anthropic ``httpx`` contracts, and raw/base64 secret + prompt
   redaction.
3. ``perennote/api.py`` + ``perennote/jobs.py`` encrypted ``workspace_credentials``
   AAD storage, masked ``GET /api/llm-backends``, hosted HTTP 403 gating,
   cross-workspace isolation, pre-enqueue rate-cap hook seam, solo-only Markdown
   import/export, DB-polled SSE streaming, and editable-draft-only variant
   application with zero mail/schedule invocations.
4. Cross-IPD ``90cey-diz74``/``54xuq-qad94`` Playwright studio verification
   (0/1/>1 backend selector states, 1-signer vs. 2-signer voice + ``style_notes_md``
   override, writing-style toggle, live SSE progress + variant insertion, and
   ``<script>`` payload blocked inside ``<iframe sandbox="" />``).

Opt-in manual live CLI smoke test (skipped by default in CI):
    PERENNOTE_RUN_LIVE_CLI_SMOKE=1 PERENNOTE_MODE=solo \
      python3 -m unittest tests.test_llm_providers.TestLiveCLISmoke -v

Optionally restrict to specific installed CLIs:
    PERENNOTE_RUN_LIVE_CLI_SMOKE=1 PERENNOTE_LIVE_CLIS="claude,codex" \
      python3 -m unittest tests.test_llm_providers.TestLiveCLISmoke -v
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import shutil
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import httpx
import uvicorn
from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select

from perennote import api as api_mod
from perennote import auth as auth_mod
from perennote import crypto as crypto_mod
from perennote import jobs as jobs_mod
from perennote import llm_providers as llm_mod
from perennote import mail_transport as mt_mod
from perennote import media_store as ms_mod
from perennote import net_guard as ng_mod
from perennote.db_session import (
    create_db_engine,
    open_system_session,
    open_workspace_session,
)
from perennote.models import (
    CardDraft,
    GenerationJob,
    LLMBackend,
    Person,
    PersonChannel,
    ScheduledJob,
    SentMessage,
    Signer,
    SignerGroup,
    SignerGroupMember,
    Workspace,
    WorkspaceCredential,
    utc_now,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
DIST_DIR = REPO_ROOT / "perennote" / "static" / "dist"


def _upgrade_sqlite_db(db_path: Path) -> Engine:
    db_url = f"sqlite:///{db_path}"
    cfg = AlembicConfig(str(REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO_ROOT / "perennote" / "migrations"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    alembic_command.upgrade(cfg, "head")
    return create_db_engine(db_url)


def _make_key_ring() -> crypto_mod.KeyRing:
    return crypto_mod.KeyRing(
        keys={"v1": bytes(range(32))},
        active_version="v1",
    )


def _fake_resolver(mapping: dict[str, list[tuple[int, str]]]):
    def _resolve(host: str, port: int, *_args: Any, **_kwargs: Any) -> list[Any]:
        key = host.lower()
        if key not in mapping:
            raise socket.gaierror(f"Name not found in synthetic resolver: {host}")
        records = []
        for family, ip in mapping[key]:
            sockaddr = (ip, port, 0, 0) if family == socket.AF_INET6 else (ip, port)
            records.append((family, socket.SOCK_STREAM, 6, "", sockaddr))
        return records

    return _resolve


def _sample_variants_json(*, include_xss: bool = False) -> str:
    xss_snippet = "<script>window.__perennoteXss=true;fetch('/api/xss-llm-probe');</script>" if include_xss else ""
    payload = {
        "variants": [
            {
                "label": "Warm & Brief",
                "subject": f"Warm wishes for the season {xss_snippet}".strip(),
                "salutation": "Dear Jordan,",
                "paragraphs": [
                    f"Thinking of you and hoping the autumn brings good rest. {xss_snippet}".strip(),
                    "Let us catch up over coffee next month.",
                ],
                "closing": "Warmly,",
            },
            {
                "label": "Reflective & Personal",
                "subject": "Grateful for your friendship",
                "salutation": "Dear Jordan,",
                "paragraphs": [
                    "It was wonderful hearing about your new studio opening.",
                    "Wishing you a joyful season ahead.",
                ],
                "closing": "With appreciation,",
            },
        ]
    }
    return json.dumps(payload)


def _write_mock_cli_script(script_path: Path, body: str) -> str:
    script_path.write_text(f"#!{sys.executable}\n{body}\n", encoding="utf-8")
    os.chmod(script_path, 0o700)
    return str(script_path)


class _MultiWorkspaceTestAuth(auth_mod.AuthAdapter):
    """Test auth adapter selecting workspace from X-Test-Workspace header with CSRF checks."""

    def __init__(self, workspaces: dict[str, auth_mod.AuthContext]) -> None:
        self._workspaces = workspaces

    def authenticate(self, request: Any) -> auth_mod.AuthContext:
        ws_key = (request.headers.get("x-test-workspace") or "ws-a").strip()
        ctx = self._workspaces.get(ws_key)
        if ctx is None:
            raise auth_mod.AuthError(401, "Unknown test workspace.")
        return ctx

    def validate_csrf(self, request: Any, context: auth_mod.AuthContext) -> None:
        auth_mod.validate_csrf(request, trust_forwarded_host=False)


class _SpyMailTransport(mt_mod.MailTransportAdapter):
    """Spy mail transport asserting LLM generation never triggers email delivery."""

    def __init__(self) -> None:
        self.send_calls: list[dict[str, Any]] = []

    def send_message(self, session: Any, msg: Any, **kwargs: Any) -> SentMessage:
        self.send_calls.append({"subject": msg.get("Subject"), "kwargs": kwargs})
        raise AssertionError("LLM generation must never invoke MailTransportAdapter.send_message")

    def dispatch_due_scheduled(self, session: Any, *, now: Any = None, limit: int | None = None) -> list[Any]:
        raise AssertionError("LLM generation must never invoke MailTransportAdapter.dispatch_due_scheduled")

    def recover_stale_sending_jobs(self, session: Any, *, now: Any = None, commit: bool = True) -> list[Any]:
        return []


class _LiveUvicornServer:
    def __init__(self, app: Any) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        self.port = sock.getsockname()[1]
        sock.close()
        self.base_url = f"http://127.0.0.1:{self.port}"
        config = uvicorn.Config(
            app=app,
            host="127.0.0.1",
            port=self.port,
            log_level="warning",
            lifespan="on",
        )
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self) -> "_LiveUvicornServer":
        self.thread.start()
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if self.server.started:
                break
            time.sleep(0.05)
        if not self.server.started:
            raise RuntimeError("Uvicorn test server failed to start within 10s.")
        return self

    def __exit__(self, *_args: Any) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=8.0)


def _launch_chromium(playwright: Any) -> Any:
    """Launch headless Chromium using PERENNOTE_CHROMIUM_PATH, Playwright bundle, or system Chromium."""
    env_path = (os.environ.get("PERENNOTE_CHROMIUM_PATH") or "").strip()
    if env_path and Path(env_path).exists():
        return playwright.chromium.launch(headless=True, executable_path=env_path)
    try:
        bundled = Path(playwright.chromium.executable_path)
        if bundled.exists():
            return playwright.chromium.launch(headless=True)
    except Exception:
        pass
    for candidate in (
        Path("/snap/bin/chromium"),
        Path("/usr/bin/chromium"),
        Path("/usr/bin/chromium-browser"),
        Path("/usr/bin/google-chrome"),
    ):
        if candidate.exists():
            return playwright.chromium.launch(headless=True, executable_path=str(candidate))
    for binary in ("chromium", "chromium-browser", "google-chrome"):
        found = shutil.which(binary)
        if found:
            return playwright.chromium.launch(headless=True, executable_path=found)
    raise FileNotFoundError(
        "No Chromium browser found. Install Playwright Chromium or set PERENNOTE_CHROMIUM_PATH."
    )


# ---------------------------------------------------------------------------
# 1. net_guard SSRF, scheme, redirect, and validated-IP pinning tests
# ---------------------------------------------------------------------------


class TestNetGuard(unittest.TestCase):
    def test_blocks_all_non_public_ip_ranges_and_ipv4_mapped_ipv6(self) -> None:
        blocked_ips = [
            "127.0.0.1",
            "127.255.255.254",
            "10.0.0.1",
            "172.16.0.1",
            "172.31.255.254",
            "192.168.1.10",
            "100.64.0.1",
            "100.127.255.254",
            "169.254.169.254",
            "169.254.0.1",
            "0.0.0.0",
            "0.1.2.3",
            "224.0.0.1",
            "240.0.0.1",
            "::1",
            "::",
            "fc00::1",
            "fd12:3456:789a::1",
            "fe80::1",
            "fe80::1%eth0",
            "ff02::1",
            "::ffff:127.0.0.1",
            "::ffff:169.254.169.254",
            "::ffff:10.0.0.5",
            "::ffff:100.64.0.1",
            "::ffff:192.168.0.1",
        ]
        for ip in blocked_ips:
            with self.subTest(ip=ip):
                self.assertFalse(ng_mod.is_public_ip(ip))
                with self.assertRaises(ng_mod.SSRFBlockedError):
                    ng_mod.resolve_and_validate_host(ip, 443, mode="hosted")

        for public_ip in ("93.184.216.34", "1.1.1.1", "2606:2800:220:1:248:1893:25c8:1946"):
            with self.subTest(public_ip=public_ip):
                self.assertTrue(ng_mod.is_public_ip(public_ip))
                resolved = ng_mod.resolve_and_validate_host(public_ip, 443, mode="hosted")
                self.assertEqual(resolved.pinned_ip, public_ip)

    def test_blocks_mixed_public_and_private_dns_and_zero_records(self) -> None:
        mixed = _fake_resolver(
            {
                "dual.example.test": [
                    (socket.AF_INET, "93.184.216.34"),
                    (socket.AF_INET, "169.254.169.254"),
                ],
                "mapped.example.test": [
                    (socket.AF_INET, "93.184.216.34"),
                    (socket.AF_INET6, "::ffff:127.0.0.1"),
                ],
                "empty.example.test": [],
            }
        )
        with self.assertRaises(ng_mod.SSRFBlockedError):
            ng_mod.resolve_and_validate_host("dual.example.test", 443, mode="hosted", resolver=mixed)
        with self.assertRaises(ng_mod.SSRFBlockedError):
            ng_mod.resolve_and_validate_host("mapped.example.test", 443, mode="hosted", resolver=mixed)
        with self.assertRaises(ng_mod.NetGuardError):
            ng_mod.resolve_and_validate_host("empty.example.test", 443, mode="hosted", resolver=mixed)

    def test_scheme_credentials_and_mode_enforcement(self) -> None:
        resolver = _fake_resolver(
            {
                "api.public.test": [(socket.AF_INET, "93.184.216.34")],
                "localhost": [(socket.AF_INET, "127.0.0.1")],
            }
        )
        # Non-HTTP schemes and embedded credentials blocked in ALL modes (solo & hosted).
        for bad_url in (
            "file:///etc/passwd",
            "ftp://api.public.test/v1",
            "gopher://api.public.test:70/1",
            "https://user:secret@api.public.test/v1",
            "http://user:secret@localhost:11434/v1",
        ):
            for mode in ("solo", "hosted", ""):
                with self.subTest(bad_url=bad_url, mode=mode):
                    with self.assertRaises(ng_mod.NetGuardError):
                        ng_mod.validate_outbound_url(bad_url, mode=mode, resolver=resolver)

        # Hosted (and unset/invalid) mode enforces https:// and public IP.
        for non_solo in ("hosted", "", "unknown-mode"):
            with self.subTest(non_solo=non_solo):
                with self.assertRaises(ng_mod.NetGuardError):
                    ng_mod.validate_outbound_url(
                        "http://api.public.test/v1", mode=non_solo, resolver=resolver
                    )
                with self.assertRaises(ng_mod.SSRFBlockedError):
                    ng_mod.validate_outbound_url(
                        "https://localhost:8443/v1", mode=non_solo, resolver=resolver
                    )

        # Solo mode allows local http:// endpoints (Ollama/vLLM/LiteLLM).
        solo_ep = ng_mod.validate_outbound_url(
            "http://localhost:11434/v1", mode="solo", resolver=resolver
        )
        self.assertEqual(solo_ep.scheme, "http")
        self.assertEqual(solo_ep.pinned_ip, "127.0.0.1")
        self.assertEqual(solo_ep.host_header, "localhost:11434")

    def test_pinned_transport_preserves_host_sni_and_blocks_3xx_redirects(self) -> None:
        captured: list[httpx.Request] = []
        resolver = _fake_resolver(
            {
                "api.public.test": [(socket.AF_INET, "93.184.216.34")],
                "v6.public.test": [(socket.AF_INET6, "2606:2800:220:1:248:1893:25c8:1946")],
            }
        )

        def _handler(request: httpx.Request) -> httpx.Response:
            captured.append(request)
            if request.url.path == "/redirect":
                return httpx.Response(302, headers={"Location": "http://169.254.169.254/latest"})
            return httpx.Response(200, json={"ok": True})

        async def _run() -> None:
            mock_inner = httpx.MockTransport(_handler)
            async with ng_mod.create_pinned_async_client(
                mode="hosted",
                resolver=resolver,
                transport=mock_inner,
            ) as client:
                resp = await client.post("https://api.public.test:8443/v1/chat/completions")
                self.assertEqual(resp.status_code, 200)

                resp_v6 = await client.get("https://v6.public.test/v1/models")
                self.assertEqual(resp_v6.status_code, 200)

                with self.assertRaises(ng_mod.RedirectBlockedError):
                    await client.get("https://api.public.test/redirect")

        asyncio.run(_run())

        self.assertEqual(len(captured), 3)
        req1 = captured[0]
        self.assertEqual(str(req1.url), "https://93.184.216.34:8443/v1/chat/completions")
        self.assertEqual(req1.headers["host"], "api.public.test:8443")
        self.assertEqual(req1.extensions.get("sni_hostname"), "api.public.test")

        req2 = captured[1]
        self.assertEqual(
            str(req2.url),
            "https://[2606:2800:220:1:248:1893:25c8:1946]/v1/models",
        )
        self.assertEqual(req2.headers["host"], "v6.public.test")
        self.assertEqual(req2.extensions.get("sni_hostname"), "v6.public.test")

    def test_pinned_tls_verifies_sni_and_blocks_cross_sni_keepalive_reuse(self) -> None:
        """Real TLS server test proving SNI/hostname verification and zero cross-SNI pool reuse."""
        if shutil.which("openssl") is None:
            self.skipTest("openssl binary not available for synthetic TLS cert generation")

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            cert = td_path / "cert.pem"
            key = td_path / "key.pem"
            subprocess.run(
                [
                    "openssl",
                    "req",
                    "-x509",
                    "-newkey",
                    "rsa:2048",
                    "-nodes",
                    "-keyout",
                    str(key),
                    "-out",
                    str(cert),
                    "-days",
                    "1",
                    "-subj",
                    "/CN=pinned.example.test",
                    "-addext",
                    "subjectAltName=DNS:pinned.example.test",
                ],
                check=True,
                capture_output=True,
            )

            seen_snis: list[str | None] = []
            seen_hosts: list[str] = []
            srv_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            srv_ctx.load_cert_chain(str(cert), str(key))

            def _sni_cb(_sock: Any, server_name: str | None, _ctx: Any) -> None:
                seen_snis.append(server_name)

            srv_ctx.sni_callback = _sni_cb

            lsock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            lsock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            lsock.bind(("127.0.0.1", 0))
            port = lsock.getsockname()[1]
            lsock.listen(5)

            def _serve() -> None:
                try:
                    for _ in range(2):
                        lsock.settimeout(5.0)
                        conn, _ = lsock.accept()
                        try:
                            with srv_ctx.wrap_socket(conn, server_side=True) as tls:
                                raw = tls.recv(4096).decode("latin1")
                                for line in raw.splitlines():
                                    if line.lower().startswith("host:"):
                                        seen_hosts.append(line.split(":", 1)[1].strip())
                                # Intentionally keep-alive (no Connection: close) to prove the client
                                # does not reuse this TLS socket for a different SNI hostname.
                                tls.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nOK")
                        except ssl.SSLError:
                            pass
                except OSError:
                    pass
                finally:
                    lsock.close()

            srv_thread = threading.Thread(target=_serve, daemon=True)
            srv_thread.start()

            cli_ctx = ssl.create_default_context(cafile=str(cert))
            resolver = _fake_resolver(
                {
                    "pinned.example.test": [(socket.AF_INET, "127.0.0.1")],
                    "wrong.example.test": [(socket.AF_INET, "127.0.0.1")],
                }
            )

            async def _run() -> None:
                async with ng_mod.create_pinned_async_client(
                    mode="solo",
                    require_public=False,
                    resolver=resolver,
                    verify=cli_ctx,
                ) as client:
                    resp = await client.get(f"https://pinned.example.test:{port}/ok")
                    self.assertEqual(resp.status_code, 200)
                    self.assertEqual(resp.text, "OK")
                    with self.assertRaises(httpx.ConnectError):
                        await client.get(f"https://wrong.example.test:{port}/bad")

            try:
                asyncio.run(_run())
            finally:
                srv_thread.join(timeout=5.0)

            self.assertEqual(seen_snis[:2], ["pinned.example.test", "wrong.example.test"])
            self.assertEqual(seen_hosts, [f"pinned.example.test:{port}"])


# ---------------------------------------------------------------------------
# 2. llm_providers CLI sandboxing, HTTP drivers, validation, and redaction
# ---------------------------------------------------------------------------


class TestLLMProviders(unittest.TestCase):
    def _sample_context(self) -> llm_mod.GenerationPromptContext:
        return llm_mod.GenerationPromptContext(
            recipient_name="Jordan Ellis",
            recipient_salutation="Jordan",
            occasion_type="holiday",
            approved_context="Shared hike at Blue Ridge trail in October.",
            private_context="SECRET-PRIVATE-TONE: avoid mentioning job change.",
            prior_correspondence=("2025-12-18 | email | Season greetings | Sent holiday card",),
            signer_group_name="Alex & Sam",
            signer_names=("Alex", "Sam"),
            non_signing_names=("Maya",),
            closing_default="Warmly,",
            include_writing_style=True,
            writing_style_md="Keep paragraphs short and unhurried.",
            style_notes_md="Use plural family warmth for Alex & Sam.",
            user_guidance="Keep under 120 words.",
        )

    def test_all_five_cli_drivers_sandbox_model_flags_env_and_prompt_delivery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            ctx = self._sample_context()
            resp_json = _sample_variants_json()

            expected_model_flags = {
                "claude": ("--model", "claude-sonnet-test"),
                "agy": ("--model", "gemini-pro-test"),
                "codex": ("-m", "gpt-5-codex-test"),
                "kiro-cli": ("--model", "kiro-model-test"),
                "opencode": ("--model", "provider/model-test"),
            }

            for driver, (flag, model_name) in expected_model_flags.items():
                with self.subTest(driver=driver):
                    record_file = base / f"record-{driver}.json"
                    script = base / f"mock-{driver}.py"
                    script_body = f"""
import json, os, stat, sys
from pathlib import Path

stdin_text = sys.stdin.read()
cwd_path = Path(os.getcwd())
cwd_mode = stat.S_IMODE(os.stat(cwd_path).st_mode)

file_prompt = ""
file_mode = None
if "--file" in sys.argv:
    idx = sys.argv.index("--file")
    p = Path(sys.argv[idx + 1])
    file_prompt = p.read_text(encoding="utf-8")
    file_mode = stat.S_IMODE(os.stat(p).st_mode)

opencode_cfg = None
opencode_cfg_mode = None
if "OPENCODE_CONFIG" in os.environ:
    cfg_p = Path(os.environ["OPENCODE_CONFIG"])
    opencode_cfg = json.loads(cfg_p.read_text(encoding="utf-8"))
    opencode_cfg_mode = stat.S_IMODE(os.stat(cfg_p).st_mode)

Path({str(record_file)!r}).write_text(json.dumps({{
    "argv": sys.argv[1:],
    "cwd": str(cwd_path),
    "cwd_mode": cwd_mode,
    "stdin": stdin_text,
    "file_prompt": file_prompt,
    "file_mode": file_mode,
    "opencode_cfg": opencode_cfg,
    "opencode_cfg_mode": opencode_cfg_mode,
    "env_keys": sorted(os.environ.keys()),
}}), encoding="utf-8")
sys.stdout.write({resp_json!r})
"""
                    exe_path = _write_mock_cli_script(script, script_body)
                    parent_env = {
                        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                        "HOME": str(base),
                        "PERENNOTE_MODE": "solo",
                        "PERENNOTE_MASTER_KEY": "super-secret-master-key",
                        "PERENNOTE_MASTER_KEYS": "v1:secret",
                        "PERENNOTE_MASTER_KEY_FILE": "/tmp/fake-master.key",
                        "PERENNOTE_DATABASE_URL": "postgresql://user:pass@host/db",
                        "PERENNOTE_PROXY_SECRET": "proxy-secret-value",
                        "GMAIL_APP_PASSWORD": "gmail-secret-password",
                    }
                    provider = llm_mod.build_llm_provider(
                        driver_type=driver,
                        model=model_name,
                        mode="solo",
                        env=parent_env,
                        executable_overrides={driver: exe_path},
                    )
                    variants = asyncio.run(provider.generate_variants(ctx, timeout_seconds=10.0))
                    self.assertEqual(len(variants), 2)

                    rec = json.loads(record_file.read_text(encoding="utf-8"))
                    # Temp working directory was 0700 and cleaned up after execution.
                    self.assertEqual(rec["cwd_mode"], 0o700)
                    self.assertFalse(Path(rec["cwd"]).exists())

                    # Validated model flag passed properly.
                    self.assertIn(flag, rec["argv"])
                    self.assertEqual(rec["argv"][rec["argv"].index(flag) + 1], model_name)

                    # Prompt text NEVER appears on argv!
                    joined_argv = " ".join(rec["argv"])
                    self.assertNotIn("SECRET-PRIVATE-TONE", joined_argv)
                    self.assertNotIn("Blue Ridge trail", joined_argv)
                    self.assertNotIn("Keep paragraphs short", joined_argv)

                    # Prompt delivered strictly via stdin or 0600 file in tmpdir.
                    if driver == "opencode":
                        self.assertEqual(rec["file_mode"], 0o600)
                        prompt_received = rec["file_prompt"]
                        self.assertIsNotNone(rec["opencode_cfg"])
                        self.assertEqual(rec["opencode_cfg_mode"], 0o600)
                        self.assertFalse(rec["opencode_cfg"]["tools"]["bash"])
                        self.assertFalse(rec["opencode_cfg"]["tools"]["write"])
                        self.assertFalse(rec["opencode_cfg"]["tools"]["edit"])
                        self.assertFalse(rec["opencode_cfg"]["tools"]["webfetch"])
                    else:
                        prompt_received = rec["stdin"]

                    self.assertIn("APPROVED_CONTEXT", prompt_received)
                    self.assertIn("PRIVATE_CONTEXT (NON-DISCLOSABLE", prompt_received)
                    self.assertIn("Blue Ridge trail", prompt_received)
                    self.assertIn("SECRET-PRIVATE-TONE", prompt_received)
                    self.assertIn("WORKSPACE_WRITING_STYLE_MD", prompt_received)
                    self.assertIn("SIGNER_GROUP_STYLE_OVERRIDE_MD", prompt_received)
                    self.assertIn('plural first-person voice ("We"', prompt_received)

                    # All Perennote / mail secrets stripped from child env.
                    for forbidden in (
                        "PERENNOTE_MASTER_KEY",
                        "PERENNOTE_MASTER_KEYS",
                        "PERENNOTE_MASTER_KEY_FILE",
                        "PERENNOTE_DATABASE_URL",
                        "PERENNOTE_PROXY_SECRET",
                        "GMAIL_APP_PASSWORD",
                    ):
                        self.assertNotIn(forbidden, rec["env_keys"])

    def test_fail_closed_perennote_mode_and_option_injection_refusal(self) -> None:
        # Local CLI drivers refuse hosted, unset, empty, and unrecognized mode values.
        for bad_mode in ("hosted", "", "staging", "solo-extra"):
            with self.subTest(bad_mode=bad_mode):
                with self.assertRaises(llm_mod.LocalCLIDisallowedError):
                    llm_mod.build_llm_provider(
                        driver_type="claude",
                        model="claude-sonnet",
                        mode=bad_mode,
                        env={"PERENNOTE_MODE": bad_mode},
                    )

        # Unset env variable fails closed.
        with self.assertRaises(llm_mod.LocalCLIDisallowedError):
            llm_mod.build_llm_provider(driver_type="agy", model="gemini", env={})

        # Option injection and whitespace/control chars in model refused.
        for bad_model in ("--dangerously-skip-permissions", "-m", "foo bar", "foo\nbar", "bad\x00model"):
            with self.subTest(bad_model=bad_model):
                with self.assertRaises(llm_mod.LLMConfigError):
                    llm_mod.validate_model_name(bad_model)

    def test_cli_timeout_kills_process_group_and_caps_stdout_stderr(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            pid_file = base / "grandchild.pid"
            hang_script = _write_mock_cli_script(
                base / "hang.py",
                f"""
import subprocess, sys, time
from pathlib import Path

child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
Path({str(pid_file)!r}).write_text(str(child.pid), encoding="utf-8")
time.sleep(30)
""",
            )
            provider = llm_mod.LocalCLILLMProvider(
                driver_type="claude",
                mode="solo",
                env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
                executable_override=hang_script,
            )
            with self.assertRaises(llm_mod.LLMTimeoutError):
                asyncio.run(provider.generate_variants(self._sample_context(), timeout_seconds=0.4))

            # Verify grandchild spawned inside the session process group was killed too.
            time.sleep(0.15)
            if pid_file.exists():
                gc_pid = int(pid_file.read_text(encoding="utf-8").strip())
                with self.assertRaises(ProcessLookupError):
                    os.kill(gc_pid, 0)

            # Stdout byte cap kills runaway CLI and raises LLMOutputLimitError.
            flood_script = _write_mock_cli_script(
                base / "flood.py",
                """
import sys
sys.stdout.write("A" * (50 * 1024))
sys.stdout.flush()
""",
            )
            capped_provider = llm_mod.LocalCLILLMProvider(
                driver_type="agy",
                mode="solo",
                env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
                executable_override=flood_script,
                max_stdout_bytes=1024,
            )
            with self.assertRaises(llm_mod.LLMOutputLimitError):
                asyncio.run(capped_provider.generate_variants(self._sample_context(), timeout_seconds=5.0))

            # Non-zero exit never leaks prompt-bearing raw stdout/stderr.
            leak_script = _write_mock_cli_script(
                base / "leak.py",
                """
import sys
data = sys.stdin.read()
sys.stderr.write("RAW_STDERR_ECHO: " + data + " sk-secret-token-999999999999\\n")
sys.stdout.write("RAW_STDOUT_ECHO: " + data)
sys.exit(2)
""",
            )
            fail_provider = llm_mod.LocalCLILLMProvider(
                driver_type="codex",
                mode="solo",
                env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
                executable_override=leak_script,
            )
            with self.assertRaises(llm_mod.LLMExecutionError) as cm:
                asyncio.run(fail_provider.generate_variants(self._sample_context(), timeout_seconds=5.0))
            err_msg = str(cm.exception)
            self.assertNotIn("SECRET-PRIVATE-TONE", err_msg)
            self.assertNotIn("RAW_STDERR_ECHO", err_msg)
            self.assertNotIn("RAW_STDOUT_ECHO", err_msg)
            self.assertNotIn("sk-secret-token", err_msg)

            # Large prompt (>80 KB) + noisy stderr (>80 KB) before draining stdin must not deadlock.
            large_script = _write_mock_cli_script(
                base / "large-noisy.py",
                f"""
import sys
sys.stderr.write("N" * (80 * 1024))
sys.stderr.flush()
_ = sys.stdin.read()
sys.stdout.write({_sample_variants_json()!r})
sys.stdout.flush()
""",
            )
            large_ctx = llm_mod.GenerationPromptContext(
                recipient_name="Jordan Ellis",
                writing_style_md="S" * (90 * 1024),
                include_writing_style=True,
            )
            large_provider = llm_mod.LocalCLILLMProvider(
                driver_type="claude",
                mode="solo",
                env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
                executable_override=large_script,
                max_stderr_bytes=4096,
            )
            variants = asyncio.run(large_provider.generate_variants(large_ctx, timeout_seconds=5.0))
            self.assertEqual(len(variants), 2)

    def test_strict_json_schema_validation_rejects_malformed_and_out_of_range(self) -> None:
        bad_payloads = [
            "",
            "not json at all",
            '{"variants": [{"label": "Only one", "subject": "Hi", "salutation": "Dear X,", "paragraphs": ["Hi"], "closing": "Best,"}]}',
            json.dumps(
                {
                    "variants": [
                        {"label": f"V{i}", "subject": "S", "salutation": "D", "paragraphs": ["P"], "closing": "C"}
                        for i in range(4)
                    ]
                }
            ),
            json.dumps(
                {
                    "variants": [
                        {"label": "A", "subject": "S", "salutation": "D", "paragraphs": [], "closing": "C"},
                        {"label": "B", "subject": "S", "salutation": "D", "paragraphs": ["P"], "closing": "C"},
                    ]
                }
            ),
            json.dumps(
                {
                    "variants": [
                        {"label": "A", "subject": "S", "salutation": "D", "paragraphs": ["P"]},
                        {"label": "B", "subject": "S", "salutation": "D", "paragraphs": ["P"], "closing": "C"},
                    ]
                }
            ),
        ]
        for bad in bad_payloads:
            with self.subTest(bad=bad[:40]):
                with self.assertRaises(llm_mod.LLMOutputValidationError):
                    llm_mod.parse_and_validate_variants(bad)

        # Fenced valid 2-variant JSON is accepted cleanly.
        fenced = f"```json\n{_sample_variants_json()}\n```"
        parsed = llm_mod.parse_and_validate_variants(fenced)
        self.assertEqual(len(parsed), 2)

    def test_http_drivers_contracts_and_redaction(self) -> None:
        resolver = _fake_resolver(
            {
                "api.openai.example": [(socket.AF_INET, "93.184.216.34")],
                "api.anthropic.example": [(socket.AF_INET, "93.184.216.34")],
            }
        )
        seen_requests: list[tuple[str, dict[str, str], dict[str, Any]]] = []
        raw_api_key = "sk-test-supersecret-key-424242"
        b64_api_key = base64.b64encode(raw_api_key.encode("utf-8")).decode("ascii")

        def _openai_handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            seen_requests.append((str(request.url), dict(request.headers), body))
            if body.get("model") == "trigger-error":
                return httpx.Response(
                    502,
                    text=(
                        f"Upstream error key={raw_api_key} b64={b64_api_key} "
                        "SECRET-PRIVATE-TONE: avoid mentioning job change."
                    ),
                )
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": _sample_variants_json()}}]},
            )

        def _anthropic_handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            seen_requests.append((str(request.url), dict(request.headers), body))
            return httpx.Response(
                200,
                json={"content": [{"type": "text", "text": _sample_variants_json()}]},
            )

        ctx = self._sample_context()

        # OpenAI-compatible contract
        oai = llm_mod.build_llm_provider(
            driver_type="openai_compatible",
            base_url="https://api.openai.example/v1",
            model="gpt-4o-mini",
            api_key=raw_api_key,
            mode="hosted",
            resolver=resolver,
            transport=httpx.MockTransport(_openai_handler),
        )
        oai_variants = asyncio.run(oai.generate_variants(ctx))
        self.assertEqual(len(oai_variants), 2)
        self.assertEqual(seen_requests[0][0], "https://93.184.216.34/v1/chat/completions")
        self.assertEqual(seen_requests[0][1]["host"], "api.openai.example")
        self.assertEqual(seen_requests[0][1]["authorization"], f"Bearer {raw_api_key}")

        # Anthropic Messages contract
        ant = llm_mod.build_llm_provider(
            driver_type="anthropic",
            base_url="https://api.anthropic.example",
            model="claude-sonnet-4-5",
            api_key=raw_api_key,
            mode="hosted",
            resolver=resolver,
            transport=httpx.MockTransport(_anthropic_handler),
        )
        ant_variants = asyncio.run(ant.generate_variants(ctx))
        self.assertEqual(len(ant_variants), 2)
        self.assertEqual(seen_requests[1][0], "https://93.184.216.34/v1/messages")
        self.assertEqual(seen_requests[1][1]["host"], "api.anthropic.example")
        self.assertEqual(seen_requests[1][1]["x-api-key"], raw_api_key)
        self.assertEqual(seen_requests[1][1]["anthropic-version"], llm_mod.DEFAULT_ANTHROPIC_VERSION)

        # Redaction of raw API key, base64 API key, and private_context on HTTP error
        oai_err = llm_mod.build_llm_provider(
            driver_type="openai_compatible",
            base_url="https://api.openai.example/v1",
            model="trigger-error",
            api_key=raw_api_key,
            mode="hosted",
            resolver=resolver,
            transport=httpx.MockTransport(_openai_handler),
        )
        with self.assertRaises(llm_mod.LLMExecutionError) as cm:
            asyncio.run(oai_err.generate_variants(ctx))
        msg = str(cm.exception)
        self.assertNotIn(raw_api_key, msg)
        self.assertNotIn(b64_api_key, msg)
        self.assertNotIn("SECRET-PRIVATE-TONE", msg)
        self.assertIn("[REDACTED]", msg)


# ---------------------------------------------------------------------------
# 3. API CRUD, encryption, hosted gating, tenant isolation, SSE, apply-variant
# ---------------------------------------------------------------------------


class TestLLMAPIAndJobs(unittest.TestCase):
    def _build_env(
        self,
        base: Path,
        *,
        mode: str = "solo",
        transport: httpx.AsyncBaseTransport | None = None,
        cli_overrides: dict[str, str] | None = None,
        pre_enqueue_hook: Any = None,
    ) -> tuple[Any, Engine, crypto_mod.KeyRing, _SpyMailTransport, dict[str, str]]:
        engine = _upgrade_sqlite_db(base / "perennote.db")
        kr = _make_key_ring()
        now = utc_now()
        with open_system_session(engine, reason="test seed") as s:
            s.add_all(
                [
                    Workspace(
                        id="ws-a",
                        name="Workspace A",
                        slug="ws-a",
                        from_name="Alex A",
                        from_email="alex@example.com",
                        writing_style_md="Initial workspace A style.",
                        created_at=now,
                        updated_at=now,
                    ),
                    Workspace(
                        id="ws-b",
                        name="Workspace B",
                        slug="ws-b",
                        from_name="Bailey B",
                        from_email="bailey@example.com",
                        writing_style_md="Workspace B private style.",
                        created_at=now,
                        updated_at=now,
                    ),
                ]
            )
            s.commit()

        ids: dict[str, str] = {}
        with open_workspace_session(engine, "ws-a") as sa:
            pa = Person(
                workspace_id="ws-a",
                name="Jordan Ellis",
                salutation_name="Jordan",
                private_notes="Private note for Jordan.",
                created_at=now,
                updated_at=now,
            )
            sa.add(pa)
            sa.flush()
            sa.add(
                PersonChannel(
                    workspace_id="ws-a",
                    person_id=pa.id,
                    channel_type="email",
                    value="jordan@example.com",
                    is_primary=True,
                    created_at=now,
                    updated_at=now,
                )
            )
            sg_a = SignerGroup(
                workspace_id="ws-a",
                name="Solo Alex",
                style_notes_md="Warm singular note.",
                is_default=True,
                created_at=now,
                updated_at=now,
            )
            sa.add(sg_a)
            sa.flush()
            draft_a = CardDraft(
                workspace_id="ws-a",
                person_id=pa.id,
                signer_group_id=sg_a.id,
                to_addrs_json=json.dumps(["jordan@example.com"]),
                subject="Initial Subject",
                salutation="Dear Jordan,",
                paragraphs_json=json.dumps(["Initial body."]),
                closing="Best,",
                created_at=now,
                updated_at=now,
            )
            sa.add(draft_a)
            sa.commit()
            ids["person_a"] = pa.id
            ids["sg_a"] = sg_a.id
            ids["draft_a"] = draft_a.id

        with open_workspace_session(engine, "ws-b") as sb:
            pb = Person(
                workspace_id="ws-b",
                name="Morgan Lee",
                salutation_name="Morgan",
                created_at=now,
                updated_at=now,
            )
            sb.add(pb)
            sb.flush()
            sg_b = SignerGroup(
                workspace_id="ws-b",
                name="Workspace B Signers",
                style_notes_md="B style.",
                is_default=True,
                created_at=now,
                updated_at=now,
            )
            sb.add(sg_b)
            sb.flush()
            draft_b = CardDraft(
                workspace_id="ws-b",
                person_id=pb.id,
                signer_group_id=sg_b.id,
                to_addrs_json=json.dumps(["morgan@example.com"]),
                subject="B Draft",
                created_at=now,
                updated_at=now,
            )
            sb.add(draft_b)
            sb.commit()
            ids["person_b"] = pb.id
            ids["sg_b"] = sg_b.id
            ids["draft_b"] = draft_b.id

        auth = _MultiWorkspaceTestAuth(
            {
                "ws-a": auth_mod.AuthContext(
                    workspace_id="ws-a",
                    user_id="alice@example.com",
                    email="alice@example.com",
                    role="owner",
                    is_instance_admin=False,
                ),
                "ws-b": auth_mod.AuthContext(
                    workspace_id="ws-b",
                    user_id="bob@example.com",
                    email="bob@example.com",
                    role="owner",
                    is_instance_admin=False,
                ),
            }
        )
        spy_mail = _SpyMailTransport()
        resolver = _fake_resolver(
            {
                "api.public.test": [(socket.AF_INET, "93.184.216.34")],
                "api.anthropic.com": [(socket.AF_INET, "93.184.216.34")],
                "localhost": [(socket.AF_INET, "127.0.0.1")],
            }
        )
        app = api_mod.create_app(
            engine=engine,
            data_dir=base,
            media_store=ms_mod.LocalMediaStoreAdapter(base / "media"),
            mail_transport=spy_mail,
            auth_adapter=auth,
            start_embedded_worker=False,
            sse_poll_interval=0.02,
            key_ring=kr,
            perennote_mode=mode,
            net_guard_resolver=resolver,
            llm_http_transport=transport,
            llm_cli_executables=cli_overrides,
            llm_pre_enqueue_hook=pre_enqueue_hook,
        )
        return app, engine, kr, spy_mail, ids

    def _headers(self, ws: str = "ws-a") -> dict[str, str]:
        return {
            "X-Test-Workspace": ws,
            "X-Requested-With": "perennote-app",
        }

    def test_encrypted_llm_backend_crud_masking_aad_and_tenant_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app, engine, kr, _spy, ids = self._build_env(Path(tmp), mode="hosted")
            try:
                client = TestClient(app)

                # Hosted mode refuses local CLI backend creation (HTTP 403) and private/http base_url (HTTP 422).
                r_cli = client.post(
                    "/api/llm-backends",
                    headers=self._headers("ws-a"),
                    json={"name": "Local Claude", "driver_type": "claude", "model": "sonnet"},
                )
                self.assertEqual(r_cli.status_code, 403)

                r_ssrf = client.post(
                    "/api/llm-backends",
                    headers=self._headers("ws-a"),
                    json={
                        "name": "Metadata",
                        "driver_type": "openai_compatible",
                        "model": "gpt-4o-mini",
                        "base_url": "https://169.254.169.254/v1",
                        "api_key": "sk-dummy",
                    },
                )
                self.assertEqual(r_ssrf.status_code, 422)

                r_http = client.post(
                    "/api/llm-backends",
                    headers=self._headers("ws-a"),
                    json={
                        "name": "Plain HTTP",
                        "driver_type": "openai_compatible",
                        "model": "gpt-4o-mini",
                        "base_url": "http://api.public.test/v1",
                    },
                )
                self.assertEqual(r_http.status_code, 422)

                # Create valid hosted HTTPS OpenAI-compatible backend with encrypted API key.
                secret_key = "sk-synthetic-aad-000000000"
                r_create = client.post(
                    "/api/llm-backends",
                    headers=self._headers("ws-a"),
                    json={
                        "name": "Primary OpenAI",
                        "driver_type": "openai_compatible",
                        "model": "gpt-4o-mini",
                        "base_url": "https://api.public.test/v1",
                        "api_key": secret_key,
                    },
                )
                self.assertEqual(r_create.status_code, 201, r_create.text)
                b1 = r_create.json()["backend"]
                self.assertTrue(b1["has_api_key"])
                self.assertTrue(b1["is_default"])
                self.assertNotIn(secret_key, r_create.text)

                # Verify raw DB row stores AEAD ciphertext bound by canonical AAD.
                with open_workspace_session(engine, "ws-a") as sa:
                    row = sa.scalars(select(LLMBackend).where(LLMBackend.id == b1["id"])).first()
                    assert row is not None and row.credential_id is not None
                    cred = sa.scalars(
                        select(WorkspaceCredential).where(WorkspaceCredential.id == row.credential_id)
                    ).first()
                    assert cred is not None
                    self.assertNotIn(secret_key, cred.ciphertext)
                    self.assertEqual(cred.purpose, jobs_mod.LLM_API_KEY_CREDENTIAL_PURPOSE)
                    decrypted = crypto_mod.decrypt_json(
                        cred.ciphertext,
                        workspace_id="ws-a",
                        credential_id=cred.id,
                        purpose=cred.purpose,
                        key_ring=kr,
                        expected_key_version=cred.key_version,
                    )
                    self.assertEqual(decrypted["api_key"], secret_key)
                    # Cross-workspace AAD transplant fails decryption!
                    with self.assertRaises(crypto_mod.CryptoError):
                        crypto_mod.decrypt_json(
                            cred.ciphertext,
                            workspace_id="ws-b",
                            credential_id=cred.id,
                            purpose=cred.purpose,
                            key_ring=kr,
                        )
                    cred_id_saved = cred.id

                # Masked GET never exposes plaintext key.
                r_list = client.get("/api/llm-backends", headers=self._headers("ws-a"))
                self.assertEqual(r_list.status_code, 200)
                self.assertNotIn(secret_key, r_list.text)
                self.assertTrue(r_list.json()["backends"][0]["has_api_key"])
                self.assertFalse(r_list.json()["capabilities"]["local_cli_allowed"])

                # Partial PATCH preserves encrypted API key.
                r_patch = client.patch(
                    f"/api/llm-backends/{b1['id']}",
                    headers=self._headers("ws-a"),
                    json={"name": "Primary OpenAI Renamed"},
                )
                self.assertEqual(r_patch.status_code, 200)
                self.assertTrue(r_patch.json()["backend"]["has_api_key"])
                with open_workspace_session(engine, "ws-a") as sa:
                    cred = sa.scalars(
                        select(WorkspaceCredential).where(WorkspaceCredential.id == cred_id_saved)
                    ).first()
                    assert cred is not None
                    self.assertEqual(
                        crypto_mod.decrypt_json(
                            cred.ciphertext,
                            workspace_id="ws-a",
                            credential_id=cred.id,
                            purpose=cred.purpose,
                            key_ring=kr,
                        )["api_key"],
                        secret_key,
                    )

                # Cross-workspace reads/updates/deletes return 404.
                self.assertEqual(
                    client.get(f"/api/llm-backends/{b1['id']}", headers=self._headers("ws-b")).status_code,
                    404,
                )
                self.assertEqual(
                    client.delete(f"/api/llm-backends/{b1['id']}", headers=self._headers("ws-b")).status_code,
                    404,
                )

                # Cross-workspace IDs on generation job enqueue return 404.
                for bad_ref in (
                    {"card_draft_id": ids["draft_b"]},
                    {"person_id": ids["person_b"]},
                    {"signer_group_id": ids["sg_b"]},
                ):
                    r_cross = client.post(
                        "/api/generation-jobs",
                        headers=self._headers("ws-a"),
                        json={"llm_backend_id": b1["id"], **bad_ref},
                    )
                    self.assertEqual(r_cross.status_code, 404, f"Expected 404 for {bad_ref}")

                # Hosted mode refuses solo-only Markdown import/export with HTTP 403.
                self.assertEqual(
                    client.get("/api/writing-style/export", headers=self._headers("ws-a")).status_code,
                    403,
                )
                self.assertEqual(
                    client.post(
                        "/api/writing-style/import",
                        headers=self._headers("ws-a"),
                        files={"file": ("style.md", b"# Style\n", "text/markdown")},
                    ).status_code,
                    403,
                )

                # Deleting backend atomically deletes its linked credential.
                r_del = client.delete(f"/api/llm-backends/{b1['id']}", headers=self._headers("ws-a"))
                self.assertEqual(r_del.status_code, 200)
                with open_workspace_session(engine, "ws-a") as sa:
                    self.assertIsNone(
                        sa.scalars(
                            select(WorkspaceCredential).where(WorkspaceCredential.id == cred_id_saved)
                        ).first()
                    )
            finally:
                engine.dispose()

    def test_solo_markdown_import_export_generation_sse_and_editable_draft_apply(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            secret_key = "sk-solo-redaction-test-999999999"
            hook_calls: list[tuple[str, str | None]] = []

            def _rate_hook(session: Any, workspace_id: str, backend_id: str | None, req: Any) -> None:
                hook_calls.append((workspace_id, backend_id))

            def _http_handler(request: httpx.Request) -> httpx.Response:
                body = json.loads(request.content.decode("utf-8"))
                if body.get("model") == "fail-model":
                    return httpx.Response(
                        500,
                        text=f"Provider failure key={secret_key} NON-DISCLOSABLE-PRIVATE-FACT",
                    )
                return httpx.Response(
                    200,
                    json={"choices": [{"message": {"content": _sample_variants_json()}}]},
                )

            app, engine, _kr, spy_mail, ids = self._build_env(
                base,
                mode="solo",
                transport=httpx.MockTransport(_http_handler),
                pre_enqueue_hook=_rate_hook,
            )
            try:
                client = TestClient(app)

                # Solo Markdown import/export for workspace and signer group.
                r_imp_ws = client.post(
                    "/api/writing-style/import",
                    headers=self._headers("ws-a"),
                    files={"file": ("style.md", b"# Personal Voice\nShort warm sentences.\n", "text/markdown")},
                )
                self.assertEqual(r_imp_ws.status_code, 200)
                self.assertIn("Short warm sentences.", r_imp_ws.json()["writing_style_md"])

                r_exp_ws = client.get("/api/writing-style/export", headers=self._headers("ws-a"))
                self.assertEqual(r_exp_ws.status_code, 200)
                self.assertIn("text/markdown", r_exp_ws.headers["content-type"])
                self.assertIn("Short warm sentences.", r_exp_ws.text)

                r_imp_sg = client.post(
                    "/api/writing-style/import",
                    headers=self._headers("ws-a"),
                    data={"signer_group_id": ids["sg_a"]},
                    files={"file": ("group.md", b"Override style for solo Alex.\n", "text/markdown")},
                )
                self.assertEqual(r_imp_sg.status_code, 200)

                r_exp_sg = client.get(
                    "/api/writing-style/export",
                    params={"signer_group_id": ids["sg_a"]},
                    headers=self._headers("ws-a"),
                )
                self.assertEqual(r_exp_sg.status_code, 200)
                self.assertIn("Override style for solo Alex.", r_exp_sg.text)

                # Oversized Markdown upload and PATCH /api/workspace writing_style_md rejected with HTTP 413.
                oversized = b"x" * (api_mod.MAX_WRITING_STYLE_BYTES + 10)
                r_big = client.post(
                    "/api/writing-style/import",
                    headers=self._headers("ws-a"),
                    files={"file": ("big.md", oversized, "text/markdown")},
                )
                self.assertEqual(r_big.status_code, 413)
                r_big_ws = client.patch(
                    "/api/workspace",
                    headers=self._headers("ws-a"),
                    json={"writing_style_md": oversized.decode("ascii")},
                )
                self.assertEqual(r_big_ws.status_code, 413)

                # Create two backends: one succeeding, one failing (to test redacted SSE error).
                r_ok_b = client.post(
                    "/api/llm-backends",
                    headers=self._headers("ws-a"),
                    json={
                        "name": "Local Proxy OK",
                        "driver_type": "openai_compatible",
                        "model": "gpt-4o-mini",
                        "base_url": "http://localhost:11434/v1",
                        "api_key": secret_key,
                    },
                )
                self.assertEqual(r_ok_b.status_code, 201)
                ok_backend_id = r_ok_b.json()["backend"]["id"]

                r_fail_b = client.post(
                    "/api/llm-backends",
                    headers=self._headers("ws-a"),
                    json={
                        "name": "Local Proxy Fail",
                        "driver_type": "openai_compatible",
                        "model": "fail-model",
                        "base_url": "http://localhost:11434/v1",
                        "api_key": secret_key,
                    },
                )
                self.assertEqual(r_fail_b.status_code, 201)
                fail_backend_id = r_fail_b.json()["backend"]["id"]

                # Enqueue generation job, verify pre-enqueue hook ran, run worker once, inspect SSE.
                r_job = client.post(
                    "/api/generation-jobs",
                    headers=self._headers("ws-a"),
                    json={
                        "llm_backend_id": ok_backend_id,
                        "card_draft_id": ids["draft_a"],
                        "approved_context": "Met at conference",
                        "private_context": "NON-DISCLOSABLE-PRIVATE-FACT",
                    },
                )
                self.assertEqual(r_job.status_code, 201, r_job.text)
                job_id = r_job.json()["job"]["id"]
                self.assertEqual(len(hook_calls), 1)

                # Execute queued job through AsyncJobRunner
                claimed = asyncio.run(app.state.job_runner.run_once())
                self.assertIsNotNone(claimed)
                self.assertEqual(claimed.job_id, job_id)

                # DB-polled SSE streams terminal succeeded snapshot
                with client.stream(
                    "GET", f"/api/jobs/{job_id}/events", headers=self._headers("ws-a")
                ) as resp:
                    self.assertEqual(resp.status_code, 200)
                    sse_body = "".join(resp.iter_text())
                self.assertIn("event: status", sse_body)
                self.assertIn('"status": "succeeded"', sse_body)
                self.assertIn('"variants_count": 2', sse_body)

                # Apply variant 1 into editable draft; verify zero mail/schedule calls.
                r_apply = client.post(
                    f"/api/generation-jobs/{job_id}/apply",
                    headers=self._headers("ws-a"),
                    json={"variant_index": 1, "card_draft_id": ids["draft_a"]},
                )
                self.assertEqual(r_apply.status_code, 200, r_apply.text)
                applied_draft = r_apply.json()["draft"]
                self.assertEqual(applied_draft["subject"], "Grateful for your friendship")
                self.assertEqual(len(spy_mail.send_calls), 0)
                with open_workspace_session(engine, "ws-a") as sa:
                    self.assertEqual(len(sa.scalars(select(ScheduledJob)).all()), 0)
                    self.assertEqual(len(sa.scalars(select(SentMessage)).all()), 0)

                # Failing job streams redacted SSE error without leaking secret or private_context.
                r_fjob = client.post(
                    "/api/generation-jobs",
                    headers=self._headers("ws-a"),
                    json={
                        "llm_backend_id": fail_backend_id,
                        "card_draft_id": ids["draft_a"],
                        "private_context": "NON-DISCLOSABLE-PRIVATE-FACT",
                    },
                )
                self.assertEqual(r_fjob.status_code, 201)
                fjob_id = r_fjob.json()["job"]["id"]
                asyncio.run(app.state.job_runner.run_once())

                with client.stream(
                    "GET", f"/api/jobs/{fjob_id}/events", headers=self._headers("ws-a")
                ) as fresp:
                    self.assertEqual(fresp.status_code, 200)
                    fail_sse = "".join(fresp.iter_text())
                self.assertIn('"status": "failed"', fail_sse)
                self.assertNotIn(secret_key, fail_sse)
                self.assertNotIn("NON-DISCLOSABLE-PRIVATE-FACT", fail_sse)
            finally:
                engine.dispose()

    def test_timeout_generation_job_transitions_to_timed_out_via_job_runner(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            hang_script = _write_mock_cli_script(
                base / "slow-cli.py",
                "import time; time.sleep(10)",
            )
            app, engine, _kr, _spy, ids = self._build_env(
                base,
                mode="solo",
                cli_overrides={"claude": hang_script},
            )
            try:
                client = TestClient(app)
                r_b = client.post(
                    "/api/llm-backends",
                    headers=self._headers("ws-a"),
                    json={"name": "Slow Claude", "driver_type": "claude"},
                )
                self.assertEqual(r_b.status_code, 201)
                b_id = r_b.json()["backend"]["id"]

                r_j = client.post(
                    "/api/generation-jobs",
                    headers=self._headers("ws-a"),
                    json={
                        "llm_backend_id": b_id,
                        "card_draft_id": ids["draft_a"],
                        "timeout_seconds": 1,
                    },
                )
                self.assertEqual(r_j.status_code, 201)
                j_id = r_j.json()["job"]["id"]

                asyncio.run(app.state.job_runner.run_once())

                r_get = client.get(f"/api/generation-jobs/{j_id}", headers=self._headers("ws-a"))
                self.assertEqual(r_get.status_code, 200)
                self.assertEqual(r_get.json()["job"]["status"], "timed_out")
            finally:
                engine.dispose()


# ---------------------------------------------------------------------------
# 4. Cross-IPD 90cey-diz74 / 54xuq-qad94 Playwright UI Studio Verification
# ---------------------------------------------------------------------------


class TestLLMStudioPlaywrightUI(unittest.TestCase):
    def test_studio_0_1_multi_backend_selectors_voice_style_sse_and_sandboxed_xss(self) -> None:
        if not (DIST_DIR / "index.html").is_file():
            self.fail(
                f"Compiled frontend bundle missing at {DIST_DIR}. "
                "Run `npm --prefix frontend run build` first."
            )
        from playwright.sync_api import sync_playwright

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            engine = _upgrade_sqlite_db(base / "studio.db")
            kr = _make_key_ring()
            now = utc_now()
            captured_prompts: list[dict[str, Any]] = []
            xss_probe_hits: list[str] = []

            with open_system_session(engine, reason="ui llm test seed") as s:
                s.add(
                    Workspace(
                        id="ws-ui",
                        name="LLM Studio Test",
                        slug="llm-studio",
                        from_name="Alex Rivera",
                        from_email="alex@example.com",
                        writing_style_md="WORKSPACE-STYLE-MARKER: Keep notes warm and concise.",
                        created_at=now,
                        updated_at=now,
                    )
                )
                s.commit()

            with open_workspace_session(engine, "ws-ui") as ws:
                person = Person(
                    workspace_id="ws-ui",
                    name="Jordan Ellis",
                    salutation_name="Jordan",
                    created_at=now,
                    updated_at=now,
                )
                ws.add(person)
                ws.flush()
                ws.add(
                    PersonChannel(
                        workspace_id="ws-ui",
                        person_id=person.id,
                        channel_type="email",
                        value="jordan@example.com",
                        is_primary=True,
                        created_at=now,
                        updated_at=now,
                    )
                )
                s1 = Signer(workspace_id="ws-ui", display_name="Alex Rivera", signature_name="Alex")
                s2 = Signer(workspace_id="ws-ui", display_name="Sam Rivera", signature_name="Sam")
                ws.add_all([s1, s2])
                ws.flush()

                sg_solo = SignerGroup(
                    workspace_id="ws-ui",
                    name="Solo Alex",
                    closing_default="Warmly,",
                    style_notes_md="SOLO-STYLE-OVERRIDE: Crisp individual voice.",
                    is_default=True,
                    created_at=now,
                    updated_at=now,
                )
                sg_couple = SignerGroup(
                    workspace_id="ws-ui",
                    name="Alex & Sam",
                    closing_default="With love,",
                    style_notes_md="COUPLE-STYLE-OVERRIDE: Shared family warmth.",
                    is_default=False,
                    created_at=now,
                    updated_at=now,
                )
                ws.add_all([sg_solo, sg_couple])
                ws.flush()
                ws.add_all(
                    [
                        SignerGroupMember(workspace_id="ws-ui", signer_group_id=sg_solo.id, signer_id=s1.id, position=0),
                        SignerGroupMember(workspace_id="ws-ui", signer_group_id=sg_couple.id, signer_id=s1.id, position=0),
                        SignerGroupMember(workspace_id="ws-ui", signer_group_id=sg_couple.id, signer_id=s2.id, position=1),
                    ]
                )
                ws.commit()
                sg_couple_id = sg_couple.id
                person_id = person.id

            def _mock_llm_http(request: httpx.Request) -> httpx.Response:
                body = json.loads(request.content.decode("utf-8"))
                captured_prompts.append(body)
                return httpx.Response(
                    200,
                    json={"choices": [{"message": {"content": _sample_variants_json(include_xss=True)}}]},
                )

            spy_mail = _SpyMailTransport()
            resolver = _fake_resolver({"api.studio.test": [(socket.AF_INET, "93.184.216.34")]})
            app = api_mod.create_app(
                engine=engine,
                data_dir=base,
                media_store=ms_mod.LocalMediaStoreAdapter(base / "media"),
                mail_transport=spy_mail,
                auth_adapter=auth_mod.LocalDevAuthAdapter(
                    engine,
                    mode="solo",
                    default_workspace_id="ws-ui",
                    user_id="alex@example.com",
                ),
                start_embedded_worker=True,
                worker_lock_path=base / "worker.lock",
                sse_poll_interval=0.05,
                static_dist_dir=DIST_DIR,
                key_ring=kr,
                perennote_mode="solo",
                net_guard_resolver=resolver,
                llm_http_transport=httpx.MockTransport(_mock_llm_http),
            )

            @app.get("/api/xss-llm-probe")
            def _xss_probe() -> dict[str, bool]:
                xss_probe_hits.append("hit")
                return {"hit": True}

            page_errors: list[str] = []
            try:
                with _LiveUvicornServer(app) as srv:
                    with sync_playwright() as p:
                        try:
                            browser = _launch_chromium(p)
                        except FileNotFoundError as exc:
                            self.skipTest(str(exc))

                        page = browser.new_page(viewport={"width": 1380, "height": 920})
                        page.on("pageerror", lambda e: page_errors.append(str(e)))
                        page.goto(f"{srv.base_url}/", wait_until="networkidle")

                        # 0 backends: Composer shows disabled placeholder + Settings link.
                        page.click("#nav-composer")
                        page.wait_for_selector("#llmDisabledPlaceholder")
                        self.assertTrue(page.is_disabled("#llmGenerateDisabledBtn"))
                        page.click("#llmGoToSettingsBtn")
                        page.wait_for_selector("#llmBackendsSection")

                        # Solo mode shows local CLI options and solo Markdown import/export buttons.
                        driver_opts = page.locator("#llmBackendDriverSelect option").all_text_contents()
                        self.assertTrue(any("claude" in o for o in driver_opts))
                        self.assertTrue(page.is_visible("#wsStyleExportBtn"))

                        # Configure 1st backend in Settings.
                        page.fill("#llmBackendNameInput", "Primary OpenAI")
                        page.select_option("#llmBackendDriverSelect", "openai_compatible")
                        page.fill("#llmBackendModelInput", "gpt-4o-mini")
                        page.fill("#llmBackendBaseUrlInput", "https://api.studio.test/v1")
                        page.fill("#llmBackendApiKeyInput", "sk-ui-secret-111111111")
                        page.click("#saveLlmBackendBtn")
                        page.wait_for_selector("#llmBackendsTable tbody tr")

                        # 1 backend: Composer auto-selects it without dropdown clutter.
                        page.click("#nav-composer")
                        page.wait_for_selector("#llmGeneratorPanel")
                        self.assertTrue(page.is_visible("#llmSingleBackendBadge"))
                        self.assertEqual(page.locator("#composerLlmBackendSelect").count(), 0)

                        # Configure 2nd backend -> >1 backends shows selector defaulting to workspace default.
                        page.click("#llmOpenSettingsLinkBtn")
                        page.wait_for_selector("#llmBackendForm")
                        page.fill("#llmBackendNameInput", "Secondary OpenAI")
                        page.select_option("#llmBackendDriverSelect", "openai_compatible")
                        page.fill("#llmBackendModelInput", "gpt-4o")
                        page.fill("#llmBackendBaseUrlInput", "https://api.studio.test/v1")
                        page.fill("#llmBackendApiKeyInput", "sk-ui-secret-222222222")
                        page.click("#saveLlmBackendBtn")
                        page.wait_for_function(
                            "() => document.querySelectorAll('#llmBackendsTable tbody tr').length === 2"
                        )

                        page.click("#nav-composer")
                        page.wait_for_selector("#composerLlmBackendSelect")
                        selected_text = page.locator("#composerLlmBackendSelect option:checked").inner_text()
                        self.assertIn("Primary OpenAI", selected_text)

                        # Select recipient & 2-signer couple group -> verify plural voice + style override active.
                        page.select_option("#draftTargetIdSelect", person_id)
                        self.assertIn('Singular ("I")', page.locator("#llmActiveStyleSummary").inner_text())
                        page.select_option("#draftSignerGroupSelect", sg_couple_id)
                        summary_text = page.locator("#llmActiveStyleSummary").inner_text()
                        self.assertIn('Plural ("We")', summary_text)
                        self.assertIn("style override active", summary_text)

                        # Run generation with writing style enabled -> live SSE -> 2 side-by-side variants.
                        page.fill("#llmApprovedContextInput", "Congrats on your exhibition")
                        page.fill("#llmPrivateContextInput", "PRIVATE-UI-CONTEXT")
                        page.click("#llmGenerateBtn")
                        page.wait_for_selector("#llmVariantPicker .variant-card", timeout=15000)
                        self.assertEqual(page.locator("#llmVariantPicker .variant-card").count(), 2)
                        self.assertIn("succeeded", page.locator("#llmJobProgressPanel").inner_text().lower())

                        # Verify prompt included plural voice + workspace style + couple override.
                        self.assertGreaterEqual(len(captured_prompts), 1)
                        user_msg = captured_prompts[-1]["messages"][1]["content"]
                        sys_msg = captured_prompts[-1]["messages"][0]["content"]
                        self.assertIn("plural first-person voice", sys_msg)
                        self.assertIn("WORKSPACE-STYLE-MARKER", user_msg)
                        self.assertIn("COUPLE-STYLE-OVERRIDE", user_msg)

                        # Toggle writing style OFF and regenerate to verify toggle omits styles.
                        page.uncheck("#llmIncludeWritingStyleCheckbox")
                        page.click("#llmGenerateBtn")
                        page.wait_for_function(
                            "() => document.querySelectorAll('#llmVariantPicker .variant-card').length === 2",
                            timeout=15000,
                        )
                        # Wait until second prompt arrives.
                        deadline = time.monotonic() + 10.0
                        while len(captured_prompts) < 2 and time.monotonic() < deadline:
                            time.sleep(0.05)
                        self.assertGreaterEqual(len(captured_prompts), 2)
                        user_msg_off = captured_prompts[-1]["messages"][1]["content"]
                        self.assertNotIn("WORKSPACE-STYLE-MARKER", user_msg_off)
                        self.assertNotIn("COUPLE-STYLE-OVERRIDE", user_msg_off)

                        # Variant 0 contains <script>; escaped text in picker AND blocked in sandboxed iframe!
                        variant0_text = page.locator("#llmVariantPicker .variant-card").first.inner_text()
                        self.assertIn("<script>", variant0_text)
                        page.click("#useVariantBtn-0")
                        page.wait_for_timeout(450)

                        # Verify script never executed in top window or sandboxed preview iframe.
                        self.assertFalse(page.evaluate("() => Boolean(window.__perennoteXss)"))
                        self.assertEqual(xss_probe_hits, [])
                        iframe_el = page.locator("#cardPreviewIframe")
                        self.assertEqual(iframe_el.get_attribute("sandbox"), "")
                        self.assertIn("default-src 'none'", iframe_el.get_attribute("srcdoc") or "")

                        # Zero mail/schedule invocations throughout entire LLM workflow.
                        self.assertEqual(len(spy_mail.send_calls), 0)
                        with open_workspace_session(engine, "ws-ui") as ws_check:
                            self.assertEqual(len(ws_check.scalars(select(ScheduledJob)).all()), 0)

                        browser.close()
                self.assertEqual(page_errors, [])
            finally:
                engine.dispose()

    def test_hosted_mode_hides_local_cli_options_and_solo_markdown_buttons(self) -> None:
        if not (DIST_DIR / "index.html").is_file():
            self.fail(f"Compiled frontend bundle missing at {DIST_DIR}.")
        from playwright.sync_api import sync_playwright

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            engine = _upgrade_sqlite_db(base / "hosted.db")
            now = utc_now()
            with open_system_session(engine, reason="hosted ui seed") as s:
                s.add(
                    Workspace(
                        id="ws-hosted",
                        name="Hosted Studio",
                        slug="hosted-studio",
                        created_at=now,
                        updated_at=now,
                    )
                )
                s.commit()

            app = api_mod.create_app(
                engine=engine,
                data_dir=base,
                media_store=ms_mod.LocalMediaStoreAdapter(base / "media"),
                mail_transport=_SpyMailTransport(),
                auth_adapter=_MultiWorkspaceTestAuth(
                    {
                        "ws-a": auth_mod.AuthContext(
                            workspace_id="ws-hosted",
                            user_id="host@example.com",
                            email="host@example.com",
                            role="owner",
                            is_instance_admin=False,
                            auth_method="oidc",
                        )
                    }
                ),
                start_embedded_worker=False,
                static_dist_dir=DIST_DIR,
                key_ring=_make_key_ring(),
                perennote_mode="hosted",
            )
            try:
                with _LiveUvicornServer(app) as srv:
                    with sync_playwright() as p:
                        try:
                            browser = _launch_chromium(p)
                        except FileNotFoundError as exc:
                            self.skipTest(str(exc))
                        page = browser.new_page(viewport={"width": 1280, "height": 860})
                        page.goto(f"{srv.base_url}/", wait_until="networkidle")
                        page.click("#nav-settings")
                        page.wait_for_selector("#llmBackendDriverSelect")
                        opts = page.locator("#llmBackendDriverSelect option").all_text_contents()
                        self.assertEqual(len(opts), 2)
                        for cli_name in ("claude", "agy", "codex", "opencode", "kiro-cli"):
                            self.assertFalse(any(cli_name in o for o in opts))
                        self.assertEqual(page.locator("#wsStyleImportBtn").count(), 0)
                        self.assertEqual(page.locator("#wsStyleExportBtn").count(), 0)
                        browser.close()
            finally:
                engine.dispose()


# ---------------------------------------------------------------------------
# 5. Opt-in Manual Live CLI Smoke Test (skipped by default in CI)
# ---------------------------------------------------------------------------


@unittest.skipUnless(
    os.environ.get("PERENNOTE_RUN_LIVE_CLI_SMOKE") == "1",
    "Opt-in manual live CLI smoke test; set PERENNOTE_RUN_LIVE_CLI_SMOKE=1 PERENNOTE_MODE=solo to run.",
)
class TestLiveCLISmoke(unittest.TestCase):
    """Manual smoke test exercising installed local LLM CLIs with synthetic data."""

    def test_installed_local_clis_return_valid_variants(self) -> None:
        requested = (os.environ.get("PERENNOTE_LIVE_CLIS") or "").strip()
        drivers = (
            [d.strip() for d in requested.split(",") if d.strip()]
            if requested
            else sorted(llm_mod.LOCAL_CLI_DRIVERS)
        )
        ctx = llm_mod.GenerationPromptContext(
            recipient_name="Synthetic Contact",
            recipient_salutation="Sam",
            occasion_type="thanks",
            approved_context="Thank you for lending the gardening book last weekend.",
            private_context="Keep the note brief and friendly.",
            signer_group_name="Alex",
            signer_names=("Alex",),
            include_writing_style=True,
            writing_style_md="Plain, warm, two short paragraphs.",
        )
        ran_any = False
        for driver in drivers:
            if shutil.which(driver) is None:
                continue
            ran_any = True
            with self.subTest(driver=driver):
                provider = llm_mod.build_llm_provider(driver_type=driver, mode="solo")
                variants = asyncio.run(provider.generate_variants(ctx, timeout_seconds=60.0))
                self.assertGreaterEqual(len(variants), 2)
                self.assertLessEqual(len(variants), 3)
        if not ran_any:
            self.skipTest("None of the requested local CLIs are installed on PATH.")


if __name__ == "__main__":
    unittest.main()
