"""Playwright end-to-end UI tests for the Perennote v1.0.0 React + TypeScript studio.

Serves the compiled Vite static bundle (perennote/static/dist/) directly from
FastAPI via uvicorn (zero Node.js runtime running) and verifies:
- Relative asset and API resolution at both / and /internal/perennote/ subpath mounts
- Inline editing of contacts, typed person_channels, and occasion_dates
- .xlsx export and import controls
- directory_entries search and promotion without polluting active contacts
- households management and Today/Upcoming lookahead + cadence filtering
- Keyboard shortcuts (/, Esc, Alt+Down, Alt+Up, Ctrl+S)
- Campaign and ad-hoc (campaign_item_id = NULL) card composition, disabled zero-backend LLM state
- Schedule/send/cancel workflow, stale_review_required warning, and interaction_participants timeline
- Sandboxed <iframe sandbox="" /> live preview with strict CSP blocking scripts and external fetches
- Sub-50 ms median client-side search latency over 2,000 deterministic synthetic contacts
"""

from __future__ import annotations

import os
import shutil
import socket
import statistics
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import httpx
import uvicorn
from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig
from fastapi import FastAPI
from openpyxl import Workbook
from sqlalchemy import Engine, select

from perennote import api as api_mod
from perennote import auth as auth_mod
from perennote import crypto as crypto_mod
from perennote import mail_transport as mt_mod
from perennote import media_store as ms_mod
from perennote.db_session import (
    create_db_engine,
    open_system_session,
    open_workspace_session,
)
from perennote.models import (
    CardDraft,
    DirectoryEntry,
    Interaction,
    OccasionDate,
    Person,
    PersonChannel,
    ScheduledJob,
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


def _seed_workspace(engine: Engine, *, workspace_id: str = "ws-ui-test") -> str:
    now = utc_now()
    with open_system_session(engine, reason="ui test workspace seed") as session:
        session.add(
            Workspace(
                id=workspace_id,
                name="Studio Test Workspace",
                slug="studio-test",
                from_name="Studio Sender",
                from_email="sender@example.com",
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
) -> str:
    cred_id = "cred-ui-smtp"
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
                label="Test SMTP",
                key_version=key_ver,
                ciphertext=env_json,
                created_at=now,
                updated_at=now,
            )
        )
        session.commit()
    return cred_id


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
            }
        )
        return {}


class _LiveUvicornServer:
    """Runs a FastAPI ASGI application on an ephemeral loopback port in a background thread."""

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
    """Launch headless Chromium using PERENNOTE_CHROMIUM_PATH, Playwright's bundle, or system Chromium."""
    env_path = (os.environ.get("PERENNOTE_CHROMIUM_PATH") or "").strip()
    if env_path and Path(env_path).exists():
        return playwright.chromium.launch(headless=True, executable_path=env_path)

    # Prefer Playwright's bundled Chromium if installed.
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


def _create_synthetic_import_xlsx(out_path: Path) -> Path:
    wb = Workbook()
    ws = wb.active
    ws.title = "People"
    ws.append(
        [
            "ID",
            "Contact",
            "Dear…",
            "Circle",
            "Email",
            "Affiliation",
            "Position",
            "History together",
        ]
    )
    ws.append(
        [
            "IMP001",
            "Nadia Sterling",
            "Nadia",
            "Imported",
            "nadia@example.invalid",
            "Northwind Research",
            "Director",
            "Met at synthetic workshop.",
        ]
    )
    ws_dir = wb.create_sheet("Directory")
    ws_dir.append(["Contact", "Organization", "Role at export", "Export email to check", "Profile"])
    ws_dir.append(
        [
            "Devon Mercer",
            "Summit Labs",
            "Staff Engineer",
            "devon@example.invalid",
            "https://www.linkedin.com/in/devon-mercer-example",
        ]
    )
    wb.save(out_path)
    return out_path


class TestStudioUI(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not (DIST_DIR / "index.html").is_file():
            raise unittest.SkipTest(
                f"Built frontend bundle missing at {DIST_DIR / 'index.html'}; "
                "run `npm --prefix frontend ci && npm --prefix frontend run build` first."
            )

    def _build_studio_app(
        self,
        base_dir: Path,
        *,
        sent_log: list[dict[str, Any]] | None = None,
    ) -> tuple[FastAPI, Engine, str]:
        engine = _upgrade_sqlite_db(base_dir / "studio.db")
        ws_id = _seed_workspace(engine)
        key_ring = crypto_mod.KeyRing(
            active_version="v1",
            keys={"v1": b"0123456789abcdef0123456789abcdef"},
        )
        _seed_smtp_credential(engine, ws_id, key_ring)
        media_store = ms_mod.LocalMediaStoreAdapter(base_dir / "media")
        records = sent_log if sent_log is not None else []
        mail_transport = mt_mod.SMTPMailTransportAdapter(
            media_store=media_store,
            key_ring=key_ring,
            connection_factory=lambda _target, _tls_mode, _ssl_ctx, _timeout: _FakeSMTPServer(
                records
            ),
        )
        auth_adapter = auth_mod.LocalDevAuthAdapter(
            engine,
            mode="solo",
            default_workspace_id=ws_id,
        )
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

    def test_fastapi_serves_compiled_bundle_at_root_and_subpath(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            app, engine, _ws_id = self._build_studio_app(Path(td))
            parent = FastAPI()
            parent.mount("/internal/perennote", app)
            try:
                with _LiveUvicornServer(app) as srv:
                    res = httpx.get(f"{srv.base_url}/")
                    self.assertEqual(res.status_code, 200)
                    self.assertIn("./assets/", res.text)
                    self.assertNotIn('src="/assets/', res.text)
                    cfg = httpx.get(f"{srv.base_url}/api/config")
                    self.assertEqual(cfg.status_code, 200)
                    self.assertEqual(cfg.json()["llm_backend_count"], 0)

                with _LiveUvicornServer(parent) as sub_srv:
                    sub_res = httpx.get(f"{sub_srv.base_url}/internal/perennote/")
                    self.assertEqual(sub_res.status_code, 200)
                    self.assertIn("./assets/", sub_res.text)
                    sub_cfg = httpx.get(f"{sub_srv.base_url}/internal/perennote/api/config")
                    self.assertEqual(sub_cfg.status_code, 200)
                    self.assertTrue(sub_cfg.json()["workspace_id"])
            finally:
                engine.dispose()

    def test_prm_workflows_composer_timeline_and_sandboxed_xss_preview(self) -> None:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest("playwright not installed")

        sent_log: list[dict[str, Any]] = []
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            app, engine, ws_id = self._build_studio_app(base, sent_log=sent_log)
            now = utc_now()
            upcoming_day = (now + timedelta(days=5)).date()

            # Seed deterministic synthetic PRM records (zero personal data)
            with open_workspace_session(engine, ws_id) as session:
                p_elena = Person(
                    id="p-elena",
                    workspace_id=ws_id,
                    name="Elena Morris",
                    salutation_name="Elena",
                    circle="Mentors",
                    position="Lead Scientist",
                    affiliation="Harbor Lab",
                    geography="Portland, ME",
                    history="Met at ocean symposium.",
                    keep_in_touch_days=30,
                    last_contacted_at=now - timedelta(days=65),
                    sort_order=1,
                    created_at=now,
                    updated_at=now,
                )
                p_marcus = Person(
                    id="p-marcus",
                    workspace_id=ws_id,
                    name="Marcus Vance",
                    salutation_name="Marcus",
                    circle="Peers",
                    position="CTO",
                    affiliation="Beacon Energy",
                    keep_in_touch_days=30,
                    last_contacted_at=now - timedelta(days=5),
                    sort_order=2,
                    created_at=now,
                    updated_at=now,
                )
                session.add_all([p_elena, p_marcus])
                session.flush()
                session.add_all(
                    [
                        PersonChannel(
                            id="ch-elena-1",
                            workspace_id=ws_id,
                            person_id="p-elena",
                            channel_type="email",
                            label="personal",
                            value="elena@example.com",
                            is_primary=True,
                            verified=True,
                            created_at=now,
                            updated_at=now,
                        ),
                        PersonChannel(
                            id="ch-marcus-1",
                            workspace_id=ws_id,
                            person_id="p-marcus",
                            channel_type="email",
                            label="work",
                            value="marcus@example.com",
                            is_primary=True,
                            verified=True,
                            created_at=now,
                            updated_at=now,
                        ),
                        OccasionDate(
                            id="occ-elena-bday",
                            workspace_id=ws_id,
                            person_id="p-elena",
                            occasion_type="birthday",
                            label="Elena Birthday",
                            raw_date=f"1982-{upcoming_day.month:02d}-{upcoming_day.day:02d}",
                            month=upcoming_day.month,
                            day=upcoming_day.day,
                            year=1982,
                            recurrence="annual",
                            created_at=now,
                            updated_at=now,
                        ),
                        DirectoryEntry(
                            id="dir-claire",
                            workspace_id=ws_id,
                            name="Claire Holloway",
                            organization="Cedar Analytics",
                            role_at_export="VP Research",
                            export_email="claire@example.invalid",
                            linkedin_url="https://www.linkedin.com/in/claire-holloway-example",
                            created_at=now,
                            updated_at=now,
                        ),
                        ScheduledJob(
                            id="job-stale-1",
                            workspace_id=ws_id,
                            person_id="p-marcus",
                            slug="marcus-stale",
                            status="stale_review_required",
                            send_at=now - timedelta(hours=2),
                            template="holiday-classic",
                            from_email="sender@example.com",
                            from_name="Studio Sender",
                            to_addr="marcus@example.com",
                            bcc_json="[]",
                            subject="Stale delivery check",
                            error="Timed out while sending; verify Sent folder manually.",
                            created_at=now,
                            updated_at=now,
                        ),
                    ]
                )
                session.commit()

            import_xlsx_path = _create_synthetic_import_xlsx(base / "import-fixture.xlsx")
            parent_app = FastAPI()
            parent_app.mount("/internal/perennote", app)

            console_errors: list[str] = []
            page_errors: list[str] = []

            try:
                with _LiveUvicornServer(parent_app) as srv:
                    with sync_playwright() as p:
                        try:
                            browser = _launch_chromium(p)
                        except FileNotFoundError as exc:
                            self.skipTest(str(exc))

                        context = browser.new_context(
                            viewport={"width": 1380, "height": 920},
                            accept_downloads=True,
                        )
                        page = context.new_page()
                        page.on(
                            "console",
                            lambda m: console_errors.append(m.text) if m.type == "error" else None,
                        )
                        page.on("pageerror", lambda e: page_errors.append(str(e)))

                        # Load app under Apache-style /internal/perennote/ subpath
                        page.goto(f"{srv.base_url}/internal/perennote/", wait_until="networkidle")
                        page.wait_for_selector("#selectedPersonHeading")
                        self.assertEqual(
                            page.locator("#selectedPersonHeading").inner_text(), "Elena Morris"
                        )
                        # Directory entry Claire must NOT pollute active people list
                        self.assertEqual(
                            page.locator("#peopleSearchCount").get_attribute("data-total-count"),
                            "2",
                        )

                        # Keyboard shortcuts: /, Esc, Alt+ArrowDown, Alt+ArrowUp
                        page.keyboard.press("/")
                        self.assertEqual(
                            page.evaluate("document.activeElement && document.activeElement.id"),
                            "peopleSearchInput",
                        )
                        page.keyboard.type("Beacon")
                        page.wait_for_function(
                            "document.getElementById('peopleSearchCount')?.getAttribute('data-filtered-count') === '1'"
                        )
                        self.assertEqual(
                            page.locator("#selectedPersonHeading").inner_text(), "Marcus Vance"
                        )
                        page.keyboard.press("Escape")
                        page.wait_for_function(
                            "document.getElementById('peopleSearchCount')?.getAttribute('data-filtered-count') === '2'"
                        )
                        page.click('[data-person-id="p-elena"]')
                        page.keyboard.press("Alt+ArrowDown")
                        self.assertEqual(
                            page.locator("#selectedPersonHeading").inner_text(), "Marcus Vance"
                        )
                        page.keyboard.press("Alt+ArrowUp")
                        self.assertEqual(
                            page.locator("#selectedPersonHeading").inner_text(), "Elena Morris"
                        )

                        # Inline contact editing + Ctrl+S save
                        page.fill("#personNameInput", "Elena M. Morris")
                        page.fill("#personPositionInput", "Principal Investigator")
                        page.fill("#personAffiliationInput", "Oceanic Institute")
                        page.fill("#personPrivateNotesInput", "Prefers concise updates.")
                        page.keyboard.press("Control+s")
                        page.wait_for_selector("#statusBanner.ok")
                        self.assertEqual(
                            page.locator("#selectedPersonHeading").inner_text(), "Elena M. Morris"
                        )

                        # Add typed person_channel and edit it inline
                        page.select_option("#newChannelType", "linkedin")
                        page.fill("#newChannelLabel", "profile")
                        page.fill("#newChannelValue", "https://www.linkedin.com/in/elena-example")
                        page.click("#addChannelSubmitBtn")
                        page.wait_for_selector("text=https://www.linkedin.com/in/elena-example")
                        linkedin_row = page.locator("tr", has_text="https://www.linkedin.com/in/elena-example")
                        linkedin_row.get_by_role("button", name="Edit").click()
                        page.fill(
                            "#editChannelValueInput",
                            "https://www.linkedin.com/in/elena-morris-updated",
                        )
                        page.click("#saveChannelEditBtn")
                        page.wait_for_selector(
                            "text=https://www.linkedin.com/in/elena-morris-updated"
                        )

                        # Add an occasion_date via the UI form and verify it appears in Today & Upcoming
                        anniv_day = (now + timedelta(days=7)).date()
                        page.select_option("#newOccasionType", "anniversary")
                        page.fill("#newOccasionLabel", "Lab Founding Anniversary")
                        page.fill(
                            "#newOccasionDate",
                            f"2018-{anniv_day.month:02d}-{anniv_day.day:02d}",
                        )
                        page.click("#addOccasionSubmitBtn")
                        page.wait_for_selector("text=Lab Founding Anniversary")

                        # .xlsx export and import controls
                        with page.expect_response("**/api/xlsx/export") as resp_info:
                            page.click("#exportXlsxBtn")
                        export_resp = resp_info.value
                        self.assertEqual(export_resp.status, 200)
                        self.assertIn(
                            "spreadsheetml",
                            export_resp.headers.get("content-type", ""),
                        )
                        self.assertTrue(export_resp.body().startswith(b"PK\x03\x04"))

                        page.set_input_files(
                            "#xlsxImportInput",
                            {
                                "name": "import-fixture.xlsx",
                                "mimeType": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                                "buffer": import_xlsx_path.read_bytes(),
                            },
                        )
                        page.wait_for_function(
                            "Number(document.getElementById('peopleSearchCount')?.getAttribute('data-total-count')) >= 3"
                        )

                        # Directory search and promote workflow
                        page.click("#nav-directory")
                        page.wait_for_selector("#directoryTable")
                        page.fill("#directorySearchInput", "Claire")
                        page.wait_for_selector('[data-promote-id="dir-claire"]')
                        email_link = page.locator('[data-directory-id="dir-claire"] a[href="mailto:claire@example.invalid"]')
                        self.assertEqual(email_link.count(), 1)
                        linkedin_link = page.locator(
                            '[data-directory-id="dir-claire"] a[href="https://www.linkedin.com/in/claire-holloway-example"]'
                        )
                        self.assertEqual(linkedin_link.count(), 1)
                        self.assertEqual(linkedin_link.get_attribute("target"), "_blank")
                        self.assertEqual(linkedin_link.get_attribute("rel"), "noopener noreferrer")
                        page.click('[data-promote-id="dir-claire"]')
                        page.wait_for_selector("#promoteDialogTitle")
                        page.fill("#promoPrivateNotes", "Met at research symposium.")
                        page.click("#confirmPromoteNewBtn")
                        page.wait_for_selector("#statusBanner.ok")
                        page.wait_for_selector('[data-directory-id="dir-claire"] >> text=Promoted')

                        # Households management
                        page.click("#nav-households")
                        page.fill("#householdNameInput", "The Morris-Vance Household")
                        page.fill("#householdSalutationInput", "Elena & Marcus")
                        page.click("#saveHouseholdBtn")
                        page.wait_for_selector("text=The Morris-Vance Household")

                        # Today & Upcoming lookahead + cadence filtering
                        page.click("#nav-today")
                        page.wait_for_selector("#upcomingOccasionsTable")
                        upcoming_text = page.locator("#upcomingOccasionsTable").inner_text()
                        self.assertIn("Elena Birthday", upcoming_text)
                        self.assertIn("Lab Founding Anniversary", upcoming_text)
                        overdue_text = page.locator("#overdueContactsTable").inner_text()
                        self.assertIn("Elena M. Morris", overdue_text)
                        self.assertNotIn("Marcus Vance", overdue_text)

                        # Narrow lookahead to 2 days -> birthday 5 days out disappears
                        page.fill("#lookaheadDaysInput", "2")
                        page.wait_for_function(
                            "document.getElementById('statUpcomingCount')?.textContent?.trim() === '0'"
                        )
                        page.fill("#lookaheadDaysInput", "30")
                        page.wait_for_function(
                            "Number(document.getElementById('statUpcomingCount')?.textContent?.trim()) >= 1"
                        )

                        # Campaigns creation & campaign item composition
                        page.click("#nav-campaigns")
                        page.click("#newCampaignToggleBtn")
                        page.fill("#newCampaignName", "2026 Winter Notes")
                        page.click("#createCampaignSubmitBtn")
                        page.wait_for_selector("text=2026 Winter Notes")
                        page.select_option("#campItemTargetSelect", "p-elena")
                        page.fill("#campItemIdea", "Congratulate on Oceanic Institute grant")
                        page.click("#addCampaignItemBtn")
                        page.wait_for_selector("#campaignItemsTable >> text=Elena M. Morris")

                        # Launch Composer directly from campaign item and save a campaign-linked draft
                        page.locator("#campaignItemsTable tr", has_text="Elena M. Morris").get_by_role(
                            "button", name="Compose Card"
                        ).click()
                        page.wait_for_selector("#staleReviewWarning")
                        self.assertIn(
                            "stale_review_required",
                            page.locator("#staleReviewWarning").inner_text(),
                        )
                        self.assertTrue(page.locator("#llmGenerateDisabledBtn").is_disabled())
                        self.assertTrue(page.locator("#draftTargetIdSelect").is_disabled())
                        page.fill("#draftSubjectInput", "Winter Grant Congratulations")
                        page.click("#saveDraftBtn")
                        page.wait_for_selector("#savedDraftsTable >> text=Winter Grant Congratulations")
                        page.click("#llmGoToSettingsBtn")
                        page.wait_for_selector("#settingsView")

                        # Return to Composer for ad-hoc draft (campaign_item_id = NULL) + sandboxed preview XSS check
                        page.click("#nav-composer")
                        page.click("#newAdHocDraftBtn")
                        page.select_option("#draftTargetKindSelect", "person")
                        page.select_option("#draftTargetIdSelect", "p-elena")
                        page.fill("#draftToAddrsInput", "elena@example.com")
                        page.fill("#draftSubjectInput", "Autumn Catch-up Card")
                        page.fill("#draftTitleInput", "Autumn Greetings")
                        page.fill("#draftSalutationInput", "Dear Elena,")
                        xss_payload = (
                            "Great catching up!<script>window.top.__xss_ran=true;window.__xss_ran=true;</script>"
                        )
                        page.fill("#draftBodyInput", xss_payload)
                        page.click("#saveDraftBtn")
                        page.wait_for_selector("#savedDraftsTable >> text=Autumn Catch-up Card")

                        # Verify <iframe sandbox="" /> + strict CSP + desktop/mobile/plain toggles
                        iframe_el = page.locator("#cardPreviewIframe")
                        iframe_el.wait_for()
                        self.assertEqual(iframe_el.get_attribute("sandbox"), "")
                        srcdoc = iframe_el.get_attribute("srcdoc") or ""
                        self.assertIn(
                            "default-src 'none'; img-src data:; style-src 'unsafe-inline';",
                            srcdoc,
                        )
                        self.assertIn("604px", iframe_el.get_attribute("style") or "")

                        page.click("#previewMobileBtn")
                        self.assertIn("390px", iframe_el.get_attribute("style") or "")

                        page.click("#previewPlainBtn")
                        page.wait_for_function(
                            "document.getElementById('plainTextPreview')?.textContent?.includes('Dear Elena,')"
                        )
                        self.assertIn(
                            "Dear Elena,",
                            page.locator("#plainTextPreview").inner_text(),
                        )
                        page.click("#previewDesktopBtn")
                        self.assertIsNone(page.evaluate("window.__xss_ran"))

                        # Schedule + cancel dialog
                        page.click("#openScheduleDialogBtn")
                        page.wait_for_selector("#scheduleSendDialog")
                        page.click("#confirmDeliveryBtn")
                        page.wait_for_selector("#scheduledJobsTable >> text=Autumn Catch-up Card")
                        page.locator("#scheduledJobsTable .cancel-scheduled-btn").first.click()
                        page.wait_for_selector("#scheduledJobsTable >> text=cancelled")

                        # Send live card (hits FakeSMTPServer and records interaction)
                        page.click("#openSendDialogBtn")
                        page.wait_for_selector("#scheduleSendDialog")
                        with page.expect_response("**/api/send") as send_resp_info:
                            page.click("#confirmDeliveryBtn")
                        self.assertEqual(send_resp_info.value.status, 200)
                        page.wait_for_selector("#statusBanner.ok >> text=Sent card")
                        self.assertEqual(len(sent_log), 1)
                        self.assertEqual(sent_log[0]["subject"], "Autumn Catch-up Card")

                        # Timeline view: verify sent card interaction + log manual coffee touchpoint
                        page.click("#nav-timeline")
                        page.wait_for_selector("#interactionTimelineList")
                        self.assertIn(
                            "Autumn Catch-up Card",
                            page.locator("#interactionTimelineList").inner_text(),
                        )
                        page.select_option("#interactionTargetKind", "person")
                        page.select_option("#interactionTargetSelect", "p-marcus")
                        page.select_option("#interactionTypeSelect", "coffee")
                        page.fill("#interactionSubjectInput", "Morning espresso catch-up")
                        page.fill("#interactionSummaryInput", "Reviewed Q4 project roadmap.")
                        page.click("#logInteractionSubmitBtn")
                        page.wait_for_selector(
                            "#interactionTimelineList >> text=Morning espresso catch-up"
                        )

                        browser.close()

                # Verify persistence in SQLite
                with open_workspace_session(engine, ws_id) as session:
                    elena = session.scalars(select(Person).where(Person.id == "p-elena")).one()
                    self.assertEqual(elena.name, "Elena M. Morris")
                    self.assertEqual(elena.position, "Principal Investigator")
                    self.assertEqual(elena.affiliation, "Oceanic Institute")
                    ad_hoc_drafts = list(
                        session.scalars(
                            select(CardDraft).where(CardDraft.campaign_item_id.is_(None))
                        ).all()
                    )
                    campaign_drafts = list(
                        session.scalars(
                            select(CardDraft).where(CardDraft.campaign_item_id.is_not(None))
                        ).all()
                    )
                    self.assertGreaterEqual(len(ad_hoc_drafts), 1)
                    self.assertGreaterEqual(len(campaign_drafts), 1)
                    interactions = list(session.scalars(select(Interaction)).all())
                    types = {i.interaction_type for i in interactions}
                    self.assertIn("email", types)
                    self.assertIn("coffee", types)

                self.assertEqual(console_errors, [])
                self.assertEqual(page_errors, [])
            finally:
                engine.dispose()

    def test_sandboxed_preview_blocks_injected_script_and_external_image_fetch(self) -> None:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest("playwright not installed")

        import json as _json

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            app, engine, _ws_id = self._build_studio_app(base)
            server_exfil_hits: list[str] = []

            @app.get("/api/xss-exfil-probe")
            def _xss_probe() -> dict[str, bool]:
                server_exfil_hits.append("/api/xss-exfil-probe")
                return {"hit": True}

            security_console_messages: list[str] = []
            page_errors: list[str] = []

            try:
                with _LiveUvicornServer(app) as srv:
                    with sync_playwright() as p:
                        try:
                            browser = _launch_chromium(p)
                        except FileNotFoundError as exc:
                            self.skipTest(str(exc))

                        page = browser.new_page(viewport={"width": 1380, "height": 900})
                        page.on("console", lambda m: security_console_messages.append(m.text))
                        page.on("pageerror", lambda e: page_errors.append(str(e)))

                        page.goto(f"{srv.base_url}/", wait_until="networkidle")
                        page.click("#nav-composer")
                        page.wait_for_selector("#cardPreviewIframe")

                        exfil_url = f"{srv.base_url}/api/xss-exfil-probe"
                        page.route(
                            "**/api/preview",
                            lambda route: route.fulfill(
                                status=200,
                                content_type="application/json",
                                body=_json.dumps(
                                    {
                                        "html": (
                                            "<!doctype html><html><head></head><body>"
                                            "<p>Defense-in-depth preview test</p>"
                                            "<script>window.top.__xss_executed = true;</script>"
                                            f'<img src="{exfil_url}" />'
                                            "</body></html>"
                                        ),
                                        "text": "Defense-in-depth preview test",
                                    }
                                ),
                            ),
                        )
                        page.fill("#draftTitleInput", "Trigger raw HTML preview")
                        page.wait_for_timeout(500)

                        iframe = page.locator("#cardPreviewIframe")
                        self.assertEqual(iframe.get_attribute("sandbox"), "")
                        self.assertIn(
                            "default-src 'none'; img-src data:; style-src 'unsafe-inline';",
                            iframe.get_attribute("srcdoc") or "",
                        )
                        self.assertIsNone(page.evaluate("window.__xss_executed"))
                        self.assertEqual(server_exfil_hits, [])
                        joined_console = "\n".join(security_console_messages)
                        self.assertIn("Blocked script execution", joined_console)
                        self.assertIn("Content Security Policy", joined_console)
                        self.assertEqual(page_errors, [])
                        browser.close()
            finally:
                engine.dispose()

    def test_search_latency_under_50ms_across_2000_synthetic_contacts(self) -> None:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest("playwright not installed")

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            app, engine, ws_id = self._build_studio_app(base)
            now = utc_now()

            circles = ("Friends", "Mentors", "Colleagues", "Alumni", "Neighbors")
            orgs = (
                "Northstar Labs",
                "Harbor Bio",
                "Cinder Works",
                "Meadow Systems",
                "Quartz Studio",
                "Veridian Grid",
            )
            roles = ("Engineer", "Researcher", "Designer", "Advisor", "Director")

            # Seed 2,000 deterministic synthetic contacts with zero personal data
            regions = (
                "Northbay",
                "Westbrook",
                "Pinecrest",
                "Oakridge",
                "Clearwater",
                "Stonebridge",
                "Riverbend",
                "Hilltop",
                "Sunvale",
                "Lakeview",
            )
            blobs: list[str] = []
            with open_workspace_session(engine, ws_id) as session:
                people_rows: list[Person] = []
                channel_rows: list[PersonChannel] = []
                for idx in range(2000):
                    pid = f"synth-{idx:04d}"
                    org = orgs[idx % len(orgs)]
                    role = roles[idx % len(roles)]
                    circle = circles[idx % len(circles)]
                    region = regions[idx % len(regions)]
                    email = f"synth{idx:04d}@example.invalid"
                    name = f"Synthetic Contact {idx:04d}"
                    history = f"Synthetic collaboration cohort {idx // 100}."
                    blobs.append(
                        f"{name} Contact{idx:04d} {org} {role} {circle} {region} {email} {history}".lower()
                    )
                    people_rows.append(
                        Person(
                            id=pid,
                            workspace_id=ws_id,
                            name=name,
                            salutation_name=f"Contact{idx:04d}",
                            circle=circle,
                            position=role,
                            affiliation=org,
                            geography=region,
                            history=history,
                            sort_order=idx,
                            created_at=now,
                            updated_at=now,
                        )
                    )
                    channel_rows.append(
                        PersonChannel(
                            id=f"ch-{idx:04d}",
                            workspace_id=ws_id,
                            person_id=pid,
                            channel_type="email",
                            label="primary",
                            value=email,
                            is_primary=True,
                            verified=False,
                            created_at=now,
                            updated_at=now,
                        )
                    )
                session.add_all(people_rows)
                session.flush()
                session.add_all(channel_rows)
                session.commit()

            console_errors: list[str] = []
            page_errors: list[str] = []

            try:
                with _LiveUvicornServer(app) as srv:
                    with sync_playwright() as p:
                        try:
                            browser = _launch_chromium(p)
                        except FileNotFoundError as exc:
                            self.skipTest(str(exc))

                        page = browser.new_page(viewport={"width": 1380, "height": 900})
                        page.on(
                            "console",
                            lambda m: console_errors.append(m.text) if m.type == "error" else None,
                        )
                        page.on("pageerror", lambda e: page_errors.append(str(e)))

                        page.goto(f"{srv.base_url}/", wait_until="networkidle")
                        page.wait_for_function(
                            "document.getElementById('peopleSearchCount')?.getAttribute('data-total-count') === '2000'"
                        )

                        # Verify windowed/virtualized rendering mounts far fewer than 2,000 DOM rows
                        rendered_rows = page.locator(".person-row").count()
                        self.assertGreater(rendered_rows, 0)
                        self.assertLess(rendered_rows, 80)

                        # Warm-up filter once so JIT caches stabilize, then measure 15 distinct queries
                        raw_queries = [
                            "1999",
                            "Northstar",
                            "Harbor Advisor",
                            "synth0420",
                            "Mentors",
                            "Oakridge",
                            "Quartz Director",
                            "Pinecrest Engineer",
                            "0007",
                            "Veridian",
                            "Designer",
                            "1500",
                            "Cinder",
                            "no-such-contact-xyz",
                            "0888",
                        ]
                        queries = [
                            (
                                q,
                                sum(
                                    1
                                    for b in blobs
                                    if all(tok in b for tok in q.lower().split())
                                ),
                            )
                            for q in raw_queries
                        ]

                        # Warm-up pass
                        page.fill("#peopleSearchInput", "Northstar")
                        page.fill("#peopleSearchInput", "")

                        timings_ms: list[float] = page.evaluate(
                            """async (queries) => {
                                const input = document.getElementById('peopleSearchInput');
                                const countEl = document.getElementById('peopleSearchCount');
                                const nativeSetter = Object.getOwnPropertyDescriptor(
                                    window.HTMLInputElement.prototype,
                                    'value'
                                ).set;
                                const results = [];
                                for (const [q, expectedCount] of queries) {
                                    const t0 = performance.now();
                                    nativeSetter.call(input, q);
                                    input.dispatchEvent(new Event('input', { bubbles: true }));
                                    await new Promise((resolve) => requestAnimationFrame(() => resolve()));
                                    const elapsed = performance.now() - t0;
                                    const observed = Number(countEl.getAttribute('data-filtered-count'));
                                    if (observed !== expectedCount) {
                                        throw new Error(`Query "${q}": expected ${expectedCount}, got ${observed}`);
                                    }
                                    results.push(elapsed);
                                }
                                return results;
                            }""",
                            queries,
                        )

                        median_ms = statistics.median(timings_ms)
                        p95_ms = sorted(timings_ms)[int(0.95 * (len(timings_ms) - 1))]
                        print(
                            f"\n[perf] 2,000-contact studio search: median={median_ms:.2f} ms, "
                            f"p95={p95_ms:.2f} ms, samples={[round(x, 2) for x in timings_ms]}",
                            flush=True,
                        )
                        self.assertLess(
                            median_ms,
                            50.0,
                            f"Median search latency {median_ms:.2f} ms exceeded 50 ms budget.",
                        )

                        # Verify launching Composer for contact #1999 preserves selection beyond 300-row slice
                        page.fill("#peopleSearchInput", "1999")
                        page.wait_for_function(
                            "document.getElementById('peopleSearchCount')?.getAttribute('data-filtered-count') === '1'"
                        )
                        page.click("#composeForSelectedPersonBtn")
                        page.wait_for_selector("#draftTargetIdSelect")
                        self.assertEqual(
                            page.locator("#draftTargetIdSelect").input_value(),
                            "synth-1999",
                        )

                        browser.close()

                self.assertEqual(console_errors, [])
                self.assertEqual(page_errors, [])
            finally:
                engine.dispose()


if __name__ == "__main__":
    unittest.main()
