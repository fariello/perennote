"""Unit, ASGI API, and Playwright end-to-end tests for Milestone 2a (90cey-diz74).

Covers:
1. ``perennote/media_pipeline.py``: codec availability, magic-byte validation,
   refusal of SVG/HTML/corrupt/polyglot/>25 MP (before decode)/>20 MB (HTTP 413),
   EXIF orientation tag 6 transposition, zero remaining EXIF/GPS/XMP/ICC/comment
   tags, <=1120 px and <=180 KB JPEG photo derivative budget, optional crop
   validation, raw upload discard, and transparent PNG signature alpha preservation.
2. ``perennote/card_renderer.py``: strict URL scheme allowlist (``https:``,
   ``http:``, ``mailto:``, ``tel:`` only), HTML escaping, 0/1/2/>2-signer
   desktop/mobile HTML and plain-text rendering across all three photo layouts
   (``top_banner``, ``framed_inset``, ``bottom_keepsake``), ``omit_private_footer``
   seam, and RFC 5322 ``multipart/alternative`` + ``multipart/related`` inline
   ``cid:`` ``.eml`` assembly.
3. FastAPI ASGI API: workspace-scoped ``signers``, ordered ``signer_groups``
   (reorder, duplicate refusal, ``style_notes_md``), ``media_assets`` upload/get/
   delete with security headers, cross-workspace HTTP 404/FK isolation, HTTP 409
   in-use conflict leaving blobs intact on rollback vs. committed delete removing
   blobs via ``MediaStoreAdapter``, and end-to-end household + standalone ad-hoc
   ``.eml`` delivery/archiving with ``interaction_participants`` intact after
   household departure.
4. Playwright end-to-end UI and viewport tests: Signers & Media management,
   discard notice, inline error handling (rejected SVG, unsafe URL, HTTP 409
   in-use delete), keyboard-operable member reordering, all three photo layouts,
   sandboxed ``<iframe sandbox="" />`` CSP blocking ``<script>`` injection, and
   responsive desktop vs. mobile (``375x812`` and ``480x800``) vertical stacking
   (``cell2.y >= cell1.y + cell1.height``) with zero horizontal overflow
   (``scrollWidth <= clientWidth``).
"""

from __future__ import annotations

import asyncio
import io
import os
import random
import shutil
import socket
import stat
import struct
import tempfile
import threading
import time
import unittest
import zlib
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from pathlib import Path
from typing import Any
from unittest import mock

import httpx
import uvicorn
from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig
from fastapi import FastAPI
from PIL import Image, ImageDraw, PngImagePlugin
from sqlalchemy import Engine, select

from perennote import api as api_mod
from perennote import auth as auth_mod
from perennote import card_renderer as cr_mod
from perennote import crypto as crypto_mod
from perennote import mail_transport as mt_mod
from perennote import mailer as mailer_mod
from perennote import media_pipeline as mp_mod
from perennote import media_store as ms_mod
from perennote.db_session import (
    create_db_engine,
    open_system_session,
    open_workspace_session,
)
from perennote.models import (
    Household,
    Interaction,
    InteractionParticipant,
    MediaAsset,
    Person,
    PersonChannel,
    Workspace,
    WorkspaceCredential,
    utc_now,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
DIST_DIR = REPO_ROOT / "perennote" / "static" / "dist"
CSRF_HEADERS = {"X-Requested-With": "perennote-app"}


def _upgrade_sqlite_db(db_path: Path) -> Engine:
    db_url = f"sqlite:///{db_path}"
    cfg = AlembicConfig(str(REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO_ROOT / "perennote" / "migrations"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    alembic_command.upgrade(cfg, "head")
    return create_db_engine(db_url)


def _seed_workspace(
    engine: Engine,
    *,
    workspace_id: str,
    name: str,
    slug: str,
    from_email: str = "sender@example.com",
    from_name: str = "Studio Sender",
) -> str:
    now = utc_now()
    with open_system_session(engine, reason="signers media test workspace seed") as session:
        session.add(
            Workspace(
                id=workspace_id,
                name=name,
                slug=slug,
                from_name=from_name,
                from_email=from_email,
                default_bcc_email="archive@example.com",
                location="Boston, MA",
                created_at=now,
                updated_at=now,
            )
        )
        session.commit()
    return workspace_id


def _seed_smtp_credential(
    engine: Engine,
    workspace_id: str,
    key_ring: crypto_mod.KeyRing,
    *,
    cred_id: str = "cred-smtp-m2a",
) -> str:
    key_ver, env_json = crypto_mod.encrypt_json(
        {
            "host": "smtp.example.com",
            "port": 587,
            "username": "sender@example.com",
            "password": "synthetic-smtp-password",
            "tls_mode": "starttls",
        },
        workspace_id=workspace_id,
        credential_id=cred_id,
        purpose="smtp",
        key_ring=key_ring,
    )
    now = utc_now()
    with open_workspace_session(engine, workspace_id) as session:
        session.add(
            WorkspaceCredential(
                id=cred_id,
                workspace_id=workspace_id,
                purpose="smtp",
                label="Synthetic SMTP",
                key_version=key_ver,
                ciphertext=env_json,
                created_at=now,
                updated_at=now,
            )
        )
        session.commit()
    return cred_id


def _make_exif_gps_oriented_jpeg(
    width: int = 400,
    height: int = 200,
    *,
    orientation: int = 6,
    add_xmp_and_comment: bool = True,
) -> bytes:
    """Create a synthetic landscape JPEG with EXIF Orientation=6, GPS, ICC, XMP, and comment."""
    img = Image.new("RGB", (width, height), (240, 236, 224))
    draw = ImageDraw.Draw(img)
    # Distinct colored quadrants so orientation transposition is verifiable.
    draw.rectangle((0, 0, width // 2 - 1, height // 2 - 1), fill=(210, 40, 40))  # red top-left
    draw.rectangle((width // 2, 0, width - 1, height // 2 - 1), fill=(40, 160, 60))  # green top-right
    draw.rectangle((0, height // 2, width // 2 - 1, height - 1), fill=(40, 80, 200))  # blue bottom-left
    draw.rectangle((width // 2, height // 2, width - 1, height - 1), fill=(220, 180, 40))  # gold bottom-right

    exif = Image.Exif()
    exif[274] = orientation  # Orientation tag 6 (90 deg CW -> portrait 200x400)
    exif[271] = "SyntheticCam"  # Make
    exif[305] = "SyntheticCameraOS 1.0"  # Software
    exif[315] = "Synthetic Photographer"  # Artist
    # GPS IFD (tag 34853 / 0x8825)
    exif[34853] = {
        1: "N",
        2: (42.0, 21.0, 36.0),
        3: "W",
        4: (71.0, 3.0, 29.0),
    }

    buf = io.BytesIO()
    img.save(
        buf,
        format="JPEG",
        quality=92,
        exif=exif.tobytes(),
        icc_profile=b"SYNTHETIC-ICC-PROFILE-PAYLOAD-0001",
    )
    raw = buf.getvalue()

    if add_xmp_and_comment:
        # Inject an APP1 XMP segment and a COM comment segment right after SOI (0xFFD8).
        xmp_payload = (
            b"http://ns.adobe.com/xap/1.0/\x00"
            b'<x:xmpmeta xmlns:x="adobe:ns:meta/">SYNTHETIC_XMP_TAG</x:xmpmeta>'
        )
        xmp_seg = b"\xff\xe1" + struct.pack(">H", len(xmp_payload) + 2) + xmp_payload
        com_payload = b"SYNTHETIC_CAMERA_COMMENT_SECRET"
        com_seg = b"\xff\xfe" + struct.pack(">H", len(com_payload) + 2) + com_payload
        raw = raw[:2] + xmp_seg + com_seg + raw[2:]
    return raw


def _make_high_entropy_jpeg(width: int = 1800, height: int = 1200) -> bytes:
    """Generate a deterministic noisy high-res JPEG (>1120 px and >300 KB raw)."""
    rng = random.Random(42)
    # Build pixel blocks with strong color variation so JPEG compression must work.
    pixel_data = bytes(rng.getrandbits(8) for _ in range(width * height * 3))
    img = Image.frombytes("RGB", (width, height), pixel_data)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=95)
    return buf.getvalue()


def _make_transparent_signature_png(width: int = 360, height: int = 120) -> bytes:
    """Create a synthetic transparent RGBA signature PNG with tEXt and EXIF metadata."""
    img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    # Synthetic smooth ink curve across the middle; corners stay fully transparent (alpha == 0).
    draw.line(
        [(30, 80), (90, 35), (150, 85), (210, 40), (280, 75), (330, 50)],
        fill=(22, 46, 74, 255),
        width=6,
    )
    pnginfo = PngImagePlugin.PngInfo()
    pnginfo.add_text("Comment", "SYNTHETIC_SIG_COMMENT_STRIP_ME")
    exif = Image.Exif()
    exif[305] = "SyntheticPenApp"
    buf = io.BytesIO()
    img.save(buf, format="PNG", pnginfo=pnginfo, exif=exif.tobytes())
    return buf.getvalue()


def _make_synthetic_webp(width: int = 320, height: int = 200) -> bytes:
    img = Image.new("RGB", (width, height), (60, 120, 150))
    draw = ImageDraw.Draw(img)
    draw.ellipse((40, 20, 280, 180), fill=(220, 195, 110))
    buf = io.BytesIO()
    img.save(buf, format="WEBP", quality=90)
    return buf.getvalue()


def _make_pixel_bomb_png_header(width: int = 6000, height: int = 5000) -> bytes:
    """Build a tiny valid-header PNG declaring >25 MP (30 MP) without allocating 30 MP in tests."""

    def _chunk(ctype: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(ctype + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + ctype + payload + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    # Minimal compressed stub; rejection must occur on header dimensions BEFORE pixel decode.
    idat = zlib.compress(b"\x00" * 16)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


class _FakeSMTPServer:
    def __init__(self, sent_log: list[dict[str, Any]]) -> None:
        self._sent_log = sent_log

    def __enter__(self) -> "_FakeSMTPServer":
        return self

    def __exit__(self, *_args: Any) -> None:
        return None

    def ehlo(self) -> tuple[int, bytes]:
        return (250, b"OK")

    def starttls(self, context: Any = None) -> tuple[int, bytes]:
        return (220, b"Ready")

    def login(self, _user: str, _password: str) -> tuple[int, bytes]:
        return (235, b"OK")

    def send_message(
        self,
        msg: EmailMessage,
        from_addr: str | None = None,
        to_addrs: list[str] | None = None,
    ) -> dict[str, Any]:
        self._sent_log.append(
            {
                "from_addr": from_addr,
                "to_addrs": list(to_addrs or []),
                "subject": str(msg.get("Subject", "")),
                "raw_bytes": msg.as_bytes(),
            }
        )
        return {}


class _MultiWorkspaceTestAuthAdapter(auth_mod.AuthAdapter):
    """Test auth adapter selecting workspace via ``X-Test-Workspace`` header."""

    def __init__(self, default_workspace_id: str) -> None:
        self.default_workspace_id = default_workspace_id

    def authenticate(self, request: Any) -> auth_mod.AuthContext:
        wid = (request.headers.get("x-test-workspace") or self.default_workspace_id).strip()
        return auth_mod.AuthContext(
            workspace_id=wid,
            user_id=f"user-{wid}",
            email=f"user-{wid}@example.com",
            role="owner",
            is_instance_admin=False,
            auth_method="test-header",
        )

    def validate_csrf(self, request: Any, ctx: auth_mod.AuthContext) -> None:
        if request.method.upper() in ("POST", "PUT", "PATCH", "DELETE"):
            if request.headers.get("x-requested-with") != "perennote-app":
                raise RuntimeError("Missing CSRF test header")


class _LiveUvicornServer:
    def __init__(self, app: FastAPI) -> None:
        self.app = app
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        self.port = sock.getsockname()[1]
        sock.close()
        self.config = uvicorn.Config(
            app=self.app,
            host="127.0.0.1",
            port=self.port,
            log_level="warning",
            lifespan="on",
        )
        self.server = uvicorn.Server(self.config)
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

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
    """Launch headless Chromium using PERENNOTE_CHROMIUM_PATH, Playwright bundle, or system binary."""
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
# 1. Media Pipeline Unit Tests
# ---------------------------------------------------------------------------


class TestMediaPipeline(unittest.TestCase):
    def test_codecs_available_and_max_image_pixels_configured(self) -> None:
        codecs = mp_mod.verify_codecs_available()
        self.assertTrue(codecs["jpeg"])
        self.assertTrue(codecs["png"])
        self.assertTrue(codecs["webp"])
        self.assertEqual(Image.MAX_IMAGE_PIXELS, 25_000_000)

    def test_rejects_svg_html_corrupt_and_polyglot_payloads(self) -> None:
        svg_payload = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
        with self.assertRaises(mp_mod.UnsupportedMediaTypeError) as ctx:
            mp_mod.sanitize_media(svg_payload, asset_kind="photo")
        self.assertEqual(ctx.exception.status_code, 415)

        html_payload = b"<!DOCTYPE html><html><body><script>alert(1)</script></body></html>"
        with self.assertRaises(mp_mod.UnsupportedMediaTypeError) as ctx_html:
            mp_mod.sanitize_media(html_payload, asset_kind="photo")
        self.assertEqual(ctx_html.exception.status_code, 415)

        pdf_payload = b"%PDF-1.7\n1 0 obj\n<<>>\nendobj\n"
        with self.assertRaises(mp_mod.UnsupportedMediaTypeError) as ctx_pdf:
            mp_mod.sanitize_media(pdf_payload, asset_kind="photo")
        self.assertEqual(ctx_pdf.exception.status_code, 415)

        corrupt_jpg = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00not-a-valid-jpeg\xff\xd9"
        with self.assertRaises(mp_mod.InvalidMediaPayloadError) as ctx_corrupt:
            mp_mod.sanitize_media(corrupt_jpg, asset_kind="photo")
        self.assertEqual(ctx_corrupt.exception.status_code, 400)

        # Polyglot PNG: valid PNG followed by trailing HTML/script after IEND
        valid_png = _make_transparent_signature_png(120, 60)
        polyglot_png = valid_png + b"<script>alert(1)</script>"
        with self.assertRaises(mp_mod.InvalidMediaPayloadError) as ctx_poly_png:
            mp_mod.sanitize_media(polyglot_png, asset_kind="signature")
        self.assertEqual(ctx_poly_png.exception.status_code, 400)

        # Polyglot JPEG: valid JPEG with <script> injected into a COM segment
        base_jpg = _make_exif_gps_oriented_jpeg(100, 80, orientation=1, add_xmp_and_comment=False)
        evil_com = b"<script>alert(1)</script>"
        polyglot_jpg = base_jpg[:2] + b"\xff\xfe" + struct.pack(">H", len(evil_com) + 2) + evil_com + base_jpg[2:]
        with self.assertRaises(mp_mod.InvalidMediaPayloadError) as ctx_poly_jpg:
            mp_mod.sanitize_media(polyglot_jpg, asset_kind="photo")
        self.assertEqual(ctx_poly_jpg.exception.status_code, 400)

    def test_rejects_pixel_bomb_before_pixel_decode(self) -> None:
        bomb_png = _make_pixel_bomb_png_header(6000, 5000)  # 30,000,000 pixels > 25 MP
        load_called = False
        orig_load = Image.Image.load

        def _spy_load(self_img: Image.Image) -> Any:
            nonlocal load_called
            load_called = True
            return orig_load(self_img)

        with mock.patch.object(Image.Image, "load", _spy_load):
            with self.assertRaises(mp_mod.InvalidMediaPayloadError) as ctx:
                mp_mod.sanitize_media(bomb_png, asset_kind="photo")
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn("25000000", str(ctx.exception))
        self.assertFalse(load_called, "Pixel-bomb must be rejected before calling Image.load().")

    def test_rejects_oversized_upload_before_buffering_unbounded_bytes(self) -> None:
        class _BoundedCountingStream:
            def __init__(self, total_size: int) -> None:
                self.remaining = total_size
                self.bytes_read = 0

            def read(self, n: int = -1) -> bytes:
                if self.remaining <= 0:
                    return b""
                take = self.remaining if n < 0 else min(n, self.remaining)
                self.remaining -= take
                self.bytes_read += take
                return b"A" * take

        # Simulate a 30 MB stream against a 20 MB cap (and verify we stop shortly after 20 MB).
        limit = 20 * 1024 * 1024
        stream = _BoundedCountingStream(30 * 1024 * 1024)
        with self.assertRaises(mp_mod.MediaTooLargeError) as ctx:
            mp_mod.read_upload_bounded_sync(stream, max_bytes=limit)  # type: ignore[arg-type]
        self.assertEqual(ctx.exception.status_code, 413)
        self.assertLessEqual(stream.bytes_read, limit + 128 * 1024)

    def test_exif_orientation_transposition_metadata_strip_and_raw_discard(self) -> None:
        raw_jpg = _make_exif_gps_oriented_jpeg(400, 200, orientation=6, add_xmp_and_comment=True)
        self.assertIn(b"SYNTHETIC_XMP_TAG", raw_jpg)
        self.assertIn(b"SYNTHETIC_CAMERA_COMMENT_SECRET", raw_jpg)
        self.assertIn(b"SyntheticCam", raw_jpg)

        with tempfile.TemporaryDirectory() as td:
            store = ms_mod.LocalMediaStoreAdapter(Path(td) / "media")
            blob_key, res = mp_mod.ingest_media_blob(
                store,
                "ws-pipe",
                raw_jpg,
                asset_kind="photo",
            )
            self.assertEqual(res.content_type, "image/jpeg")
            # Orientation tag 6 rotates 400x200 landscape into 200x400 portrait.
            self.assertEqual((res.width, res.height), (200, 400))
            self.assertLessEqual(res.width, 1120)
            self.assertLessEqual(res.byte_size, 180 * 1024)

            # Verify zero remaining EXIF, GPS, XMP, ICC, or comment chunks.
            self.assertNotIn(b"Exif\x00\x00", res.data)
            self.assertNotIn(b"SYNTHETIC_XMP_TAG", res.data)
            self.assertNotIn(b"SYNTHETIC_CAMERA_COMMENT_SECRET", res.data)
            self.assertNotIn(b"SYNTHETIC-ICC-PROFILE", res.data)
            self.assertNotIn(b"SyntheticCam", res.data)

            with Image.open(io.BytesIO(res.data)) as clean_img:
                self.assertEqual(clean_img.format, "JPEG")
                self.assertEqual(clean_img.size, (200, 400))
                self.assertEqual(len(clean_img.getexif()), 0)
                self.assertNotIn("exif", clean_img.info)
                self.assertNotIn("icc_profile", clean_img.info)
                self.assertNotIn("comment", clean_img.info)
                self.assertNotIn("xmp", clean_img.info)
                # After 90 deg CW rotation of red top-left, red moves to top-right!
                top_right_px = clean_img.getpixel((175, 25))
                self.assertGreater(top_right_px[0], 170)
                self.assertLess(top_right_px[1], 80)

            # Verify only the sanitized derivative exists in media/ (raw original discarded).
            stored_files = [p for p in (Path(td) / "media").rglob("*") if p.is_file()]
            self.assertEqual(len(stored_files), 1)
            stored_bytes = store.get_blob("ws-pipe", blob_key)
            self.assertEqual(stored_bytes, res.data)
            self.assertNotEqual(stored_bytes, raw_jpg)

    def test_high_res_photo_resize_budget_crop_webp_and_uncompressible_422(self) -> None:
        noisy_raw = _make_high_entropy_jpeg(1800, 1200)
        self.assertGreater(len(noisy_raw), 180 * 1024)
        res = mp_mod.sanitize_media(noisy_raw, asset_kind="photo")
        self.assertEqual(res.content_type, "image/jpeg")
        self.assertLessEqual(res.width, 1120)
        self.assertLessEqual(res.byte_size, 180 * 1024)

        # Validated crop on a WebP upload
        webp_raw = _make_synthetic_webp(320, 200)
        cropped = mp_mod.sanitize_media(
            webp_raw,
            asset_kind="photo",
            crop_x=40,
            crop_y=20,
            crop_w=160,
            crop_h=100,
        )
        self.assertEqual((cropped.width, cropped.height), (160, 100))
        self.assertEqual(cropped.content_type, "image/jpeg")

        # Out-of-bounds crop fails with HTTP 400
        with self.assertRaises(mp_mod.InvalidMediaPayloadError) as ctx_crop:
            mp_mod.sanitize_media(
                webp_raw,
                asset_kind="photo",
                crop_x=200,
                crop_y=0,
                crop_w=200,
                crop_h=100,
            )
        self.assertEqual(ctx_crop.exception.status_code, 400)

        # Uncompressible tiny budget fails with HTTP 422
        with self.assertRaises(mp_mod.UncompressibleMediaError) as ctx_422:
            mp_mod.sanitize_media(noisy_raw, asset_kind="photo", photo_max_bytes=120)
        self.assertEqual(ctx_422.exception.status_code, 422)

    def test_signature_png_preserves_alpha_and_strips_metadata(self) -> None:
        raw_sig = _make_transparent_signature_png(360, 120)
        self.assertIn(b"SYNTHETIC_SIG_COMMENT_STRIP_ME", raw_sig)

        res = mp_mod.sanitize_media(raw_sig, asset_kind="signature")
        self.assertEqual(res.content_type, "image/png")
        self.assertNotIn(b"SYNTHETIC_SIG_COMMENT_STRIP_ME", res.data)
        self.assertNotIn(b"SyntheticPenApp", res.data)

        with Image.open(io.BytesIO(res.data)) as sig_img:
            self.assertEqual(sig_img.format, "PNG")
            self.assertEqual(sig_img.mode, "RGBA")
            self.assertEqual(len(sig_img.getexif()), 0)
            self.assertNotIn("Comment", sig_img.info)
            # Corner remains fully transparent (alpha == 0).
            self.assertEqual(sig_img.getpixel((0, 0))[3], 0)
            # Ink stroke pixel retains opaque alpha.
            alphas = [sig_img.getpixel((x, y))[3] for x in range(res.width) for y in range(res.height)]
            self.assertIn(255, alphas)


# ---------------------------------------------------------------------------
# 2. URL Scheme Validation & Card Renderer Unit Tests
# ---------------------------------------------------------------------------


class TestCardRenderer(unittest.TestCase):
    def test_url_scheme_allowlist_accepts_safe_and_rejects_unsafe(self) -> None:
        for safe in (
            "https://example.com/profile?ref=card#bio",
            "http://example.com",
            "mailto:sender@example.com",
            "tel:+1-555-0100",
        ):
            self.assertEqual(cr_mod.validate_safe_url(safe), safe)

        unsafe_samples = [
            "javascript:alert(1)",
            "JAVASCRIPT:alert(1)",
            "java\tscript:alert(1)",
            "java\nscript:alert(1)",
            "java\rscript:alert(1)",
            "java\x00script:alert(1)",
            "  javascript:alert(1)",
            "java script:alert(1)",
            "data:text/html,<script>alert(1)</script>",
            "vbscript:msgbox(1)",
            "file:///etc/passwd",
            "//evil.example/payload",
            "https://",
            "http:///no-host",
            "https:example.com/no-slashes",
            "mailto:",
            "mailto:not-an-email",
            "tel:no-digits",
            "",
        ]
        for bad in unsafe_samples:
            with self.subTest(bad=bad):
                with self.assertRaises(cr_mod.UnsafeUrlError):
                    cr_mod.validate_safe_url(bad)

    def test_multi_signer_layouts_escaping_omit_private_footer_and_eml(self) -> None:
        template = mailer_mod.get_template("holiday-classic", location="Boston, MA")
        profile = {
            "from_name": "Studio Sender",
            "from_email": "sender@example.com",
            "signature_name": "Studio Sender",
            "default_footer": "personal",
            "footers": {
                "personal": {
                    "name": "Studio Sender",
                    "lines": ["Boston, MA", "555-0199"],
                    "links": [
                        {"label": "sender@example.com", "href": "mailto:sender@example.com"},
                        {"label": "Portfolio", "href": "https://example.com/studio"},
                    ],
                }
            },
        }
        sig1_bytes = mp_mod.sanitize_media(_make_transparent_signature_png(), asset_kind="signature").data
        sig2_bytes = mp_mod.sanitize_media(_make_transparent_signature_png(), asset_kind="signature").data
        photo_res = mp_mod.sanitize_media(_make_exif_gps_oriented_jpeg(), asset_kind="photo")
        photo_data = cr_mod.PhotoRenderData(
            id="photo-1",
            data=photo_res.data,
            content_type="image/jpeg",
            width=photo_res.width,
            height=photo_res.height,
            alt_text='Autumn "ridge" <script>alert(1)</script>',
            caption='View from <script>alert("cap")</script> ridge',
            filename="ridge.jpg",
        )
        note = {
            "subject": "Warm wishes",
            "title": "Season's Greetings",
            "subtitle": "Boston, MA · December 2026",
            "salutation": "Dear Friends,",
            "paragraphs": ["Wishing you a warm and restful season."],
            "closing": "Warmly,",
            "include_signature_image": True,
            "footer_style": "personal",
        }

        # 0 signers (text only)
        zero_group = cr_mod.SignerGroupRenderData(id="g0", name="The Mercer Family", members=())
        prev0 = cr_mod.render_card_preview(note, template, profile, signer_group=zero_group)
        self.assertIn("The Mercer Family", prev0["html"])
        self.assertIn("The Mercer Family", prev0["text"])

        # 1 signer
        s1 = cr_mod.SignerRenderData(
            id="s1",
            display_name="Alex Mercer",
            signature_name='Alex <script>x=1</script>',
            title="Engineer",
            signature_bytes=sig1_bytes,
        )
        s2 = cr_mod.SignerRenderData(
            id="s2",
            display_name="Jordan Mercer",
            signature_name="Jordan",
            title="Designer",
            signature_bytes=sig2_bytes,
        )
        s3 = cr_mod.SignerRenderData(
            id="s3",
            display_name="Taylor Mercer",
            signature_name="Taylor",
            signature_bytes=None,
        )

        one_group = cr_mod.SignerGroupRenderData(id="g1", name="Alex", members=(s1,))
        prev1 = cr_mod.render_card_preview(note, template, profile, signer_group=one_group)
        self.assertIn("data:image/png;base64,", prev1["html"])
        self.assertNotIn("<script>x=1</script>", prev1["html"])
        self.assertIn("&lt;script&gt;x=1&lt;/script&gt;", prev1["html"])

        # 2 signers + non-signing names + 3 photo layouts + omit_private_footer
        two_group = cr_mod.SignerGroupRenderData(
            id="g2",
            name="Alex & Jordan",
            members=(s1, s2),
            non_signing_names=("Sam", "Riley"),
            footer_style="personal",
            footer_name="Alex & Jordan Mercer",
            footer_lines=("Boston, MA", "Direct phone: +1-555-0199", "Reach us at family@example.com"),
            footer_links=(
                {"label": "family@example.com", "href": "mailto:family@example.com"},
                {"label": "Call", "href": "tel:+1-555-0199"},
                {"label": "Family Blog", "href": "https://example.com/family"},
            ),
        )
        for layout in ("top_banner", "framed_inset", "bottom_keepsake"):
            prev = cr_mod.render_card_preview(
                note,
                template,
                profile,
                signer_group=two_group,
                photo=photo_data,
                photo_layout=layout,
                photo_caption=photo_data.caption,
            )
            self.assertIn(f'data-photo-layout="{layout}"', prev["html"])
            self.assertIn("data:image/jpeg;base64,", prev["html"])
            self.assertIn("@media only screen and (max-width: 480px)", prev["html"])
            self.assertIn("Sam, Riley", prev["html"])
            self.assertIn("Sam, Riley", prev["text"])
            self.assertNotIn('<script>alert("cap")</script>', prev["html"])
            self.assertIn("&lt;script&gt;alert(&quot;cap&quot;)&lt;/script&gt;", prev["html"])
            self.assertIn("mailto:family@example.com", prev["html"])

        # omit_private_footer=True strips mailto:/tel: links and email/phone lines, keeping https:
        prev_pub = cr_mod.render_card_preview(
            note,
            template,
            profile,
            signer_group=two_group,
            omit_private_footer=True,
        )
        self.assertNotIn("mailto:family@example.com", prev_pub["html"])
        self.assertNotIn("tel:+1-555-0199", prev_pub["html"])
        self.assertNotIn("555-0199", prev_pub["html"])
        self.assertNotIn("family@example.com", prev_pub["html"])
        self.assertIn("https://example.com/family", prev_pub["html"])
        self.assertNotIn("555-0199", prev_pub["text"])

        # >2 signers wraps into 2-column rows
        three_group = cr_mod.SignerGroupRenderData(id="g3", name="Three", members=(s1, s2, s3))
        prev3 = cr_mod.render_card_preview(note, template, profile, signer_group=three_group)
        self.assertEqual(prev3["html"].count('class="sig-cell"'), 3)
        self.assertIn('class="sig-cell-spacer"', prev3["html"])

        # Fail-closed on unsafe URL passed into renderer
        bad_group = cr_mod.SignerGroupRenderData(
            id="gbad",
            name="Bad",
            members=(s1,),
            footer_name="Bad",
            footer_links=({"label": "Click", "href": "javascript:alert(1)"},),
        )
        with self.assertRaises(cr_mod.UnsafeUrlError):
            cr_mod.render_card_preview(note, template, profile, signer_group=bad_group)

        # RFC 5322 MIME .eml assembly
        msg = cr_mod.build_card_message(
            note,
            template,
            profile,
            to_addrs=["friend1@example.com", "friend2@example.com"],
            signer_group=two_group,
            photo=photo_data,
            photo_layout="bottom_keepsake",
            photo_caption="Autumn ridge",
        )
        parsed = BytesParser(policy=policy.default).parsebytes(msg.as_bytes())
        self.assertEqual(parsed.get_content_type(), "multipart/alternative")
        subtypes = [p.get_content_type() for p in parsed.walk()]
        self.assertIn("text/plain", subtypes)
        self.assertIn("multipart/related", subtypes)
        self.assertIn("text/html", subtypes)
        image_parts = [p for p in parsed.walk() if p.get_content_type().startswith("image/")]
        # 2 signature PNGs + 1 photo JPEG + 1 linen PNG
        self.assertGreaterEqual(len(image_parts), 4)
        for img_part in image_parts:
            self.assertTrue(img_part.get("Content-ID"))
            self.assertEqual(img_part.get_content_disposition(), "inline")


# ---------------------------------------------------------------------------
# 3. ASGI API Tests (Isolation, Conflict Safety, End-to-End .eml + History)
# ---------------------------------------------------------------------------


class TestSignersAndMediaAPI(unittest.TestCase):
    def _build_api_env(
        self,
        base_dir: Path,
        *,
        max_media_upload_bytes: int = mp_mod.DEFAULT_MAX_RAW_UPLOAD_BYTES,
    ) -> tuple[FastAPI, Engine, ms_mod.LocalMediaStoreAdapter, list[dict[str, Any]]]:
        engine = _upgrade_sqlite_db(base_dir / "api.db")
        _seed_workspace(engine, workspace_id="ws-alpha", name="Alpha Studio", slug="alpha")
        _seed_workspace(engine, workspace_id="ws-beta", name="Beta Studio", slug="beta")
        key_ring = crypto_mod.KeyRing(
            active_version="v1",
            keys={"v1": b"0123456789abcdef0123456789abcdef"},
        )
        _seed_smtp_credential(engine, "ws-alpha", key_ring, cred_id="cred-alpha")
        _seed_smtp_credential(engine, "ws-beta", key_ring, cred_id="cred-beta")
        media_store = ms_mod.LocalMediaStoreAdapter(base_dir / "media")
        sent_log: list[dict[str, Any]] = []
        mail_transport = mt_mod.SMTPMailTransportAdapter(
            media_store=media_store,
            key_ring=key_ring,
            connection_factory=lambda _t, _tls, _ssl, _to: _FakeSMTPServer(sent_log),
        )
        app = api_mod.create_app(
            engine=engine,
            data_dir=base_dir,
            media_store=media_store,
            mail_transport=mail_transport,
            auth_adapter=_MultiWorkspaceTestAuthAdapter("ws-alpha"),
            start_embedded_worker=False,
            max_media_upload_bytes=max_media_upload_bytes,
        )
        return app, engine, media_store, sent_log

    def test_signers_groups_media_crud_isolation_conflicts_and_e2e_eml(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                base_dir = Path(td)
                app, engine, media_store, sent_log = self._build_api_env(
                    base_dir,
                    max_media_upload_bytes=2 * 1024 * 1024,  # 2 MB cap for fast HTTP 413 test
                )
                try:
                    async with app.router.lifespan_context(app):
                        transport = httpx.ASGITransport(app=app)
                        async with httpx.AsyncClient(
                            transport=transport,
                            base_url="http://testserver",
                        ) as client:
                            alpha_hdrs = {**CSRF_HEADERS, "X-Test-Workspace": "ws-alpha"}
                            beta_hdrs = {**CSRF_HEADERS, "X-Test-Workspace": "ws-beta"}

                            # 1. Media upload validation failures (SVG, HTML, >25 MP, >limit 413)
                            r_svg = await client.post(
                                "/api/media",
                                headers=alpha_hdrs,
                                files={"file": ("fake.jpg", b"<svg></svg>", "image/jpeg")},
                                data={"asset_kind": "photo"},
                            )
                            self.assertEqual(r_svg.status_code, 415)

                            r_html = await client.post(
                                "/api/media",
                                headers=alpha_hdrs,
                                files={"file": ("page.png", b"<html><script>1</script></html>", "image/png")},
                                data={"asset_kind": "photo"},
                            )
                            self.assertEqual(r_html.status_code, 415)

                            r_bomb = await client.post(
                                "/api/media",
                                headers=alpha_hdrs,
                                files={"file": ("bomb.png", _make_pixel_bomb_png_header(), "image/png")},
                                data={"asset_kind": "photo"},
                            )
                            self.assertEqual(r_bomb.status_code, 400)

                            r_big = await client.post(
                                "/api/media",
                                headers=alpha_hdrs,
                                files={"file": ("huge.jpg", b"\xff\xd8\xff" + b"0" * (2 * 1024 * 1024 + 100), "image/jpeg")},
                                data={"asset_kind": "photo"},
                            )
                            self.assertEqual(r_big.status_code, 413)

                            # 2. Upload two transparent signature PNGs and one EXIF+GPS oriented photo JPEG
                            sig1_raw = _make_transparent_signature_png(320, 100)
                            sig2_raw = _make_transparent_signature_png(300, 110)
                            photo_raw = _make_exif_gps_oriented_jpeg(400, 200, orientation=6)

                            r_sig1 = await client.post(
                                "/api/media",
                                headers=alpha_hdrs,
                                files={"file": ("sig1.png", sig1_raw, "image/png")},
                                data={"asset_kind": "signature", "alt_text": "Alex signature"},
                            )
                            self.assertEqual(r_sig1.status_code, 201, r_sig1.text)
                            sig1_asset = r_sig1.json()["media_asset"]
                            self.assertEqual(sig1_asset["content_type"], "image/png")

                            r_sig2 = await client.post(
                                "/api/media",
                                headers=alpha_hdrs,
                                files={"file": ("sig2.png", sig2_raw, "image/png")},
                                data={"asset_kind": "signature", "alt_text": "Jordan signature"},
                            )
                            self.assertEqual(r_sig2.status_code, 201, r_sig2.text)
                            sig2_asset = r_sig2.json()["media_asset"]

                            r_photo = await client.post(
                                "/api/media",
                                headers=alpha_hdrs,
                                files={"file": ("camera-original.jpg", photo_raw, "image/jpeg")},
                                data={
                                    "asset_kind": "photo",
                                    "alt_text": "Autumn ridge",
                                    "caption": "October walk",
                                },
                            )
                            self.assertEqual(r_photo.status_code, 201, r_photo.text)
                            photo_asset = r_photo.json()["media_asset"]
                            self.assertEqual(photo_asset["content_type"], "image/jpeg")
                            self.assertEqual((photo_asset["width"], photo_asset["height"]), (200, 400))
                            self.assertLessEqual(photo_asset["byte_size"], 180 * 1024)

                            # 3. GET /api/media/{id}: exact raster headers + cross-workspace 404
                            r_get_alpha = await client.get(
                                f"/api/media/{photo_asset['id']}",
                                headers={"X-Test-Workspace": "ws-alpha"},
                            )
                            self.assertEqual(r_get_alpha.status_code, 200)
                            self.assertEqual(r_get_alpha.headers["content-type"], "image/jpeg")
                            self.assertEqual(r_get_alpha.headers["x-content-type-options"], "nosniff")
                            self.assertEqual(
                                r_get_alpha.headers["content-security-policy"],
                                "default-src 'none'",
                            )
                            self.assertEqual(r_get_alpha.headers["cache-control"], "no-store")
                            self.assertNotIn(b"SYNTHETIC_XMP_TAG", r_get_alpha.content)

                            r_get_beta = await client.get(
                                f"/api/media/{photo_asset['id']}",
                                headers={"X-Test-Workspace": "ws-beta"},
                            )
                            self.assertEqual(r_get_beta.status_code, 404)

                            # 4. Signer URL validation refusal on save (HTTP 422)
                            for bad_url in (
                                "javascript:alert(1)",
                                "JAVASCRIPT:alert(1)",
                                "java\tscript:alert(1)",
                                "data:text/html,hi",
                                "vbscript:msgbox(1)",
                                "file:///etc/passwd",
                                "//evil.example/x",
                            ):
                                r_bad = await client.post(
                                    "/api/signers",
                                    headers=alpha_hdrs,
                                    json={
                                        "display_name": "Bad Link Signer",
                                        "footer_links": [{"label": "Bad", "href": bad_url}],
                                    },
                                )
                                self.assertEqual(r_bad.status_code, 422, f"Expected 422 for {bad_url!r}")

                            # Cross-workspace media asset reference on signer refused (404)
                            r_xws_sig = await client.post(
                                "/api/signers",
                                headers=beta_hdrs,
                                json={
                                    "display_name": "Beta Signer",
                                    "signature_media_asset_id": sig1_asset["id"],
                                },
                            )
                            self.assertEqual(r_xws_sig.status_code, 404)

                            # Create two valid signers in ws-alpha
                            r_s1 = await client.post(
                                "/api/signers",
                                headers=alpha_hdrs,
                                json={
                                    "display_name": "Alex Mercer",
                                    "signature_name": "Alex",
                                    "title": "Engineer",
                                    "email": "alex@example.com",
                                    "signature_media_asset_id": sig1_asset["id"],
                                    "footer_links": [
                                        {"label": "Website", "href": "https://example.com/alex"},
                                        {"label": "Email", "href": "mailto:alex@example.com"},
                                    ],
                                },
                            )
                            self.assertEqual(r_s1.status_code, 201, r_s1.text)
                            signer1 = r_s1.json()["signer"]

                            r_s2 = await client.post(
                                "/api/signers",
                                headers=alpha_hdrs,
                                json={
                                    "display_name": "Jordan Mercer",
                                    "signature_name": "Jordan",
                                    "title": "Architect",
                                    "email": "jordan@example.com",
                                    "signature_media_asset_id": sig2_asset["id"],
                                    "footer_links": [
                                        {"label": "Phone", "href": "tel:+1-555-0100"},
                                    ],
                                },
                            )
                            self.assertEqual(r_s2.status_code, 201, r_s2.text)
                            signer2 = r_s2.json()["signer"]

                            # 5. Signer group CRUD, duplicate refusal (409), atomic reorder, style_notes_md
                            r_dup = await client.post(
                                "/api/signer-groups",
                                headers=alpha_hdrs,
                                json={
                                    "name": "Dup Group",
                                    "member_signer_ids": [signer1["id"], signer1["id"]],
                                },
                            )
                            self.assertEqual(r_dup.status_code, 409)

                            r_grp = await client.post(
                                "/api/signer-groups",
                                headers=alpha_hdrs,
                                json={
                                    "name": "Alex & Jordan",
                                    "closing_default": "With love,",
                                    "non_signing_names": ["Sam", "Riley"],
                                    "footer_style": "personal",
                                    "footer_name": "The Mercer Family",
                                    "footer_lines": ["Boston, MA"],
                                    "footer_links": [
                                        {"label": "Email", "href": "mailto:family@example.com"},
                                        {"label": "Site", "href": "https://example.com/mercer"},
                                    ],
                                    "style_notes_md": "Write warmly in plural first-person ('we/our').",
                                    "is_default": True,
                                    "member_signer_ids": [signer1["id"], signer2["id"]],
                                },
                            )
                            self.assertEqual(r_grp.status_code, 201, r_grp.text)
                            grp = r_grp.json()["signer_group"]
                            self.assertEqual(grp["member_signer_ids"], [signer1["id"], signer2["id"]])
                            self.assertEqual(
                                grp["style_notes_md"],
                                "Write warmly in plural first-person ('we/our').",
                            )

                            # Atomic reorder: swap order [signer2, signer1], then back to [signer1, signer2]
                            r_reord = await client.put(
                                f"/api/signer-groups/{grp['id']}/members",
                                headers=alpha_hdrs,
                                json={"member_signer_ids": [signer2["id"], signer1["id"]]},
                            )
                            self.assertEqual(r_reord.status_code, 200, r_reord.text)
                            self.assertEqual(
                                r_reord.json()["signer_group"]["member_signer_ids"],
                                [signer2["id"], signer1["id"]],
                            )
                            r_reord2 = await client.patch(
                                f"/api/signer-groups/{grp['id']}",
                                headers=alpha_hdrs,
                                json={"member_signer_ids": [signer1["id"], signer2["id"]]},
                            )
                            self.assertEqual(r_reord2.status_code, 200)
                            self.assertEqual(
                                r_reord2.json()["signer_group"]["member_signer_ids"],
                                [signer1["id"], signer2["id"]],
                            )

                            # 6. Rollback-safe deletion: HTTP 409 on in-use media_asset & signer leaves blob intact!
                            r_del_in_use_sig = await client.delete(
                                f"/api/media/{sig1_asset['id']}",
                                headers=alpha_hdrs,
                            )
                            self.assertEqual(r_del_in_use_sig.status_code, 409)
                            self.assertTrue(
                                media_store.exists("ws-alpha", sig1_asset["blob_key"]),
                                "Rollback on HTTP 409 must leave backing blob intact.",
                            )

                            r_del_in_use_signer = await client.delete(
                                f"/api/signers/{signer1['id']}",
                                headers=alpha_hdrs,
                            )
                            self.assertEqual(r_del_in_use_signer.status_code, 409)

                            # Unreferenced media asset delete removes backing blob after commit
                            r_temp_media = await client.post(
                                "/api/media",
                                headers=alpha_hdrs,
                                files={"file": ("temp.webp", _make_synthetic_webp(), "image/webp")},
                                data={"asset_kind": "photo"},
                            )
                            self.assertEqual(r_temp_media.status_code, 201)
                            temp_asset = r_temp_media.json()["media_asset"]
                            self.assertTrue(media_store.exists("ws-alpha", temp_asset["blob_key"]))

                            r_del_temp = await client.delete(
                                f"/api/media/{temp_asset['id']}",
                                headers=alpha_hdrs,
                            )
                            self.assertEqual(r_del_temp.status_code, 200)
                            self.assertFalse(
                                media_store.exists("ws-alpha", temp_asset["blob_key"]),
                                "Committed unreferenced delete must remove backing blob via hook.",
                            )

                            # 7. Household-targeted card + standalone ad-hoc card end-to-end .eml & history
                            r_p1 = await client.post(
                                "/api/people",
                                headers=alpha_hdrs,
                                json={
                                    "name": "Elena Vance",
                                    "salutation_name": "Elena",
                                    "channels": [
                                        {"channel_type": "email", "value": "elena@example.com", "is_primary": True}
                                    ],
                                },
                            )
                            r_p2 = await client.post(
                                "/api/people",
                                headers=alpha_hdrs,
                                json={
                                    "name": "Marcus Vance",
                                    "salutation_name": "Marcus",
                                    "channels": [
                                        {"channel_type": "email", "value": "marcus@example.com", "is_primary": True}
                                    ],
                                },
                            )
                            p1_id = r_p1.json()["person"]["id"]
                            p2_id = r_p2.json()["person"]["id"]

                            r_hh = await client.post(
                                "/api/households",
                                headers=alpha_hdrs,
                                json={
                                    "name": "Vance Household",
                                    "salutation_name": "Elena & Marcus",
                                    "member_ids": [p1_id, p2_id],
                                },
                            )
                            hh_id = r_hh.json()["household"]["id"]

                            # Cross-workspace signer_group_id / media_asset_id refused on beta draft (404)
                            r_beta_person = await client.post(
                                "/api/people",
                                headers=beta_hdrs,
                                json={"name": "Beta Contact"},
                            )
                            beta_pid = r_beta_person.json()["person"]["id"]
                            r_xws_draft = await client.post(
                                "/api/drafts",
                                headers=beta_hdrs,
                                json={
                                    "person_id": beta_pid,
                                    "signer_group_id": grp["id"],
                                },
                            )
                            self.assertEqual(r_xws_draft.status_code, 404)
                            r_xws_draft_photo = await client.post(
                                "/api/drafts",
                                headers=beta_hdrs,
                                json={
                                    "person_id": beta_pid,
                                    "photo_media_asset_id": photo_asset["id"],
                                    "photo_layout": "top_banner",
                                },
                            )
                            self.assertEqual(r_xws_draft_photo.status_code, 404)

                            # Household card sent across all 3 photo layouts
                            for layout in ("top_banner", "framed_inset", "bottom_keepsake"):
                                r_draft = await client.post(
                                    "/api/drafts",
                                    headers=alpha_hdrs,
                                    json={
                                        "household_id": hh_id,
                                        "campaign_item_id": None,
                                        "signer_group_id": grp["id"],
                                        "media_asset_id": photo_asset["id"],
                                        "photo_layout": layout,
                                        "photo_caption": f"Ridge view ({layout})",
                                        "subject": f"Holiday card ({layout})",
                                        "title": "Season's Greetings",
                                        "salutation": "Dear Elena & Marcus,",
                                        "paragraphs": ["Warmest wishes for the season!"],
                                        "closing": "With love,",
                                    },
                                )
                                self.assertEqual(r_draft.status_code, 201, r_draft.text)
                                draft = r_draft.json()["draft"]
                                self.assertEqual(draft["signer_group_id"], grp["id"])
                                self.assertEqual(draft["photo_media_asset_id"], photo_asset["id"])
                                self.assertEqual(draft["photo_layout"], layout)

                                r_send = await client.post(
                                    "/api/send",
                                    headers=alpha_hdrs,
                                    json={"draft_id": draft["id"], "mode": "live"},
                                )
                                self.assertEqual(r_send.status_code, 200, r_send.text)
                                send_body = r_send.json()
                                sent_msg = send_body["sent_message"]
                                self.assertTrue(sent_msg["eml_blob_key"])
                                self.assertTrue(media_store.exists("ws-alpha", sent_msg["eml_blob_key"]))

                                # Verify 0600 permissions on archived .eml and inspect MIME parts
                                eml_path = media_store.resolve_path("ws-alpha", sent_msg["eml_blob_key"])
                                self.assertEqual(stat.S_IMODE(eml_path.stat().st_mode), 0o600)
                                raw_eml = media_store.get_blob("ws-alpha", sent_msg["eml_blob_key"])
                                parsed_eml = BytesParser(policy=policy.default).parsebytes(raw_eml)
                                html_part = next(
                                    p.get_content()
                                    for p in parsed_eml.walk()
                                    if p.get_content_type() == "text/html"
                                )
                                self.assertIn(f'data-photo-layout="{layout}"', html_part)
                                self.assertIn("cid:", html_part)

                                jpeg_parts = [
                                    p for p in parsed_eml.walk() if p.get_content_type() == "image/jpeg"
                                ]
                                self.assertEqual(len(jpeg_parts), 1)
                                embedded_jpg = jpeg_parts[0].get_payload(decode=True) or b""
                                self.assertLessEqual(len(embedded_jpg), 180 * 1024)
                                self.assertNotIn(b"SYNTHETIC_XMP_TAG", embedded_jpg)
                                with Image.open(io.BytesIO(embedded_jpg)) as jimg:
                                    self.assertEqual(len(jimg.getexif()), 0)

                                png_parts = [
                                    p for p in parsed_eml.walk() if p.get_content_type() == "image/png"
                                ]
                                # 2 signature PNGs + linen PNG
                                self.assertGreaterEqual(len(png_parts), 3)

                                # Household interaction linked to BOTH members
                                interaction = send_body["interaction"]
                                self.assertIsNotNone(interaction)
                                part_pids = {p["person_id"] for p in interaction["participants"]}
                                self.assertEqual(part_pids, {p1_id, p2_id})

                            # Deleting in-use photo_asset or signer_group referenced by draft returns 409!
                            r_del_photo_409 = await client.delete(
                                f"/api/media/{photo_asset['id']}",
                                headers=alpha_hdrs,
                            )
                            self.assertEqual(r_del_photo_409.status_code, 409)
                            self.assertTrue(media_store.exists("ws-alpha", photo_asset["blob_key"]))

                            r_del_grp_409 = await client.delete(
                                f"/api/signer-groups/{grp['id']}",
                                headers=alpha_hdrs,
                            )
                            self.assertEqual(r_del_grp_409.status_code, 409)
                            # Verify rollback preserved ordered signer_group_members
                            r_grp_after_409 = await client.get(
                                f"/api/signer-groups/{grp['id']}",
                                headers={"X-Test-Workspace": "ws-alpha"},
                            )
                            self.assertEqual(r_grp_after_409.status_code, 200)
                            self.assertEqual(
                                r_grp_after_409.json()["signer_group"]["member_signer_ids"],
                                [signer1["id"], signer2["id"]],
                            )

                            # Signer group save also refuses unsafe URLs (HTTP 422)
                            r_bad_grp_url = await client.post(
                                "/api/signer-groups",
                                headers=alpha_hdrs,
                                json={
                                    "name": "Unsafe Group",
                                    "footer_links": [
                                        {"label": "Bad", "href": "javascript:alert(1)"}
                                    ],
                                },
                            )
                            self.assertEqual(r_bad_grp_url.status_code, 422)

                            # Remove Marcus from Vance Household; verify historical interaction remains accurate for both!
                            r_leave = await client.patch(
                                f"/api/people/{p2_id}",
                                headers=alpha_hdrs,
                                json={"household_id": None},
                            )
                            self.assertEqual(r_leave.status_code, 200)

                            r_inter_p1 = await client.get(
                                "/api/interactions",
                                headers={"X-Test-Workspace": "ws-alpha"},
                                params={"person_id": p1_id},
                            )
                            r_inter_p2 = await client.get(
                                "/api/interactions",
                                headers={"X-Test-Workspace": "ws-alpha"},
                                params={"person_id": p2_id},
                            )
                            self.assertEqual(len(r_inter_p1.json()["interactions"]), 3)
                            self.assertEqual(len(r_inter_p2.json()["interactions"]), 3)

                            # 8. Standalone ad-hoc card (campaign_item_id = NULL) targeting a single person
                            r_adhoc = await client.post(
                                "/api/drafts",
                                headers=alpha_hdrs,
                                json={
                                    "person_id": p1_id,
                                    "campaign_item_id": None,
                                    "signer_group_id": grp["id"],
                                    "photo_media_asset_id": photo_asset["id"],
                                    "photo_layout": "framed_inset",
                                    "photo_caption": "Standalone note photo",
                                    "occasion_type": "thanks",
                                    "subject": "Thank you Elena",
                                    "salutation": "Dear Elena,",
                                    "paragraphs": ["Thank you for hosting us!"],
                                },
                            )
                            self.assertEqual(r_adhoc.status_code, 201, r_adhoc.text)
                            adhoc_draft = r_adhoc.json()["draft"]
                            self.assertIsNone(adhoc_draft["campaign_item_id"])

                            # Preview by draft_id alone loads draft text, signer group, photo, and omit_private_footer
                            r_prev_draft = await client.post(
                                "/api/preview",
                                headers=alpha_hdrs,
                                json={"draft_id": adhoc_draft["id"]},
                            )
                            self.assertEqual(r_prev_draft.status_code, 200, r_prev_draft.text)
                            prev_draft_body = r_prev_draft.json()
                            self.assertIn("Dear Elena,", prev_draft_body["html"])
                            self.assertIn("Thank you for hosting us!", prev_draft_body["html"])
                            self.assertIn('data-photo-layout="framed_inset"', prev_draft_body["html"])
                            self.assertIn("mailto:family@example.com", prev_draft_body["html"])

                            r_prev_pub = await client.post(
                                "/api/preview",
                                headers=alpha_hdrs,
                                json={"draft_id": adhoc_draft["id"], "omit_private_footer": True},
                            )
                            self.assertEqual(r_prev_pub.status_code, 200, r_prev_pub.text)
                            self.assertIn("Thank you for hosting us!", r_prev_pub.json()["html"])
                            self.assertNotIn("mailto:family@example.com", r_prev_pub.json()["html"])
                            self.assertIn("https://example.com/mercer", r_prev_pub.json()["html"])

                            r_send_adhoc = await client.post(
                                "/api/send",
                                headers=alpha_hdrs,
                                json={"draft_id": adhoc_draft["id"], "mode": "live"},
                            )
                            self.assertEqual(r_send_adhoc.status_code, 200, r_send_adhoc.text)
                            adhoc_inter = r_send_adhoc.json()["interaction"]
                            self.assertEqual(
                                [p["person_id"] for p in adhoc_inter["participants"]],
                                [p1_id],
                            )
                            self.assertEqual(len(sent_log), 4)

                            # 9. Scheduled job with signer group + photo stores .eml via MediaStoreAdapter
                            r_sched = await client.post(
                                "/api/scheduled-jobs",
                                headers=alpha_hdrs,
                                json={
                                    "draft_id": adhoc_draft["id"],
                                    "mode": "live",
                                    "send_at": "2027-01-15T15:00:00Z",
                                },
                            )
                            self.assertEqual(r_sched.status_code, 201, r_sched.text)
                            sched_job = r_sched.json()["job"]
                            sched_eml = media_store.get_blob("ws-alpha", sched_job["eml_blob_key"])
                            parsed_sched = BytesParser(policy=policy.default).parsebytes(sched_eml)
                            sched_html = next(
                                p.get_content()
                                for p in parsed_sched.walk()
                                if p.get_content_type() == "text/html"
                            )
                            self.assertIn('data-photo-layout="framed_inset"', sched_html)
                            sched_imgs = [
                                p for p in parsed_sched.walk() if p.get_content_type().startswith("image/")
                            ]
                            self.assertGreaterEqual(len(sched_imgs), 4)
                            for part in sched_imgs:
                                self.assertEqual(part.get_content_disposition(), "inline")
                            # 10. DB insert failure after put_blob rolls back and cleans up orphan blob
                            ws_media_dir = base_dir / "media" / "ws-alpha" / "media" / "photos"
                            before_files = set(ws_media_dir.glob("*")) if ws_media_dir.is_dir() else set()
                            with mock.patch.object(
                                api_mod,
                                "_handle_db_commit",
                                side_effect=RuntimeError("simulated db commit failure"),
                            ):
                                with self.assertRaises(RuntimeError):
                                    await client.post(
                                        "/api/media",
                                        headers=alpha_hdrs,
                                        files={"file": ("orphan-check.webp", _make_synthetic_webp(), "image/webp")},
                                        data={"asset_kind": "photo"},
                                    )
                            after_files = set(ws_media_dir.glob("*")) if ws_media_dir.is_dir() else set()
                            self.assertEqual(
                                after_files,
                                before_files,
                                "Rollback after DB insert failure must remove newly stored blob.",
                            )
                finally:
                    engine.dispose()

        asyncio.run(_run())


# ---------------------------------------------------------------------------
# 4. Playwright End-to-End & Responsive Viewport Tests
# ---------------------------------------------------------------------------


class TestSignersAndMediaPlaywright(unittest.TestCase):
    def _build_studio_app(self, base_dir: Path) -> tuple[FastAPI, Engine, str]:
        if not (DIST_DIR / "index.html").is_file():
            self.fail(
                f"Built frontend bundle missing at {DIST_DIR / 'index.html'}; "
                "run `npm --prefix frontend ci && npm --prefix frontend run build` first."
            )
        engine = _upgrade_sqlite_db(base_dir / "pw.db")
        ws_id = _seed_workspace(engine, workspace_id="ws-pw", name="Playwright Studio", slug="pw")
        key_ring = crypto_mod.KeyRing(
            active_version="v1",
            keys={"v1": b"0123456789abcdef0123456789abcdef"},
        )
        _seed_smtp_credential(engine, ws_id, key_ring, cred_id="cred-pw")
        media_store = ms_mod.LocalMediaStoreAdapter(base_dir / "media")
        mail_transport = mt_mod.SMTPMailTransportAdapter(
            media_store=media_store,
            key_ring=key_ring,
            connection_factory=lambda _t, _tls, _ssl, _to: _FakeSMTPServer([]),
        )
        auth_adapter = auth_mod.LocalDevAuthAdapter(
            engine,
            mode="solo",
            default_workspace_id=ws_id,
        )
        # Seed one contact so Composer has a default recipient
        now = utc_now()
        with open_workspace_session(engine, ws_id) as session:
            p = Person(
                id="person-pw-1",
                workspace_id=ws_id,
                name="Claire Bennett",
                salutation_name="Claire",
                created_at=now,
                updated_at=now,
            )
            session.add(p)
            session.flush()
            session.add(
                PersonChannel(
                    workspace_id=ws_id,
                    person_id=p.id,
                    channel_type="email",
                    label="primary",
                    value="claire@example.com",
                    is_primary=True,
                    created_at=now,
                    updated_at=now,
                )
            )
            session.commit()

        app = api_mod.create_app(
            engine=engine,
            data_dir=base_dir,
            media_store=media_store,
            mail_transport=mail_transport,
            auth_adapter=auth_adapter,
            start_embedded_worker=False,
            static_dist_dir=DIST_DIR,
        )
        return app, engine, ws_id

    def test_studio_signers_media_layouts_csp_and_mobile_stacking(self) -> None:
        from playwright.sync_api import sync_playwright

        with tempfile.TemporaryDirectory() as td:
            base_dir = Path(td)
            svg_bytes = b'<svg xmlns="http://www.w3.org/2000/svg"><script>1</script></svg>'
            sig1_bytes = _make_transparent_signature_png(300, 100)
            sig2_bytes = _make_transparent_signature_png(300, 100)
            photo_bytes = _make_exif_gps_oriented_jpeg(400, 200, orientation=6)

            app, engine, _ws_id = self._build_studio_app(base_dir)
            try:
                with _LiveUvicornServer(app) as srv:
                    with sync_playwright() as pw:
                        browser = _launch_chromium(pw)
                        try:
                            context = browser.new_context(viewport={"width": 1280, "height": 900})
                            page = context.new_page()
                            console_errors: list[str] = []
                            page_errors: list[str] = []
                            page.on(
                                "console",
                                lambda msg: console_errors.append(msg.text)
                                if msg.type == "error"
                                and "status of 415" not in msg.text
                                and "status of 409" not in msg.text
                                and "status of 422" not in msg.text
                                else None,
                            )
                            page.on("pageerror", lambda err: page_errors.append(str(err)))

                            page.goto(f"{srv.base_url}/", wait_until="networkidle")
                            page.click("#nav-signers")
                            page.wait_for_selector("#signersMediaView")

                            # 1. Raw discard notice is visible
                            notice_text = page.locator("#rawDiscardNotice").inner_text()
                            self.assertIn("discarded", notice_text.lower())

                            # 2. Rejected SVG upload displays inline error
                            page.set_input_files(
                                "#mediaFileInput",
                                {
                                    "name": "bad.svg",
                                    "mimeType": "image/svg+xml",
                                    "buffer": svg_bytes,
                                },
                            )
                            page.click("#uploadUncroppedBtn")
                            page.wait_for_selector("#mediaUploadError")
                            self.assertIn("415", page.locator("#mediaUploadError").inner_text())

                            # 3. Upload signature 1, signature 2, and photo (1-click uncropped)
                            page.select_option("#mediaKindSelect", "signature")
                            page.set_input_files(
                                "#mediaFileInput",
                                {
                                    "name": "sig-alex.png",
                                    "mimeType": "image/png",
                                    "buffer": sig1_bytes,
                                },
                            )
                            page.fill("#mediaAltInput", "Alex signature")
                            page.click("#uploadUncroppedBtn")
                            page.wait_for_selector("#mediaUploadSuccess")

                            page.select_option("#mediaKindSelect", "signature")
                            page.set_input_files(
                                "#mediaFileInput",
                                {
                                    "name": "sig-jordan.png",
                                    "mimeType": "image/png",
                                    "buffer": sig2_bytes,
                                },
                            )
                            page.fill("#mediaAltInput", "Jordan signature")
                            page.click("#uploadUncroppedBtn")
                            page.wait_for_selector("#mediaLibraryGrid article >> nth=1")

                            page.select_option("#mediaKindSelect", "photo")
                            page.set_input_files(
                                "#mediaFileInput",
                                {
                                    "name": "autumn-ridge.jpg",
                                    "mimeType": "image/jpeg",
                                    "buffer": photo_bytes,
                                },
                            )
                            page.fill("#mediaAltInput", "Autumn ridge")
                            page.fill("#mediaCaptionInput", "Ridge view")
                            page.click("#uploadUncroppedBtn")
                            page.wait_for_selector("#mediaLibraryGrid article >> nth=2")

                            # 3b. Exercise optional client-side crop tool -> server-side validated crop upload
                            crop_webp = _make_synthetic_webp(320, 200)
                            page.select_option("#mediaKindSelect", "photo")
                            page.set_input_files(
                                "#mediaFileInput",
                                {
                                    "name": "cropped-view.webp",
                                    "mimeType": "image/webp",
                                    "buffer": crop_webp,
                                },
                            )
                            page.wait_for_selector("#mediaEnableCropCheckbox")
                            page.check("#mediaEnableCropCheckbox")
                            page.fill("#cropXInput", "20")
                            page.fill("#cropYInput", "20")
                            page.fill("#cropWInput", "160")
                            page.fill("#cropHInput", "100")
                            page.click("#uploadCroppedBtn")
                            page.wait_for_selector("#mediaLibraryGrid article >> nth=3")
                            self.assertIn("160x100", page.locator("#mediaUploadSuccess").inner_text())

                            # 4. Signer inline URL validation rejects javascript: scheme
                            page.fill("#signerDisplayNameInput", "Alex Mercer")
                            page.click("#addSignerLinkBtn")
                            page.fill('input[aria-label="Signer footer link 1 label"]', "Bad")
                            page.fill('input[aria-label="Signer footer link 1 URL"]', "javascript:alert(1)")
                            page.click("#saveSignerBtn")
                            page.wait_for_selector("#signerInlineError")
                            self.assertIn("javascript", page.locator("#signerInlineError").inner_text().lower())

                            # Fix URL to safe https: and attach signature 1
                            page.fill('input[aria-label="Signer footer link 1 URL"]', "https://example.com/alex")
                            sig_options = page.locator("#signerAssetSelect option").evaluate_all(
                                "els => els.map(e => ({value: e.value, text: e.textContent}))"
                            )
                            sig_values = [o["value"] for o in sig_options if o["value"]]
                            self.assertGreaterEqual(len(sig_values), 2)
                            page.select_option("#signerAssetSelect", sig_values[0])
                            page.click("#saveSignerBtn")
                            page.wait_for_selector("#signersTable tbody tr >> nth=0")

                            # Create Signer 2 (with XSS attempt in signature_name to verify iframe CSP/escaping!)
                            page.fill("#signerDisplayNameInput", "Jordan Mercer")
                            page.fill("#signerSignatureNameInput", 'Jordan <script>window.__xss_sig=1;</script>')
                            page.select_option("#signerAssetSelect", sig_values[1])
                            page.click("#saveSignerBtn")
                            page.wait_for_selector("#signersTable tbody tr >> nth=1")

                            # 5. Create 2-signer Signer Group and test keyboard-operable reordering
                            page.fill("#groupNameInput", "Alex & Jordan")
                            page.fill("#groupNonSigningInput", "Sam, Riley")
                            page.fill("#groupStyleNotesInput", "Use warm plural voice.")

                            member_opts = page.locator("#groupAddMemberSelect option").evaluate_all(
                                "els => els.map(e => ({value: e.value, text: e.textContent}))"
                            )
                            member_ids = [o["value"] for o in member_opts if o["value"]]
                            self.assertEqual(len(member_ids), 2)
                            page.select_option("#groupAddMemberSelect", member_ids[0])
                            page.click("#groupAddMemberBtn")
                            page.select_option("#groupAddMemberSelect", member_ids[1])
                            page.click("#groupAddMemberBtn")

                            # Move second member up via accessible button and verify reorder
                            page.locator('#groupOrderedMembersList li >> nth=1 >> button:has-text("Up")').click()
                            first_after_move = page.locator("#groupOrderedMembersList li >> nth=0").get_attribute(
                                "data-member-signer-id"
                            )
                            self.assertEqual(first_after_move, member_ids[1])
                            # Move back down
                            page.locator('#groupOrderedMembersList li >> nth=0 >> button:has-text("Down")').click()
                            page.click("#saveSignerGroupBtn")
                            page.wait_for_selector("#signerGroupsTable tbody tr >> nth=0")

                            # 6. Deleting an in-use signature asset displays inline HTTP 409 error
                            in_use_card = page.locator(f'#mediaLibraryGrid article[data-media-id="{sig_values[0]}"]')
                            in_use_card.locator('button:has-text("Delete")').click()
                            page.wait_for_selector("#mediaDeleteError")
                            self.assertIn("409", page.locator("#mediaDeleteError").inner_text())

                            # 7. Switch to Composer, select 2-signer group + photo + XSS caption, verify preview
                            page.click("#nav-composer")
                            page.wait_for_selector("#draftSignerGroupSelect")

                            grp_id = page.locator("#draftSignerGroupSelect option >> nth=1").get_attribute("value")
                            self.assertTrue(grp_id)
                            page.select_option("#draftSignerGroupSelect", grp_id)

                            photo_id = page.locator("#draftPhotoAssetSelect option >> nth=1").get_attribute("value")
                            self.assertTrue(photo_id)
                            page.select_option("#draftPhotoAssetSelect", photo_id)
                            page.select_option("#draftPhotoLayoutSelect", "bottom_keepsake")
                            page.fill(
                                "#draftPhotoCaptionInput",
                                'Ridge view <script>window.__xss_caption = true;</script>',
                            )

                            # Wait for preview iframe srcDoc to include bottom_keepsake and both sig-cells
                            page.wait_for_function(
                                """() => {
                                    const f = document.getElementById('cardPreviewIframe');
                                    return f && f.srcdoc && f.srcdoc.includes('bottom_keepsake') && f.srcdoc.includes('sig-cell');
                                }"""
                            )
                            iframe_el = page.locator("#cardPreviewIframe")
                            self.assertEqual(iframe_el.get_attribute("sandbox"), "")
                            srcdoc = iframe_el.get_attribute("srcdoc") or ""
                            self.assertIn("default-src 'none'; img-src data:; style-src 'unsafe-inline';", srcdoc)
                            self.assertIn("data:image/jpeg;base64,", srcdoc)
                            self.assertIn("data:image/png;base64,", srcdoc)
                            self.assertNotIn("<script>window.__xss_caption", srcdoc)
                            self.assertNotIn("<script>window.__xss_sig", srcdoc)
                            self.assertIsNone(page.evaluate("window.__xss_caption ?? null"))
                            self.assertIsNone(page.evaluate("window.__xss_sig ?? null"))

                            # Test switching to Mobile preview mode in Composer UI
                            page.click("#previewMobileBtn")
                            self.assertEqual(
                                page.locator("#previewMobileBtn").get_attribute("aria-selected"),
                                "true",
                            )

                            # 8. Fetch rendered preview HTML directly and verify desktop side-by-side
                            #    and mobile (375x812 and 480x800) vertical stacking + zero overflow!
                            preview_resp = httpx.post(
                                f"{srv.base_url}/api/preview",
                                headers=CSRF_HEADERS,
                                json={
                                    "signer_group_id": grp_id,
                                    "photo_media_asset_id": photo_id,
                                    "photo_layout": "framed_inset",
                                    "photo_caption": "Autumn afternoon",
                                    "note": {
                                        "template": "holiday-classic",
                                        "subject": "Warm wishes",
                                        "title": "Season's Greetings",
                                        "salutation": "Dear Claire,",
                                        "paragraphs": ["Hope your season is peaceful and bright."],
                                        "closing": "Warmly,",
                                        "include_signature_image": True,
                                    },
                                },
                            )
                            self.assertEqual(preview_resp.status_code, 200, preview_resp.text)
                            card_html = preview_resp.json()["html"]

                            # Desktop viewport (800x900): 2 signature cells side by side, no overflow
                            render_page = browser.new_page(viewport={"width": 800, "height": 900})
                            render_page.set_content(card_html, wait_until="load")
                            desktop_metrics = render_page.evaluate(
                                """() => {
                                    const cells = Array.from(document.querySelectorAll('.sig-cell')).map(el => {
                                        const r = el.getBoundingClientRect();
                                        return { x: r.x, y: r.y, width: r.width, height: r.height };
                                    });
                                    return {
                                        cells,
                                        scrollWidth: document.documentElement.scrollWidth,
                                        clientWidth: document.documentElement.clientWidth,
                                    };
                                }"""
                            )
                            self.assertEqual(len(desktop_metrics["cells"]), 2)
                            dc1, dc2 = desktop_metrics["cells"]
                            self.assertGreater(dc2["x"], dc1["x"] + dc1["width"] * 0.5)
                            self.assertLessEqual(
                                desktop_metrics["scrollWidth"],
                                desktop_metrics["clientWidth"],
                            )

                            # Mobile viewports (375x812 and 480x800): vertical stacking & zero overflow
                            for vw, vh in ((375, 812), (480, 800)):
                                render_page.set_viewport_size({"width": vw, "height": vh})
                                mobile_metrics = render_page.evaluate(
                                    """() => {
                                        const cells = Array.from(document.querySelectorAll('.sig-cell')).map(el => {
                                            const r = el.getBoundingClientRect();
                                            return { x: r.x, y: r.y, width: r.width, height: r.height };
                                        });
                                        return {
                                            cells,
                                            scrollWidth: document.documentElement.scrollWidth,
                                            clientWidth: document.documentElement.clientWidth,
                                        };
                                    }"""
                                )
                                self.assertEqual(len(mobile_metrics["cells"]), 2)
                                mc1, mc2 = mobile_metrics["cells"]
                                self.assertGreaterEqual(
                                    mc2["y"],
                                    mc1["y"] + mc1["height"] - 0.5,
                                    f"Expected vertical stacking at {vw}x{vh}: cell1={mc1}, cell2={mc2}",
                                )
                                self.assertLessEqual(
                                    mobile_metrics["scrollWidth"],
                                    mobile_metrics["clientWidth"],
                                    f"Expected zero horizontal overflow at {vw}x{vh}: {mobile_metrics}",
                                )

                            render_page.close()
                            self.assertEqual(page_errors, [], f"Unexpected page errors: {page_errors}")
                            self.assertEqual(
                                console_errors,
                                [],
                                f"Unexpected console errors: {console_errors}",
                            )
                        finally:
                            browser.close()
            finally:
                engine.dispose()


if __name__ == "__main__":
    unittest.main()
