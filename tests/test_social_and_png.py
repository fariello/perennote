"""Unit, isolation, ASGI API, and Playwright UI tests for Milestone 3.

Covers isolated headless Chromium Card-to-PNG rendering (1200x630 and 1080x1080,
omit_private_footer, file:///HTTP/HTTPS/WS/JS blocking, timeout -> timed_out
with process cleanup, bounded semaphore concurrency, MediaStoreAdapter storage),
Share Assist caption tailoring, unsafe URL neutralization, manual interaction
logging, official LinkedIn OAuth 2.0 (w_member_social) PKCE/state validation,
AEAD AAD-encrypted token storage, REST image upload + post publishing, redacted
failure recording, cross-workspace isolation, CSRF/owner-role guards, and the
accessible Social & Share Assist drawer UI.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import shutil
import socket
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import uvicorn
from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import Engine, select

from perennote import api as api_mod
from perennote import auth as auth_mod
from perennote import card_renderer
from perennote import config as cfg_mod
from perennote import crypto as crypto_mod
from perennote import jobs as jobs_mod
from perennote import media_store as ms_mod
from perennote import png_renderer as png_mod
from perennote import social as social_mod
from perennote.db_session import (
    create_db_engine,
    open_system_session,
    open_workspace_session,
)
from perennote.models import (
    BackgroundJob,
    CardDraft,
    Household,
    Interaction,
    InteractionParticipant,
    MediaAsset,
    Person,
    PersonChannel,
    Signer,
    SignerGroup,
    SignerGroupMember,
    SocialPost,
    Workspace,
    WorkspaceCredential,
    new_id,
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


def _test_key_ring() -> crypto_mod.KeyRing:
    return crypto_mod.KeyRing(keys={"v1": b"S" * 32}, active_version="v1")


def _make_tiny_png(color: tuple[int, int, int] = (20, 80, 120), size: tuple[int, int] = (80, 32)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color=color).save(buf, format="PNG")
    return buf.getvalue()


class _HeaderWorkspaceAuthAdapter(auth_mod.AuthAdapter):
    """Test auth adapter selecting workspace/user/role via headers while enforcing real CSRF."""

    trust_forwarded_host = False

    def __init__(self, default_ws: str, default_user: str = "owner-a", default_role: str = "owner") -> None:
        self.default_ws = default_ws
        self.default_user = default_user
        self.default_role = default_role

    def authenticate(self, request: Request) -> auth_mod.AuthContext:
        ws_id = (request.headers.get("X-Test-Workspace") or self.default_ws).strip()
        user_id = (request.headers.get("X-Test-User") or self.default_user).strip()
        role = (request.headers.get("X-Test-Role") or self.default_role).strip()
        return auth_mod.AuthContext(
            workspace_id=ws_id,
            user_id=user_id,
            email=f"{user_id}@example.com",
            role=role,
            is_instance_admin=(role == "owner"),
            auth_method="test_header",
        )


def _csrf_headers(
    *,
    workspace_id: str | None = None,
    user_id: str | None = None,
    role: str | None = None,
) -> dict[str, str]:
    headers = {auth_mod.CSRF_REQUESTED_WITH_HEADER: auth_mod.CSRF_REQUESTED_WITH_VALUE}
    if workspace_id is not None:
        headers["X-Test-Workspace"] = workspace_id
    if user_id is not None:
        headers["X-Test-User"] = user_id
    if role is not None:
        headers["X-Test-Role"] = role
    return headers


def _seed_workspace_with_draft(
    engine: Engine,
    media_store: ms_mod.MediaStoreAdapter,
    *,
    workspace_id: str,
    slug: str,
    with_household: bool = False,
) -> dict[str, str]:
    now = utc_now()
    with open_system_session(engine, reason="seed social/png test workspace") as sys_sess:
        sys_sess.add(
            Workspace(
                id=workspace_id,
                name=f"Workspace {slug}",
                slug=slug,
                from_name="Synthetic Sender",
                from_email="private.sender@example.com",
                default_bcc_email="archive@example.com",
                location="Portland, OR",
                default_footer_key="personal",
                settings_json=json.dumps(
                    {
                        "signature_name": "Synthetic Sender",
                        "footers": {
                            "personal": {
                                "name": "Synthetic Sender",
                                "lines": [
                                    "Portland, OR",
                                    "Email: private.sender@example.com",
                                    "Phone: +1 (555) 010-2233",
                                ],
                                "links": [
                                    {"label": "Personal Site", "href": "https://example.org/studio"},
                                    {"label": "Email Me", "href": "mailto:private.sender@example.com"},
                                    {"label": "Call Me", "href": "tel:+15550102233"},
                                ],
                            }
                        },
                    }
                ),
                created_at=now,
                updated_at=now,
            )
        )
        sys_sess.commit()

    with open_workspace_session(engine, workspace_id) as sess:
        sig_asset_id = new_id()
        sig_blob_key = f"signatures/{sig_asset_id}.png"
        sig_bytes = _make_tiny_png()
        media_store.put_blob(workspace_id, sig_blob_key, sig_bytes, content_type="image/png")
        sess.add(
            MediaAsset(
                id=sig_asset_id,
                workspace_id=workspace_id,
                asset_kind="signature",
                blob_key=sig_blob_key,
                content_type="image/png",
                byte_size=len(sig_bytes),
                width=80,
                height=32,
                sha256="0" * 64,
                original_filename="sig.png",
                created_at=now,
                updated_at=now,
            )
        )
        sess.flush()
        signer_id = new_id()
        sess.add(
            Signer(
                id=signer_id,
                workspace_id=workspace_id,
                display_name="Synthetic Sender",
                signature_name="Synthetic",
                email="private.sender@example.com",
                signature_media_asset_id=sig_asset_id,
                created_at=now,
                updated_at=now,
            )
        )
        sg_id = new_id()
        sess.add(
            SignerGroup(
                id=sg_id,
                workspace_id=workspace_id,
                name="Personal Signer",
                slug="personal",
                closing_default="Warmly,",
                footer_style="personal",
                footer_name="Synthetic Sender",
                footer_lines_json=json.dumps(
                    [
                        "Portland, OR",
                        "private.sender@example.com",
                        "+1 (555) 010-2233",
                    ]
                ),
                footer_links_json=json.dumps(
                    [
                        {"label": "Portfolio", "href": "https://example.org/portfolio"},
                        {"label": "Direct Email", "href": "mailto:private.sender@example.com"},
                        {"label": "Mobile", "href": "tel:+15550102233"},
                    ]
                ),
                is_default=True,
                created_at=now,
                updated_at=now,
            )
        )
        sess.flush()
        sess.add(
            SignerGroupMember(
                workspace_id=workspace_id,
                signer_group_id=sg_id,
                signer_id=signer_id,
                position=0,
                created_at=now,
            )
        )

        hh_id: str | None = None
        p1_id = new_id()
        p2_id: str | None = None

        if with_household:
            hh_id = new_id()
            sess.add(
                Household(
                    id=hh_id,
                    workspace_id=workspace_id,
                    name="Rivera Household",
                    salutation_name="Alex & Jordan",
                    created_at=now,
                    updated_at=now,
                )
            )
            sess.flush()
            p2_id = new_id()

        sess.add(
            Person(
                id=p1_id,
                workspace_id=workspace_id,
                household_id=hh_id,
                name="Alex Rivera",
                salutation_name="Alex",
                circle="Friends",
                extra_links_json=json.dumps(
                    {
                        "Blog": "https://example.org/alex-blog",
                        "UnsafeData": "data:text/html,<script>alert(1)</script>",
                    }
                ),
                created_at=now,
                updated_at=now,
            )
        )
        if p2_id is not None:
            sess.add(
                Person(
                    id=p2_id,
                    workspace_id=workspace_id,
                    household_id=hh_id,
                    name="Jordan Rivera",
                    salutation_name="Jordan",
                    circle="Friends",
                    created_at=now,
                    updated_at=now,
                )
            )
        sess.flush()
        sess.add(
            PersonChannel(
                workspace_id=workspace_id,
                person_id=p1_id,
                channel_type="email",
                label="Personal",
                value="alex.rivera@example.com",
                is_primary=True,
                created_at=now,
                updated_at=now,
            )
        )
        sess.add(
            PersonChannel(
                workspace_id=workspace_id,
                person_id=p1_id,
                channel_type="linkedin",
                label="LinkedIn",
                value="https://www.linkedin.com/in/alex-rivera-synthetic",
                is_primary=True,
                created_at=now,
                updated_at=now,
            )
        )
        sess.add(
            PersonChannel(
                workspace_id=workspace_id,
                person_id=p1_id,
                channel_type="social",
                label="MaliciousLink",
                value="javascript:alert(1)",
                is_primary=False,
                created_at=now,
                updated_at=now,
            )
        )

        if p2_id is not None:
            sess.add(
                PersonChannel(
                    workspace_id=workspace_id,
                    person_id=p2_id,
                    channel_type="email",
                    label="Personal",
                    value="jordan.rivera@example.com",
                    is_primary=True,
                    created_at=now,
                    updated_at=now,
                )
            )

        draft_id = new_id()
        sess.add(
            CardDraft(
                id=draft_id,
                workspace_id=workspace_id,
                slug="winter-note",
                campaign_item_id=None,
                person_id=None if with_household else p1_id,
                household_id=hh_id if with_household else None,
                signer_group_id=sg_id,
                occasion_type="holiday",
                template="holiday-classic",
                to_addrs_json=json.dumps(["alex.rivera@example.com"]),
                subject="Warm Winter Wishes",
                title="Season's Greetings",
                subtitle="December 2026",
                salutation="Dear Alex & Jordan," if with_household else "Dear Alex,",
                paragraphs_json=json.dumps(
                    [
                        "Wishing you a calm and joyful winter season.",
                        "Looking forward to catching up in the new year.",
                    ]
                ),
                closing="Warmly,",
                include_signature_image=True,
                footer_style="personal",
                created_at=now,
                updated_at=now,
            )
        )
        sess.commit()

    return {
        "workspace_id": workspace_id,
        "person_id": p1_id,
        "person2_id": p2_id or "",
        "household_id": hh_id or "",
        "signer_group_id": sg_id,
        "draft_id": draft_id,
    }


class _LocalProbeListener:
    """Listens on an ephemeral loopback TCP port and records any inbound probe connections."""

    def __init__(self) -> None:
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.sock.listen(16)
        self.sock.settimeout(0.1)
        self.hits: list[bytes] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _addr = self.sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            try:
                conn.settimeout(0.2)
                data = conn.recv(4096)
                self.hits.append(data)
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nOK")
            except OSError:
                self.hits.append(b"")
            finally:
                conn.close()

    def __enter__(self) -> "_LocalProbeListener":
        self._thread.start()
        return self

    def __exit__(self, *_args: Any) -> None:
        self._stop.set()
        try:
            self.sock.close()
        except OSError:
            pass
        self._thread.join(timeout=2.0)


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
            raise RuntimeError("Uvicorn test server failed to start.")
        return self

    def __exit__(self, *_args: Any) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=8.0)


def _launch_playwright_chromium(playwright: Any) -> Any:
    exe = png_mod.discover_chromium_executable()
    return playwright.chromium.launch(headless=True, executable_path=str(exe))


def _make_mock_linkedin_transport(
    captured_requests: list[dict[str, Any]],
    *,
    fail_post_with_secret: str | None = None,
) -> httpx.MockTransport:
    """Create a deterministic httpx.MockTransport emulating official LinkedIn OAuth & REST APIs."""

    def _handler(request: httpx.Request) -> httpx.Response:
        body_bytes = request.content or b""
        captured_requests.append(
            {
                "method": request.method,
                "url": str(request.url),
                "headers": dict(request.headers),
                "content": body_bytes,
            }
        )
        url_str = str(request.url)
        if url_str.startswith("https://www.linkedin.com/oauth/v2/accessToken"):
            return httpx.Response(
                200,
                json={
                    "access_token": "li-synthetic-access-token-9999",
                    "expires_in": 5184000,
                    "refresh_token": "li-synthetic-refresh-token-8888",
                    "refresh_token_expires_in": 31536000,
                    "scope": "openid profile w_member_social",
                },
            )
        if url_str.startswith("https://api.linkedin.com/v2/userinfo"):
            return httpx.Response(
                200,
                json={
                    "sub": "member-42",
                    "name": "Synthetic Member",
                },
            )
        if url_str.startswith("https://api.linkedin.com/rest/images"):
            return httpx.Response(
                200,
                json={
                    "value": {
                        "uploadUrl": "https://api.linkedin.com/mediaUpload/synthetic-slot-1",
                        "image": "urn:li:image:synthetic-img-123",
                    }
                },
            )
        if url_str.startswith("https://api.linkedin.com/mediaUpload/"):
            return httpx.Response(201, content=b"")
        if url_str.startswith("https://api.linkedin.com/rest/posts"):
            if fail_post_with_secret is not None:
                return httpx.Response(
                    500,
                    text=(
                        f"Upstream error while authenticating Authorization: Bearer {fail_post_with_secret} "
                        f"with refresh_token=li-synthetic-refresh-token-8888"
                    ),
                )
            return httpx.Response(
                201,
                headers={"x-restli-id": "urn:li:share:7777777"},
                json={"id": "urn:li:share:7777777"},
            )
        return httpx.Response(404, text="Unexpected mock LinkedIn URL")

    return httpx.MockTransport(_handler)


# ---------------------------------------------------------------------------
# V-01: Isolated Card-to-PNG renderer tests
# ---------------------------------------------------------------------------


class TestIsolatedPngRenderer(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.engine = _upgrade_sqlite_db(self.tmp_path / "png_test.db")
        self.media_store = ms_mod.LocalMediaStoreAdapter(self.tmp_path / "media")
        self.paths = cfg_mod.PerennotePaths.from_data_dir(self.tmp_path / "data")
        self.seed = _seed_workspace_with_draft(
            self.engine,
            self.media_store,
            workspace_id="ws-png-1",
            slug="png-test",
        )

    def tearDown(self) -> None:
        self.engine.dispose()
        self._tmp.cleanup()

    def test_render_card_draft_1200x630_and_1080x1080_via_media_store_and_omit_footer(self) -> None:
        renderer = png_mod.IsolatedPngRenderer(timeout_seconds=20.0, max_concurrency=2)
        ws_id = self.seed["workspace_id"]
        draft_id = self.seed["draft_id"]

        # Verify omit_private_footer=True strips private email/phone from HTML & text
        with open_workspace_session(self.engine, ws_id) as sess:
            draft = sess.scalars(select(CardDraft).where(CardDraft.id == draft_id)).one()
            ws = sess.scalars(select(Workspace).where(Workspace.id == ws_id)).one()
            sg_data = card_renderer.load_signer_group_render_data(
                sess,
                draft.signer_group_id or "",
                self.media_store,
            )
            note = {
                "slug": draft.slug,
                "template": draft.template,
                "subject": draft.subject,
                "title": draft.title,
                "subtitle": draft.subtitle,
                "salutation": draft.salutation,
                "paragraphs": json.loads(draft.paragraphs_json),
                "closing": draft.closing,
                "include_signature_image": True,
                "footer_style": draft.footer_style,
            }
            profile = json.loads(json.dumps(cfg_mod.load_profile(self.paths)))
            profile["from_email"] = ws.from_email
            template = card_renderer.mailer.get_template(
                draft.template,
                self.paths.templates_dir,
                location=ws.location,
            )
            omitted_preview = card_renderer.render_card_preview(
                note,
                template,
                profile,
                signer_group=sg_data,
                from_email=ws.from_email,
                assets_dir=self.paths.assets_dir,
                omit_private_footer=True,
            )
            included_preview = card_renderer.render_card_preview(
                note,
                template,
                profile,
                signer_group=sg_data,
                from_email=ws.from_email,
                assets_dir=self.paths.assets_dir,
                omit_private_footer=False,
            )

        self.assertNotIn("private.sender@example.com", omitted_preview["html"])
        self.assertNotIn("010-2233", omitted_preview["html"])
        self.assertNotIn("mailto:", omitted_preview["html"])
        self.assertNotIn("tel:", omitted_preview["html"])
        self.assertIn("https://example.org/portfolio", omitted_preview["html"])
        self.assertIn("private.sender@example.com", included_preview["html"])
        self.assertIn("010-2233", included_preview["html"])

        # Render exact 1200x630 and 1080x1080 PNGs via MediaStoreAdapter
        async def _render_both() -> tuple[dict[str, Any], dict[str, Any]]:
            with open_workspace_session(self.engine, ws_id) as s1:
                d1 = s1.scalars(select(CardDraft).where(CardDraft.id == draft_id)).one()
                res_land = await renderer.render_card_draft_to_media_asset(
                    s1,
                    d1,
                    media_store=self.media_store,
                    paths=self.paths,
                    size="1200x630",
                    omit_private_footer=True,
                )
            with open_workspace_session(self.engine, ws_id) as s2:
                d2 = s2.scalars(select(CardDraft).where(CardDraft.id == draft_id)).one()
                res_sq = await renderer.render_card_draft_to_media_asset(
                    s2,
                    d2,
                    media_store=self.media_store,
                    paths=self.paths,
                    size="1080x1080",
                    omit_private_footer=False,
                )
            return res_land, res_sq

        res_land, res_sq = asyncio.run(_render_both())

        self.assertEqual((res_land["width"], res_land["height"]), (1200, 630))
        self.assertTrue(res_land["omit_private_footer"])
        self.assertEqual((res_sq["width"], res_sq["height"]), (1080, 1080))
        self.assertFalse(res_sq["omit_private_footer"])

        land_bytes = self.media_store.get_blob(ws_id, res_land["blob_key"])
        sq_bytes = self.media_store.get_blob(ws_id, res_sq["blob_key"])
        with Image.open(io.BytesIO(land_bytes)) as im_land:
            self.assertEqual(im_land.format, "PNG")
            self.assertEqual(im_land.size, (1200, 630))
        with Image.open(io.BytesIO(sq_bytes)) as im_sq:
            self.assertEqual(im_sq.format, "PNG")
            self.assertEqual(im_sq.size, (1080, 1080))

        with open_workspace_session(self.engine, ws_id) as sess:
            a1 = sess.scalars(
                select(MediaAsset).where(MediaAsset.id == res_land["media_asset_id"])
            ).first()
            a2 = sess.scalars(
                select(MediaAsset).where(MediaAsset.id == res_sq["media_asset_id"])
            ).first()
            self.assertIsNotNone(a1)
            self.assertIsNotNone(a2)
            assert a1 is not None and a2 is not None
            self.assertEqual(a1.asset_kind, png_mod.PNG_RENDER_ASSET_KIND)
            self.assertEqual((a1.width, a1.height), (1200, 630))
            self.assertEqual((a2.width, a2.height), (1080, 1080))

    def test_isolation_blocks_file_http_ws_and_javascript_in_both_drivers(self) -> None:
        with _LocalProbeListener() as listener:
            hostile_html = f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"><title>Probe</title></head>
<body style="margin:0;padding:0;background-color:#ffffff;">
  <img src="file:///etc/passwd" alt="file-probe">
  <img src="http://127.0.0.1:{listener.port}/img-probe" alt="http-img-probe">
  <link rel="stylesheet" href="http://127.0.0.1:{listener.port}/css-probe">
  <script>
    document.body.style.backgroundColor = '#ff0000';
    try {{ fetch('http://127.0.0.1:{listener.port}/fetch-probe'); }} catch (e) {{}}
    try {{ new WebSocket('ws://127.0.0.1:{listener.port}/ws-probe'); }} catch (e) {{}}
  </script>
</body>
</html>"""

            # Test Playwright async path AND zero-dependency CDP subprocess path
            for use_pw in (True, False):
                renderer = png_mod.IsolatedPngRenderer(
                    timeout_seconds=20.0,
                    max_concurrency=2,
                    use_playwright=use_pw,
                )
                png_bytes = asyncio.run(
                    renderer.render_html_to_png(
                        hostile_html,
                        size="1200x630",
                        apply_card_stage=False,
                    )
                )
                with Image.open(io.BytesIO(png_bytes)) as img:
                    self.assertEqual(img.format, "PNG")
                    self.assertEqual(img.size, (1200, 630))
                    # Pixel must remain white (#ffffff), never red (#ff0000) from <script>
                    rgb = img.convert("RGB").getpixel((600, 315))
                    self.assertEqual(
                        rgb,
                        (255, 255, 255),
                        f"Script mutated page background under use_playwright={use_pw}: got {rgb}",
                    )

            self.assertEqual(
                len(listener.hits),
                0,
                f"Isolation leaked outbound probe hits: {listener.hits!r}",
            )

    def test_timeout_transitions_job_to_timed_out_and_kills_process_group(self) -> None:
        # Create a fake hanging chromium executable that records its PID and sleeps forever
        pid_file = self.tmp_path / "hanging_pid.txt"
        fake_browser = self.tmp_path / "fake_chromium.sh"
        fake_browser.write_text(
            "#!/bin/sh\n"
            f"echo $$ > {pid_file}\n"
            "sleep 60\n",
            encoding="utf-8",
        )
        os.chmod(fake_browser, 0o700)

        renderer = png_mod.IsolatedPngRenderer(
            chromium_path=fake_browser,
            timeout_seconds=0.4,
            max_concurrency=2,
            use_playwright=False,
        )
        registry = jobs_mod.JobRegistry()
        jobs_mod.register_card_png_render_handler(
            registry,
            media_store=self.media_store,
            paths=self.paths,
            renderer=renderer,
        )
        runner = jobs_mod.AsyncJobRunner(
            engine=self.engine,
            media_store=self.media_store,
            registry=registry,
        )

        ws_id = self.seed["workspace_id"]
        draft_id = self.seed["draft_id"]
        job_id = new_id()
        now = utc_now()
        with open_workspace_session(self.engine, ws_id) as sess:
            sess.add(
                BackgroundJob(
                    id=job_id,
                    workspace_id=ws_id,
                    job_type=jobs_mod.CARD_PNG_RENDER_JOB_TYPE,
                    card_draft_id=draft_id,
                    status="queued",
                    payload_json=json.dumps(
                        {
                            "card_draft_id": draft_id,
                            "size": "1200x630",
                            "omit_private_footer": True,
                            "timeout_seconds": 0.4,
                        }
                    ),
                    timeout_seconds=5,
                    created_at=now,
                    updated_at=now,
                )
            )
            sess.commit()

        claimed = asyncio.run(runner.run_once())
        self.assertIsNotNone(claimed)

        with open_workspace_session(self.engine, ws_id) as sess:
            row = sess.scalars(select(BackgroundJob).where(BackgroundJob.id == job_id)).one()
            self.assertEqual(row.status, "timed_out")
            self.assertIn("timed out", row.error.lower())

        # Confirm the hanging browser process group was terminated
        self.assertTrue(pid_file.exists())
        hung_pid = int(pid_file.read_text(encoding="utf-8").strip())
        time.sleep(0.1)
        with self.assertRaises(ProcessLookupError):
            os.kill(hung_pid, 0)

    def test_semaphore_bounds_concurrent_renders(self) -> None:
        renderer = png_mod.IsolatedPngRenderer(timeout_seconds=20.0, max_concurrency=2)
        sample_html = (
            "<!DOCTYPE html><html><body style='margin:0;background:#f5f2eb;'>"
            "<div style='padding:40px;font-family:Georgia,serif;'>Bounded render</div>"
            "</body></html>"
        )

        async def _run_four() -> list[bytes]:
            return await asyncio.gather(
                *[renderer.render_html_to_png(sample_html, size="1200x630") for _ in range(4)]
            )

        results = asyncio.run(_run_four())
        self.assertEqual(len(results), 4)
        self.assertLessEqual(renderer.max_observed_concurrency, 2)
        self.assertEqual(renderer.active_renders, 0)
        for png_bytes in results:
            with Image.open(io.BytesIO(png_bytes)) as img:
                self.assertEqual(img.size, (1200, 630))


# ---------------------------------------------------------------------------
# V-02 & V-03: LinkedIn OAuth/Publishing, Share Assist, SSE, CSRF, Isolation
# ---------------------------------------------------------------------------


class TestLinkedInAndSocialApi(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.engine = _upgrade_sqlite_db(self.tmp_path / "social_api.db")
        self.media_store = ms_mod.LocalMediaStoreAdapter(self.tmp_path / "media")
        self.key_ring = _test_key_ring()
        self.seed_a = _seed_workspace_with_draft(
            self.engine,
            self.media_store,
            workspace_id="ws-alpha",
            slug="alpha",
            with_household=True,
        )
        self.seed_b = _seed_workspace_with_draft(
            self.engine,
            self.media_store,
            workspace_id="ws-beta",
            slug="beta",
            with_household=False,
        )
        self.li_config = social_mod.LinkedInOAuthConfig(
            client_id="li-test-client-id",
            client_secret="li-test-client-secret-topsecret",
            redirect_uri="https://perennote.example.org/api/social/linkedin/callback",
        )

    def tearDown(self) -> None:
        self.engine.dispose()
        self._tmp.cleanup()

    def _build_app(
        self,
        *,
        captured_requests: list[dict[str, Any]],
        fail_post_with_secret: str | None = None,
        state_store: social_mod.OAuthStateStore | None = None,
    ) -> FastAPI:
        transport = _make_mock_linkedin_transport(
            captured_requests,
            fail_post_with_secret=fail_post_with_secret,
        )
        return api_mod.create_app(
            engine=self.engine,
            data_dir=self.tmp_path / "data",
            media_store=self.media_store,
            auth_adapter=_HeaderWorkspaceAuthAdapter(default_ws=self.seed_a["workspace_id"]),
            start_embedded_worker=False,
            key_ring=self.key_ring,
            perennote_mode="solo",
            linkedin_config=self.li_config,
            linkedin_http_transport=transport,
            oauth_state_store=state_store or social_mod.OAuthStateStore(ttl_seconds=600),
            sse_poll_interval=0.02,
        )

    def test_linkedin_oauth_pkce_state_aead_encryption_and_replay_refusal(self) -> None:
        captured: list[dict[str, Any]] = []
        state_store = social_mod.OAuthStateStore(ttl_seconds=600)
        app = self._build_app(captured_requests=captured, state_store=state_store)

        with TestClient(app) as client:
            # 1. Start OAuth connect
            connect_resp = client.post(
                "/api/social/linkedin/connect",
                json={},
                headers=_csrf_headers(workspace_id="ws-alpha", user_id="owner-a"),
            )
            self.assertEqual(connect_resp.status_code, 200, connect_resp.text)
            connect_data = connect_resp.json()
            state_val = connect_data["state"]
            self.assertGreaterEqual(len(state_val), 32)
            auth_url = urlparse(connect_data["authorize_url"])
            qs = parse_qs(auth_url.query)
            self.assertEqual(qs["code_challenge_method"], ["S256"])
            self.assertIn("w_member_social", qs["scope"][0])
            self.assertEqual(qs["state"], [state_val])
            issued_challenge = qs["code_challenge"][0]

            # 2. Cross-workspace callback must fail closed with HTTP 403
            cross_ws = client.post(
                "/api/social/linkedin/callback",
                json={"code": "auth-code-1", "state": state_val},
                headers=_csrf_headers(workspace_id="ws-beta", user_id="owner-b"),
            )
            self.assertEqual(cross_ws.status_code, 403)

            # 3. Cross-user callback inside same workspace must fail closed with HTTP 403
            cross_user = client.post(
                "/api/social/linkedin/callback",
                json={"code": "auth-code-1", "state": state_val},
                headers=_csrf_headers(workspace_id="ws-alpha", user_id="other-owner"),
            )
            self.assertEqual(cross_user.status_code, 403)

            # 4. Invalid redirect_uri must fail with HTTP 400
            bad_redir = client.post(
                "/api/social/linkedin/callback",
                json={
                    "code": "auth-code-1",
                    "state": state_val,
                    "redirect_uri": "https://evil.example.net/steal",
                },
                headers=_csrf_headers(workspace_id="ws-alpha", user_id="owner-a"),
            )
            self.assertEqual(bad_redir.status_code, 400)

            # 5. Valid callback succeeds and exchanges code with PKCE code_verifier
            cb_resp = client.get(
                "/api/social/linkedin/callback",
                params={"code": "auth-code-valid", "state": state_val},
                headers=_csrf_headers(workspace_id="ws-alpha", user_id="owner-a"),
            )
            self.assertEqual(cb_resp.status_code, 200, cb_resp.text)
            cb_json = cb_resp.json()
            self.assertTrue(cb_json["ok"])
            self.assertTrue(cb_json["connection"]["connected"])
            self.assertEqual(cb_json["connection"]["member_urn"], "urn:li:person:member-42")
            self.assertNotIn("li-synthetic-access-token-9999", cb_resp.text)
            self.assertNotIn("li-synthetic-refresh-token-8888", cb_resp.text)

            # Verify PKCE verifier sent to LinkedIn matches S256(verifier) == issued_challenge
            token_req = next(
                r for r in captured if "oauth/v2/accessToken" in r["url"]
            )
            form_fields = parse_qs(token_req["content"].decode("utf-8"))
            sent_verifier = form_fields["code_verifier"][0]
            import base64
            import hashlib

            expected_challenge = (
                base64.urlsafe_b64encode(hashlib.sha256(sent_verifier.encode("ascii")).digest())
                .rstrip(b"=")
                .decode("ascii")
            )
            self.assertEqual(expected_challenge, issued_challenge)

            # 6. Replay of the same state fails closed with HTTP 400
            replay_resp = client.post(
                "/api/social/linkedin/callback",
                json={"code": "auth-code-valid", "state": state_val},
                headers=_csrf_headers(workspace_id="ws-alpha", user_id="owner-a"),
            )
            self.assertEqual(replay_resp.status_code, 400)

            # 7. Invalid unknown state fails with HTTP 400
            invalid_resp = client.post(
                "/api/social/linkedin/callback",
                json={"code": "auth-code-valid", "state": "nonexistent-state-xyz"},
                headers=_csrf_headers(workspace_id="ws-alpha", user_id="owner-a"),
            )
            self.assertEqual(invalid_resp.status_code, 400)

            # 8. Expired state fails with HTTP 400
            expired_pending = state_store.issue(
                workspace_id="ws-alpha",
                user_id="owner-a",
                provider_id="linkedin",
                redirect_uri=self.li_config.redirect_uri,
                now=utc_now() - timedelta(minutes=15),
            )
            expired_resp = client.post(
                "/api/social/linkedin/callback",
                json={"code": "auth-code-valid", "state": expired_pending.state},
                headers=_csrf_headers(workspace_id="ws-alpha", user_id="owner-a"),
            )
            self.assertEqual(expired_resp.status_code, 400)

            # 9. Verify AEAD AAD-encrypted token storage in workspace_credentials
            with open_workspace_session(self.engine, "ws-alpha") as sess:
                cred = sess.scalars(
                    select(WorkspaceCredential).where(
                        WorkspaceCredential.purpose == social_mod.LINKEDIN_CREDENTIAL_PURPOSE
                    )
                ).one()
                self.assertNotIn("li-synthetic-access-token-9999", cred.ciphertext)
                self.assertNotIn("li-synthetic-refresh-token-8888", cred.ciphertext)
                self.assertNotIn("li-synthetic-access-token-9999", cred.metadata_json)
                self.assertNotIn("li-synthetic-refresh-token-8888", cred.metadata_json)
                # Transplanting ciphertext to ws-beta fails AEAD AAD check
                with self.assertRaises(crypto_mod.CryptoError):
                    crypto_mod.decrypt_json(
                        cred.ciphertext,
                        workspace_id="ws-beta",
                        credential_id=cred.id,
                        purpose=cred.purpose,
                        key_ring=self.key_ring,
                        expected_key_version=cred.key_version,
                    )

            # 10. Status read is masked (zero plaintext tokens)
            status_resp = client.get(
                "/api/social/linkedin/status",
                headers=_csrf_headers(workspace_id="ws-alpha", user_id="owner-a"),
            )
            self.assertEqual(status_resp.status_code, 200)
            self.assertTrue(status_resp.json()["connection"]["connected"])
            self.assertNotIn("li-synthetic-access-token-9999", status_resp.text)
            self.assertNotIn("li-synthetic-refresh-token-8888", status_resp.text)

            # 11. Disconnect deletes stored credentials cleanly
            disc_resp = client.delete(
                "/api/social/linkedin/disconnect",
                headers=_csrf_headers(workspace_id="ws-alpha", user_id="owner-a"),
            )
            self.assertEqual(disc_resp.status_code, 200)
            self.assertTrue(disc_resp.json()["disconnected"])
            self.assertFalse(disc_resp.json()["connection"]["connected"])

            with open_workspace_session(self.engine, "ws-alpha") as sess:
                remaining = sess.scalars(
                    select(WorkspaceCredential).where(
                        WorkspaceCredential.purpose == social_mod.LINKEDIN_CREDENTIAL_PURPOSE
                    )
                ).all()
                self.assertEqual(len(remaining), 0)

    def test_linkedin_publish_uploads_png_creates_post_and_logs_household_participants(self) -> None:
        captured: list[dict[str, Any]] = []
        app = self._build_app(captured_requests=captured)

        # Store encrypted LinkedIn tokens directly for ws-alpha
        with open_workspace_session(self.engine, "ws-alpha") as sess:
            social_mod.store_linkedin_tokens(
                sess,
                social_mod.OAuthTokenBundle(
                    access_token="li-synthetic-access-token-9999",
                    refresh_token="li-synthetic-refresh-token-8888",
                    member_urn="urn:li:person:member-42",
                    member_name="Synthetic Member",
                ),
                key_ring=self.key_ring,
            )
            # Store a synthetic rendered PNG asset via MediaStoreAdapter
            png_bytes = _make_tiny_png(size=(1200, 630))
            png_asset_id = new_id()
            blob_key = f"png-renders/{png_asset_id}.png"
            self.media_store.put_blob("ws-alpha", blob_key, png_bytes, content_type="image/png")
            now = utc_now()
            sess.add(
                MediaAsset(
                    id=png_asset_id,
                    workspace_id="ws-alpha",
                    asset_kind=png_mod.PNG_RENDER_ASSET_KIND,
                    blob_key=blob_key,
                    content_type="image/png",
                    byte_size=len(png_bytes),
                    width=1200,
                    height=630,
                    sha256="1" * 64,
                    original_filename="perennote-winter-note-1200x630.png",
                    alt_text="Warm Winter Wishes",
                    created_at=now,
                    updated_at=now,
                )
            )
            sess.commit()

        with TestClient(app) as client:
            pub_resp = client.post(
                "/api/social/linkedin/publish",
                json={
                    "card_draft_id": self.seed_a["draft_id"],
                    "media_asset_id": png_asset_id,
                    "caption": "Season's greetings to our friends and colleagues!",
                    "visibility": "public",
                    "confirm_publish": True,
                },
                headers=_csrf_headers(workspace_id="ws-alpha", user_id="owner-a"),
            )
            self.assertEqual(pub_resp.status_code, 201, pub_resp.text)
            job_id = pub_resp.json()["job"]["id"]
            post_id = pub_resp.json()["social_post"]["id"]

            # Execute job through AsyncJobRunner
            claimed = asyncio.run(app.state.job_runner.run_once())
            self.assertIsNotNone(claimed)
            assert claimed is not None
            self.assertEqual(claimed.job_id, job_id)

            # Verify official LinkedIn REST calls
            init_req = next(r for r in captured if "rest/images" in r["url"])
            self.assertEqual(
                json.loads(init_req["content"].decode("utf-8")),
                {"initializeUploadRequest": {"owner": "urn:li:person:member-42"}},
            )
            self.assertEqual(init_req["headers"]["linkedin-version"], self.li_config.api_version)
            self.assertEqual(init_req["headers"]["x-restli-protocol-version"], "2.0.0")

            put_req = next(r for r in captured if "mediaUpload/synthetic-slot-1" in r["url"])
            self.assertEqual(put_req["method"], "PUT")
            self.assertEqual(put_req["content"], png_bytes)

            post_req = next(r for r in captured if "rest/posts" in r["url"])
            post_body = json.loads(post_req["content"].decode("utf-8"))
            self.assertEqual(post_body["author"], "urn:li:person:member-42")
            self.assertEqual(post_body["visibility"], "PUBLIC")
            self.assertEqual(post_body["content"]["media"]["id"], "urn:li:image:synthetic-img-123")
            self.assertEqual(
                post_body["commentary"],
                "Season's greetings to our friends and colleagues!",
            )

            # Verify SocialPost updated and one Interaction linked to BOTH household members
            with open_workspace_session(self.engine, "ws-alpha") as sess:
                post_row = sess.scalars(select(SocialPost).where(SocialPost.id == post_id)).one()
                self.assertEqual(post_row.status, "published")
                self.assertEqual(post_row.external_post_id, "urn:li:share:7777777")

                inter = sess.scalars(
                    select(Interaction).where(Interaction.social_post_id == post_id)
                ).one()
                parts = list(
                    sess.scalars(
                        select(InteractionParticipant).where(
                            InteractionParticipant.interaction_id == inter.id
                        )
                    ).all()
                )
                part_pids = {pt.person_id for pt in parts}
                self.assertEqual(
                    part_pids,
                    {self.seed_a["person_id"], self.seed_a["person2_id"]},
                )
                for pid in part_pids:
                    p = sess.scalars(select(Person).where(Person.id == pid)).one()
                    self.assertIsNotNone(p.last_contacted_at)

    def test_linkedin_publish_failure_redacts_tokens_and_worker_stays_healthy(self) -> None:
        captured: list[dict[str, Any]] = []
        secret_tok = "li-secret-token-never-leak-777"
        app = self._build_app(captured_requests=captured, fail_post_with_secret=secret_tok)

        with open_workspace_session(self.engine, "ws-alpha") as sess:
            social_mod.store_linkedin_tokens(
                sess,
                social_mod.OAuthTokenBundle(
                    access_token=secret_tok,
                    refresh_token="li-synthetic-refresh-token-8888",
                    member_urn="urn:li:person:member-42",
                    member_name="Synthetic Member",
                ),
                key_ring=self.key_ring,
            )
            sess.commit()

        with TestClient(app) as client:
            pub_resp = client.post(
                "/api/social/linkedin/publish",
                json={
                    "card_draft_id": self.seed_a["draft_id"],
                    "caption": "Failing post test",
                    "visibility": "connections",
                    "confirm_publish": True,
                },
                headers=_csrf_headers(workspace_id="ws-alpha", user_id="owner-a"),
            )
            self.assertEqual(pub_resp.status_code, 201)
            job_id = pub_resp.json()["job"]["id"]
            post_id = pub_resp.json()["social_post"]["id"]

            # Execute failing job: must not raise out of runner
            asyncio.run(app.state.job_runner.run_once())

            with open_workspace_session(self.engine, "ws-alpha") as sess:
                post_row = sess.scalars(select(SocialPost).where(SocialPost.id == post_id)).one()
                bg_row = sess.scalars(select(BackgroundJob).where(BackgroundJob.id == job_id)).one()
                self.assertEqual(post_row.status, "failed")
                self.assertEqual(bg_row.status, "failed")
                self.assertNotIn(secret_tok, post_row.error)
                self.assertNotIn("li-synthetic-refresh-token-8888", post_row.error)
                self.assertNotIn(secret_tok, bg_row.error)
                self.assertIn("[REDACTED]", post_row.error)

            # Worker must NOT blind-retry the failed LinkedIn post and must still execute new jobs
            noop_run = asyncio.run(app.state.job_runner.run_once())
            self.assertIsNone(noop_run)
            post_attempts = [r for r in captured if "rest/posts" in r["url"]]
            self.assertEqual(len(post_attempts), 1)

            # Verify pluggable SocialAdapterRegistry accepts a v1.1 adapter cleanly
            class _BlueskyStubAdapter(social_mod.SocialPublisherAdapter):
                provider_id = "bluesky"

                def build_authorize_url(self, *, state: str, code_challenge: str, redirect_uri: str, scope: str | None = None) -> str:
                    return f"https://bsky.example/oauth?state={state}"

                async def exchange_code(self, *, code: str, code_verifier: str, redirect_uri: str) -> social_mod.OAuthTokenBundle:
                    return social_mod.OAuthTokenBundle(access_token="bsky-tok", member_urn="did:plc:demo")

                async def publish_post(self, *, token: social_mod.OAuthTokenBundle, caption: str, image_bytes: bytes | None = None, visibility: str = "connections", alt_text: str = "") -> social_mod.SocialPublishResult:
                    return social_mod.SocialPublishResult(provider_id="bluesky", external_post_id="at://demo/1")

                async def disconnect(self, *, token: social_mod.OAuthTokenBundle | None = None) -> None:
                    return None

            app.state.social_registry.register(_BlueskyStubAdapter())
            self.assertIn("bluesky", app.state.social_registry.list_providers())
            self.assertIn("linkedin", app.state.social_registry.list_providers())

    def test_png_api_sse_download_headers_share_assist_and_cross_workspace_isolation(self) -> None:
        captured: list[dict[str, Any]] = []
        app = self._build_app(captured_requests=captured)

        with TestClient(app) as client:
            # 1. Enqueue Card-to-PNG render
            enq = client.post(
                f"/api/card-drafts/{self.seed_a['draft_id']}/render-png",
                json={"size": "1200x630", "omit_private_footer": True},
                headers=_csrf_headers(workspace_id="ws-alpha"),
            )
            self.assertEqual(enq.status_code, 201, enq.text)
            job_id = enq.json()["job"]["id"]

            # Rendering PNG must NEVER auto-create LinkedIn social_posts (R-17)
            with open_workspace_session(self.engine, "ws-alpha") as sess:
                self.assertEqual(len(sess.scalars(select(SocialPost)).all()), 0)

            # Run the render job
            claimed = asyncio.run(app.state.job_runner.run_once())
            self.assertIsNotNone(claimed)

            # 2. Consume DB-polled SSE stream for redacted job progress
            sse_resp = client.get(
                f"/api/jobs/{job_id}/events",
                headers=_csrf_headers(workspace_id="ws-alpha"),
            )
            self.assertEqual(sse_resp.status_code, 200)
            self.assertIn("text/event-stream", sse_resp.headers["content-type"])
            data_lines = [
                line[len("data: ") :]
                for line in sse_resp.text.splitlines()
                if line.startswith("data: ")
            ]
            self.assertGreaterEqual(len(data_lines), 1)
            final_evt = json.loads(data_lines[-1])
            self.assertEqual(final_evt["status"], "succeeded")
            self.assertTrue(final_evt["terminal"])
            media_asset_id = final_evt["result"]["media_asset_id"]

            # 3. Download rendered PNG and check security headers
            dl_resp = client.get(
                f"/api/png-renders/{media_asset_id}",
                headers=_csrf_headers(workspace_id="ws-alpha"),
            )
            self.assertEqual(dl_resp.status_code, 200)
            self.assertEqual(dl_resp.headers["content-type"], "image/png")
            self.assertEqual(dl_resp.headers["x-content-type-options"], "nosniff")
            self.assertEqual(dl_resp.headers["content-security-policy"], "default-src 'none'")
            self.assertEqual(dl_resp.headers["cache-control"], "no-store")
            self.assertIn("attachment; filename=", dl_resp.headers["content-disposition"])
            with Image.open(io.BytesIO(dl_resp.content)) as im:
                self.assertEqual(im.format, "PNG")
                self.assertEqual(im.size, (1200, 630))

            # 4. Cross-workspace HTTP 404 isolation
            for method, path, body in (
                ("GET", f"/api/png-renders/{media_asset_id}", None),
                ("POST", f"/api/card-drafts/{self.seed_a['draft_id']}/render-png", {"size": "1200x630"}),
                ("GET", f"/api/card-drafts/{self.seed_a['draft_id']}/share-assist", None),
                (
                    "POST",
                    "/api/share-assist/log",
                    {
                        "card_draft_id": self.seed_a["draft_id"],
                        "platform": "facebook_personal",
                        "caption": "Cross-tenant attempt",
                    },
                ),
            ):
                if method == "GET":
                    resp = client.get(path, headers=_csrf_headers(workspace_id="ws-beta"))
                else:
                    resp = client.post(path, json=body, headers=_csrf_headers(workspace_id="ws-beta"))
                self.assertEqual(resp.status_code, 404, f"Expected 404 for {method} {path}: {resp.text}")

            # 5. Share Assist caption tailoring + unsafe URL neutralization
            sa_omit = client.get(
                f"/api/card-drafts/{self.seed_a['draft_id']}/share-assist",
                params={"omit_private_footer": "true"},
                headers=_csrf_headers(workspace_id="ws-alpha"),
            )
            self.assertEqual(sa_omit.status_code, 200, sa_omit.text)
            sa_data = sa_omit.json()
            for plat in ("facebook_personal", "linkedin_dm", "sms", "whatsapp"):
                self.assertIn(plat, sa_data["captions"])
                self.assertTrue(sa_data["captions"][plat].strip())
                self.assertNotIn("private.sender@example.com", sa_data["captions"][plat])
                self.assertNotIn("010-2233", sa_data["captions"][plat])

            # When omit_private_footer=false, private footer lines appear in full captions
            sa_full = client.get(
                f"/api/card-drafts/{self.seed_a['draft_id']}/share-assist",
                params={"omit_private_footer": "false"},
                headers=_csrf_headers(workspace_id="ws-alpha"),
            )
            self.assertEqual(sa_full.status_code, 200)
            self.assertIn("private.sender@example.com", sa_full.json()["captions"]["facebook_personal"])

            # Verify unsafe javascript: and data: URLs are neutralized while https: is kept
            alex_rec = next(
                r for r in sa_data["recipients"] if r["person_id"] == self.seed_a["person_id"]
            )
            safe_urls = [lk["url"] for lk in alex_rec["profile_links"] if lk["url"]]
            blocked_links = [lk for lk in alex_rec["profile_links"] if lk["blocked_unsafe"]]
            self.assertIn("https://www.linkedin.com/in/alex-rivera-synthetic", safe_urls)
            self.assertIn("https://example.org/alex-blog", safe_urls)
            self.assertTrue(all(u.startswith(("https://", "http://")) for u in safe_urls))
            self.assertGreaterEqual(len(blocked_links), 2)
            self.assertNotIn("javascript:", json.dumps(sa_data))

            # 6. Manual Share Assist interaction logging
            log_resp = client.post(
                "/api/share-assist/log",
                json={
                    "card_draft_id": self.seed_a["draft_id"],
                    "media_asset_id": media_asset_id,
                    "platform": "whatsapp",
                    "caption": sa_data["captions"]["whatsapp"],
                },
                headers=_csrf_headers(workspace_id="ws-alpha"),
            )
            self.assertEqual(log_resp.status_code, 201, log_resp.text)
            log_json = log_resp.json()
            self.assertEqual(log_json["social_post"]["status"], "share_assisted")
            logged_pids = {pt["person_id"] for pt in log_json["interaction"]["participants"]}
            self.assertEqual(
                logged_pids,
                {self.seed_a["person_id"], self.seed_a["person2_id"]},
            )

    def test_csrf_owner_role_and_explicit_confirm_guards(self) -> None:
        captured: list[dict[str, Any]] = []
        app = self._build_app(captured_requests=captured)

        with open_workspace_session(self.engine, "ws-alpha") as sess:
            social_mod.store_linkedin_tokens(
                sess,
                social_mod.OAuthTokenBundle(
                    access_token="li-tok-guard-test",
                    member_urn="urn:li:person:member-42",
                ),
                key_ring=self.key_ring,
            )
            sess.commit()

        with TestClient(app) as client:
            # Missing CSRF header on mutations -> HTTP 403
            no_csrf_headers = {"X-Test-Workspace": "ws-alpha", "X-Test-User": "owner-a"}
            for method, path, body in (
                ("POST", f"/api/card-drafts/{self.seed_a['draft_id']}/render-png", {"size": "1200x630"}),
                ("POST", "/api/share-assist/log", {"card_draft_id": self.seed_a["draft_id"], "platform": "sms", "caption": "Hi"}),
                ("POST", "/api/social/linkedin/connect", {}),
                ("DELETE", "/api/social/linkedin/disconnect", None),
                ("POST", "/api/social/linkedin/publish", {"card_draft_id": self.seed_a["draft_id"], "caption": "Hi", "confirm_publish": True}),
            ):
                if method == "DELETE":
                    resp = client.delete(path, headers=no_csrf_headers)
                else:
                    resp = client.post(path, json=body, headers=no_csrf_headers)
                self.assertEqual(resp.status_code, 403, f"Expected 403 CSRF refusal on {method} {path}")

            # Non-owner member role refused on LinkedIn connect/disconnect (owner-role hook seam)
            member_headers = _csrf_headers(workspace_id="ws-alpha", user_id="member-1", role="member")
            self.assertEqual(
                client.post("/api/social/linkedin/connect", json={}, headers=member_headers).status_code,
                403,
            )
            self.assertEqual(
                client.delete("/api/social/linkedin/disconnect", headers=member_headers).status_code,
                403,
            )

            # Explicit publish confirmation required (R-17)
            unconfirmed = client.post(
                "/api/social/linkedin/publish",
                json={
                    "card_draft_id": self.seed_a["draft_id"],
                    "caption": "Must not publish without explicit confirmation",
                    "confirm_publish": False,
                },
                headers=_csrf_headers(workspace_id="ws-alpha"),
            )
            self.assertEqual(unconfirmed.status_code, 422)

            # Whitespace-only LinkedIn caption is refused with HTTP 422
            blank_caption = client.post(
                "/api/social/linkedin/publish",
                json={
                    "card_draft_id": self.seed_a["draft_id"],
                    "caption": "   \t\n  ",
                    "confirm_publish": True,
                },
                headers=_csrf_headers(workspace_id="ws-alpha"),
            )
            self.assertEqual(blank_caption.status_code, 422)

            # Non-PNG media assets (e.g. .eml archive) are refused on LinkedIn publish and Share Assist log
            with open_workspace_session(self.engine, "ws-alpha") as sess:
                eml_asset_id = new_id()
                now = utc_now()
                sess.add(
                    MediaAsset(
                        id=eml_asset_id,
                        workspace_id="ws-alpha",
                        asset_kind="eml_archive",
                        blob_key=f"eml/{eml_asset_id}.eml",
                        content_type="message/rfc822",
                        byte_size=12,
                        sha256="2" * 64,
                        original_filename="archived.eml",
                        created_at=now,
                        updated_at=now,
                    )
                )
                sess.commit()

            bad_li_asset = client.post(
                "/api/social/linkedin/publish",
                json={
                    "card_draft_id": self.seed_a["draft_id"],
                    "media_asset_id": eml_asset_id,
                    "caption": "Should refuse non-PNG asset",
                    "confirm_publish": True,
                },
                headers=_csrf_headers(workspace_id="ws-alpha"),
            )
            self.assertEqual(bad_li_asset.status_code, 422)

            bad_sa_asset = client.post(
                "/api/share-assist/log",
                json={
                    "card_draft_id": self.seed_a["draft_id"],
                    "media_asset_id": eml_asset_id,
                    "platform": "sms",
                    "caption": "Should refuse non-PNG asset",
                },
                headers=_csrf_headers(workspace_id="ws-alpha"),
            )
            self.assertEqual(bad_sa_asset.status_code, 422)

    def test_linkedin_publish_timeout_marks_social_post_failed_not_queued(self) -> None:
        class _HangingLinkedInAdapter(social_mod.SocialPublisherAdapter):
            provider_id = social_mod.LINKEDIN_PROVIDER_ID

            def build_authorize_url(self, *, state: str, code_challenge: str, redirect_uri: str, scope: str | None = None) -> str:
                return "https://www.linkedin.com/oauth/v2/authorization"

            async def exchange_code(self, *, code: str, code_verifier: str, redirect_uri: str) -> social_mod.OAuthTokenBundle:
                return social_mod.OAuthTokenBundle(access_token="tok", member_urn="urn:li:person:hang")

            async def publish_post(
                self,
                *,
                token: social_mod.OAuthTokenBundle,
                caption: str,
                image_bytes: bytes | None = None,
                visibility: str = "connections",
                alt_text: str = "",
            ) -> social_mod.SocialPublishResult:
                await asyncio.sleep(10.0)
                return social_mod.SocialPublishResult(provider_id="linkedin", external_post_id="never")

            async def disconnect(self, *, token: social_mod.OAuthTokenBundle | None = None) -> None:
                return None

        registry = social_mod.SocialAdapterRegistry()
        registry.register(_HangingLinkedInAdapter())
        app = api_mod.create_app(
            engine=self.engine,
            data_dir=self.tmp_path / "data",
            media_store=self.media_store,
            auth_adapter=_HeaderWorkspaceAuthAdapter(default_ws=self.seed_a["workspace_id"]),
            start_embedded_worker=False,
            key_ring=self.key_ring,
            perennote_mode="solo",
            linkedin_config=self.li_config,
            social_registry=registry,
        )

        with open_workspace_session(self.engine, "ws-alpha") as sess:
            social_mod.store_linkedin_tokens(
                sess,
                social_mod.OAuthTokenBundle(
                    access_token="li-timeout-secret-token",
                    member_urn="urn:li:person:hang",
                ),
                key_ring=self.key_ring,
            )
            sess.commit()

        with TestClient(app) as client:
            resp = client.post(
                "/api/social/linkedin/publish",
                json={
                    "card_draft_id": self.seed_a["draft_id"],
                    "caption": "Timeout regression test",
                    "visibility": "connections",
                    "confirm_publish": True,
                    "timeout_seconds": 1,
                },
                headers=_csrf_headers(workspace_id="ws-alpha"),
            )
            self.assertEqual(resp.status_code, 201, resp.text)
            job_id = resp.json()["job"]["id"]
            post_id = resp.json()["social_post"]["id"]

            asyncio.run(app.state.job_runner.run_once())

            with open_workspace_session(self.engine, "ws-alpha") as sess:
                bg_row = sess.scalars(select(BackgroundJob).where(BackgroundJob.id == job_id)).one()
                post_row = sess.scalars(select(SocialPost).where(SocialPost.id == post_id)).one()
                self.assertEqual(bg_row.status, "timed_out")
                self.assertEqual(post_row.status, "failed")
                self.assertIn("timed out", post_row.error.lower())
                self.assertNotIn("li-timeout-secret-token", post_row.error)


# ---------------------------------------------------------------------------
# V-04: Playwright UI test for the accessible Social & Share Assist drawer
# ---------------------------------------------------------------------------


class TestSocialShareDrawerUI(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.engine = _upgrade_sqlite_db(self.tmp_path / "ui_social.db")
        self.media_store = ms_mod.LocalMediaStoreAdapter(self.tmp_path / "media")
        self.key_ring = _test_key_ring()
        self.seed = _seed_workspace_with_draft(
            self.engine,
            self.media_store,
            workspace_id="ws-ui-social",
            slug="ui-social",
            with_household=False,
        )
        # Pre-connect synthetic LinkedIn tokens so UI displays connected publish state
        with open_workspace_session(self.engine, self.seed["workspace_id"]) as sess:
            social_mod.store_linkedin_tokens(
                sess,
                social_mod.OAuthTokenBundle(
                    access_token="li-ui-access-token",
                    refresh_token="li-ui-refresh-token",
                    member_urn="urn:li:person:ui-member",
                    member_name="Synthetic UI Member",
                ),
                key_ring=self.key_ring,
            )
            sess.commit()

        self.captured_li: list[dict[str, Any]] = []
        self.li_config = social_mod.LinkedInOAuthConfig(
            client_id="li-ui-client",
            client_secret="li-ui-secret",
            redirect_uri="https://perennote.example.org/api/social/linkedin/callback",
        )
        self.app = api_mod.create_app(
            engine=self.engine,
            data_dir=self.tmp_path / "data",
            media_store=self.media_store,
            auth_adapter=auth_mod.LocalDevAuthAdapter(
                self.engine,
                mode="solo",
                default_workspace_id=self.seed["workspace_id"],
            ),
            start_embedded_worker=True,
            worker_lock_path=self.tmp_path / "worker.lock",
            static_dist_dir=DIST_DIR,
            key_ring=self.key_ring,
            perennote_mode="solo",
            linkedin_config=self.li_config,
            linkedin_http_transport=_make_mock_linkedin_transport(self.captured_li),
            sse_poll_interval=0.05,
        )

    def tearDown(self) -> None:
        self.engine.dispose()
        self._tmp.cleanup()

    def test_social_share_drawer_png_render_share_assist_and_linkedin_ui(self) -> None:
        from playwright.sync_api import sync_playwright

        self.assertTrue(
            (DIST_DIR / "index.html").is_file(),
            "Compiled frontend bundle perennote/static/dist/index.html is missing.",
        )

        with _LiveUvicornServer(self.app) as server:
            with sync_playwright() as pw:
                browser = _launch_playwright_chromium(pw)
                try:
                    page = browser.new_page(viewport={"width": 1280, "height": 900})
                    page.goto(server.base_url + "/", wait_until="networkidle")

                    # Open Composer and open the saved draft
                    page.click("#nav-composer")
                    page.wait_for_selector("#savedDraftsTable tbody tr")
                    page.click("#savedDraftsTable tbody tr:first-child button:has-text('Open')")

                    # Open Social & Share Assist drawer
                    page.click("#openSocialShareDrawerBtn")
                    drawer = page.locator("#socialShareDrawer")
                    drawer.wait_for(state="visible")
                    self.assertEqual(drawer.get_attribute("role"), "dialog")
                    self.assertEqual(drawer.get_attribute("aria-modal"), "true")

                    # 1. Default omit_private_footer=true
                    omit_cb = page.locator("#omitPrivateFooterCheckbox")
                    self.assertTrue(omit_cb.is_checked())

                    # Wait for Share Assist captions & profile links to load
                    page.wait_for_selector("#shareAssistProfileLinks")
                    caption_val = page.locator("#shareAssistCaptionTextarea").input_value()
                    self.assertNotIn("private.sender@example.com", caption_val)
                    self.assertNotIn("010-2233", caption_val)

                    # Verify safe https: link rendered with rel="noopener noreferrer" and unsafe javascript: neutralized
                    safe_link = page.locator("#shareAssistProfileLinks a[href*='alex-rivera-synthetic']")
                    self.assertEqual(safe_link.count(), 1)
                    self.assertEqual(safe_link.get_attribute("target"), "_blank")
                    self.assertIn("noopener", safe_link.get_attribute("rel") or "")
                    self.assertEqual(
                        page.locator("#socialShareDrawer a[href^='javascript:']").count(),
                        0,
                    )
                    self.assertIn(
                        "Blocked unsafe",
                        page.locator("#shareAssistProfileLinks").inner_text(),
                    )

                    # 2. Toggle PNG size to 1080x1080 and render via live SSE
                    page.select_option("#pngSizeSelect", "1080x1080")
                    page.click("#renderPngBtn")
                    page.wait_for_selector("#renderedPngPreviewImg", timeout=25000)
                    dims = page.evaluate(
                        """() => {
                            const img = document.getElementById('renderedPngPreviewImg');
                            return img ? [img.naturalWidth, img.naturalHeight] : [0, 0];
                        }"""
                    )
                    self.assertEqual(dims, [1080, 1080])

                    # 3. Switch Share Assist platform to LinkedIn DM and log manual share
                    page.click("#sharePlatformTab-linkedin_dm")
                    page.click("#logShareAssistBtn")
                    page.wait_for_selector("#shareAssistLogConfirmation", timeout=10000)
                    self.assertIn(
                        "Logged manual LinkedIn DM share",
                        page.locator("#shareAssistLogConfirmation").inner_text(),
                    )

                    # 4. LinkedIn official publish requires explicit confirmation checkbox;
                    # switching Share Assist platform tabs must not wipe confirmation state.
                    self.assertIn(
                        "Connected: Synthetic UI Member",
                        page.locator("#linkedinConnectionBadge").inner_text(),
                    )
                    pub_btn = page.locator("#publishLinkedInBtn")
                    self.assertTrue(pub_btn.is_disabled())
                    page.check("#linkedinConfirmCheckbox")
                    self.assertFalse(pub_btn.is_disabled())
                    page.click("#sharePlatformTab-sms")
                    self.assertTrue(page.locator("#linkedinConfirmCheckbox").is_checked())
                    self.assertTrue(page.locator("#shareAssistLogConfirmation").is_visible())
                    page.click("#publishLinkedInBtn")
                    page.wait_for_function(
                        """() => {
                            const el = document.getElementById('linkedinPublishStatusBox');
                            return el && el.textContent && el.textContent.includes('Published to LinkedIn');
                        }""",
                        timeout=15000,
                    )

                    # 5. Escape closes the accessible drawer, and switching to a fresh unsaved draft clears stale PNG
                    page.keyboard.press("Escape")
                    drawer.wait_for(state="hidden", timeout=5000)
                    page.click("#newAdHocDraftBtn")
                    page.click("#openSocialShareDrawerBtn")
                    drawer.wait_for(state="visible")
                    self.assertEqual(page.locator("#renderedPngPreviewImg").count(), 0)
                    page.keyboard.press("Escape")
                    drawer.wait_for(state="hidden", timeout=5000)
                finally:
                    browser.close()

        # Confirm both manual Share Assist and official LinkedIn publish logged timeline interactions
        with open_workspace_session(self.engine, self.seed["workspace_id"]) as sess:
            posts = list(sess.scalars(select(SocialPost)).all())
            statuses = {p.platform: p.status for p in posts}
            self.assertEqual(statuses.get("linkedin_dm"), "share_assisted")
            self.assertEqual(statuses.get("linkedin"), "published")
            interactions = list(sess.scalars(select(Interaction)).all())
            self.assertGreaterEqual(len(interactions), 2)


if __name__ == "__main__":
    unittest.main()
