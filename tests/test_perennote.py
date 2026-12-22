"""Comprehensive test suite for Perennote (DB, XLSX I/O, mailer, backup, WSGI API, and UI)."""

from __future__ import annotations

import email
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

REPO_DIR = Path(__file__).resolve().parent.parent
if str(REPO_DIR) not in sys.path:
    sys.path.insert(0, str(REPO_DIR))

from perennote import backup as backup_mod  # noqa: E402
from perennote import cli as cli_mod  # noqa: E402
from perennote import config as cfg_mod  # noqa: E402
from perennote import db as db_mod  # noqa: E402
from perennote import mailer  # noqa: E402
from perennote import wsgi as wsgi_mod  # noqa: E402
from perennote import xlsx_io  # noqa: E402

SAMPLE_PROFILE = {
    "from_name": "Alex Rivera",
    "from_email": "alex@example.org",
    "default_bcc_email": "alex.archive@example.org",
    "location": "Portland, Maine",
    "signature_name": "Alex",
    "signature_png": "assets/signature.png",
    "default_footer": "personal",
    "footers": {
        "personal": {
            "label": "Personal",
            "name": "Alex Rivera",
            "lines": [],
            "links": [
                {"label": "alex@example.org", "href": "mailto:alex@example.org", "underline": False},
                {"label": "example.org", "href": "https://example.org/", "underline": True},
            ],
        },
        "work": {
            "label": "Work",
            "name": "Alex Rivera",
            "lines": ["Director of Engineering", "North Harbor Labs"],
            "links": [
                {"label": "alex@example.org", "href": "mailto:alex@example.org", "underline": False},
            ],
        },
        "none": {
            "label": "None",
            "name": "",
            "lines": [],
            "links": [],
        },
    },
}

# Valid 1x1 transparent PNG
TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)


def make_temp_paths(tmp_root: Path, *, with_smtp: bool = True) -> cfg_mod.PerennotePaths:
    data_dir = tmp_root / "data"
    smtp_env = tmp_root / "smtp.env"
    if with_smtp:
        smtp_env.write_text("GMAIL_APP_PASSWORD=test-app-pass\n", encoding="utf-8")
        smtp_env.chmod(0o600)
    paths = cfg_mod.PerennotePaths.from_data_dir(data_dir, smtp_env_path=smtp_env)
    paths.ensure_dirs()
    (data_dir / "assets").mkdir(exist_ok=True)
    (data_dir / "assets" / "signature.png").write_bytes(TINY_PNG)
    paths.profile_path.write_text(json.dumps(SAMPLE_PROFILE), encoding="utf-8")
    db_mod.init_db(paths.db_path)
    return paths


def wsgi_call(
    app,
    method: str,
    path: str,
    *,
    query: str = "",
    body: bytes | dict | None = None,
    headers: dict[str, str] | None = None,
    extra_environ: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    if isinstance(body, dict):
        raw = json.dumps(body).encode("utf-8")
    elif body is None:
        raw = b""
    else:
        raw = body
    env = {
        "REQUEST_METHOD": method,
        "PATH_INFO": path,
        "QUERY_STRING": query,
        "CONTENT_LENGTH": str(len(raw)),
        "HTTP_HOST": "127.0.0.1:8855",
        "wsgi.input": io.BytesIO(raw),
        "wsgi.errors": io.StringIO(),
        "wsgi.version": (1, 0),
        "wsgi.url_scheme": "http",
        "wsgi.multithread": True,
        "wsgi.multiprocess": False,
        "wsgi.run_once": False,
    }
    if headers:
        for k, v in headers.items():
            env["HTTP_" + k.upper().replace("-", "_")] = v
    if extra_environ:
        env.update(extra_environ)
    captured: dict[str, object] = {}

    def start_response(status: str, resp_headers: list[tuple[str, str]]) -> None:
        captured["status"] = int(status.split(" ", 1)[0])
        captured["headers"] = {k.lower(): v for k, v in resp_headers}

    chunks = b"".join(app(env, start_response))
    return int(captured["status"]), captured["headers"], chunks  # type: ignore[return-value]


class TestDatabaseAndBackup(unittest.TestCase):
    def test_crud_and_sql_dump_restore_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            paths = make_temp_paths(Path(td))
            mode = stat.S_IMODE(paths.db_path.stat().st_mode)
            self.assertEqual(mode, 0o600)

            created = db_mod.create_contact(
                paths.db_path,
                {
                    "id": "PN0001",
                    "name": "Morgan Lee",
                    "wave": "A",
                    "circle": "Colleagues",
                    "email": "morgan@example.com",
                    "note_idea": "Personal · Catch up on robotics project",
                },
            )
            self.assertEqual(created["id"], "PN0001")
            self.assertEqual(created["salutation_name"], "Morgan")

            updated = db_mod.update_contact(
                paths.db_path,
                "PN0001",
                {"decision": "Draft", "email_verified": True, "approved_detail": "Great seeing you!"},
            )
            self.assertTrue(updated["email_verified"])
            self.assertEqual(updated["decision"], "Draft")

            dump_path = paths.snapshots_dir / "db-dump.sql"
            db_mod.dump_sql(paths.db_path, dump_path)
            self.assertTrue(dump_path.is_file())

            restored_db = Path(td) / "restored.db"
            db_mod.restore_from_sql(dump_path, restored_db)
            fetched = db_mod.get_contact(restored_db, "PN0001")
            self.assertIsNotNone(fetched)
            self.assertEqual(fetched["approved_detail"], "Great seeing you!")
            self.assertTrue(fetched["email_verified"])

    def test_backup_commits_snapshot_and_ignores_sqlite(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            paths = make_temp_paths(Path(td))
            (paths.data_dir / ".gitignore").write_text(
                "db/*.db\ndb/*.db-wal\ndb/*.db-shm\n.backup.lock\n.dispatch.lock\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "-C", str(paths.data_dir), "init", "-b", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(paths.data_dir), "config", "user.email", "test@example.org"], check=True)
            subprocess.run(["git", "-C", str(paths.data_dir), "config", "user.name", "Test User"], check=True)

            db_mod.create_contact(paths.db_path, {"id": "PN0002", "name": "Sam Patel", "wave": "A"})
            res = backup_mod.backup_data_repo(paths, push=False)
            self.assertTrue(res["ok"])
            self.assertTrue(res["committed"])
            self.assertFalse(res["pushed"])

            tracked = subprocess.run(
                ["git", "-C", str(paths.data_dir), "ls-files"],
                check=True,
                text=True,
                capture_output=True,
            ).stdout.splitlines()
            self.assertIn("snapshots/db-dump.sql", tracked)
            self.assertNotIn("db/perennote.db", tracked)


class TestXlsxIO(unittest.TestCase):
    def test_import_preserves_links_comments_and_exports(self) -> None:
        import openpyxl
        from openpyxl.comments import Comment

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            paths = make_temp_paths(root)
            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = "Contacts"
            headers = [
                "Contact", "Wave", "Circle", "History together", "Holiday note idea",
                "Email to verify", "Address source", "Dear…", "Decision",
                "Approved detail for card", "Private notes", "January conversation (private)",
                "Geography clue", "Affiliation in source", "Position in export", "Evidence",
                "Connected", "Latest sample", "Email record", "Profile", "ID", "Sent on", "Follow up",
            ]
            for col_idx, h in enumerate(headers, start=2):
                ws.cell(5, col_idx, h)

            row_vals = [
                "Jordan Kim", "A", "Research", "Met at 2024 workshop", "Specific · Ask about new lab",
                "jordan@example.edu", "Gmail", "Jordan", "Review",
                "", "Private note here", "Coffee in spring",
                "Boston, MA", "Harbor University", "Professor", "2 threads",
                "2024-03-10", "2025-11-01", "Open thread", "LinkedIn", "PN1001", "", "",
            ]
            for offset, val in enumerate(row_vals):
                ws.cell(6, 2 + offset, val)

            ws.cell(6, 6).comment = Comment("Alternate: mention the keynote talk.", "Author")
            ws.cell(6, 20).hyperlink = "https://mail.google.com/mail/u/0/#all/abc123"
            ws.cell(6, 21).hyperlink = "https://www.linkedin.com/in/jordankim"

            ws_dir = wb.create_sheet("Directory")
            dir_headers = [
                "Contact", "Status at import", "Organization", "Role at export",
                "Connected", "Messages (out/in)", "Endorsements", "LinkedIn", "Export email", "ID",
            ]
            for col_idx, h in enumerate(dir_headers, start=2):
                ws_dir.cell(5, col_idx, h)
            ws_dir.cell(6, 2, "Taylor Wu")
            ws_dir.cell(6, 3, "Directory only")
            ws_dir.cell(6, 4, "Coastal Systems")
            ws_dir.cell(6, 5, "VP Product")
            ws_dir.cell(6, 6, "2023-05-01")
            ws_dir.cell(6, 7, "1 / 1")
            ws_dir.cell(6, 9, "Profile").hyperlink = "https://www.linkedin.com/in/taylorwu"
            ws_dir.cell(6, 11, "PN9001")

            src_xlsx = root / "sample.xlsx"
            wb.save(str(src_xlsx))

            stats1 = xlsx_io.import_workbook(src_xlsx, paths.db_path)
            self.assertEqual(stats1["contacts_imported"], 1)
            self.assertEqual(stats1["directory_imported"], 1)
            self.assertEqual(stats1["links_preserved"], 2)
            self.assertEqual(stats1["comments_preserved"], 1)

            # Re-import without overwrite is idempotent
            stats2 = xlsx_io.import_workbook(src_xlsx, paths.db_path)
            self.assertEqual(stats2["contacts_imported"], 0)
            self.assertEqual(stats2["contacts_skipped"], 1)

            c = db_mod.get_contact(paths.db_path, "PN1001")
            self.assertIsNotNone(c)
            self.assertEqual(c["gmail_url"], "https://mail.google.com/mail/u/0/#all/abc123")
            self.assertEqual(c["linkedin_url"], "https://www.linkedin.com/in/jordankim")
            self.assertIn("keynote talk", c["note_idea_comment"])

            promoted = db_mod.promote_directory_entry(paths.db_path, "PN9001", wave="B")
            self.assertEqual(promoted["name"], "Taylor Wu")
            self.assertEqual(promoted["affiliation"], "Coastal Systems")

            out_xlsx = root / "out.xlsx"
            xlsx_io.export_workbook(paths.db_path, out_xlsx)
            wb_out = openpyxl.load_workbook(str(out_xlsx))
            self.assertIn("Contacts", wb_out.sheetnames)
            self.assertIn("Sent History", wb_out.sheetnames)
            self.assertGreaterEqual(wb_out["Contacts"].max_row, 3)


class TestMailerAndDispatcher(unittest.TestCase):
    def test_quoted_comma_recipient_and_generic_profile_render(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            paths = make_temp_paths(Path(td))
            profile = cfg_mod.load_profile(paths)
            tpl = mailer.get_template("holiday-classic", paths.templates_dir, location=profile["location"])
            note = mailer.normalize_note(
                {
                    "slug": "2026-12-holidays-doe",
                    "template": "holiday-classic",
                    "to": '"Doe, Jane" <jane@example.com>',
                    "subject": "Warm wishes",
                    "title": "Season’s Greetings",
                    "subtitle": "Portland, Maine · December 2026",
                    "salutation": "Dear Jane,",
                    "paragraphs": ["Wishing you a wonderful year ahead."],
                    "closing": "Warmly,",
                    "footer_style": "personal",
                }
            )
            msg = mailer.build_message(
                note,
                tpl,
                profile,
                to_addr=mailer.format_recipient_header(note["to"], "to"),
                from_email=profile["from_email"],
                from_name=profile["from_name"],
                signature_png=cfg_mod.resolve_signature_png(paths, profile),
                assets_dir=paths.assets_dir,
            )
            self.assertEqual(mailer.parse_email_list(msg["To"], "to"), ["jane@example.com"])
            raw = msg.as_string()
            self.assertIn("Alex Rivera", raw)
            self.assertIn("example.org", raw)
            self.assertIn('filename="signature.png"', raw)
            self.assertIn("cid:", raw)

    def test_dispatch_refreshes_date_updates_contact_and_recovers_stale_sending(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            paths = make_temp_paths(Path(td))
            profile = cfg_mod.load_profile(paths)
            db_mod.create_contact(
                paths.db_path,
                {"id": "PN7777", "name": "Casey Lin", "wave": "A", "email": "casey@example.com"},
            )
            tpl = mailer.get_template("holiday-classic", paths.templates_dir, location=profile["location"])
            note = mailer.normalize_note(
                {
                    "slug": "2026-12-holidays-casey",
                    "contact_id": "PN7777",
                    "template": "holiday-classic",
                    "to": "Casey Lin <casey@example.com>",
                    "subject": "Warm wishes",
                    "salutation": "Dear Casey,",
                    "paragraphs": ["Hello from Maine."],
                }
            )
            msg = mailer.build_message(
                note,
                tpl,
                profile,
                to_addr=note["to"],
                from_email=profile["from_email"],
                from_name=profile["from_name"],
                signature_png=cfg_mod.resolve_signature_png(paths, profile),
                assets_dir=paths.assets_dir,
            )
            # Freeze an old Date header on the queued message
            del msg["Date"]
            msg["Date"] = "Mon, 01 Jan 2024 00:00:00 +0000"

            t0 = datetime.now(tz=timezone.utc)
            send_at_iso = (t0 + timedelta(minutes=2)).isoformat()
            job = mailer.schedule_message(
                paths,
                msg,
                note=note,
                template_id=tpl["id"],
                from_email=profile["from_email"],
                from_name=profile["from_name"],
                to_addr=note["to"],
                bcc_addrs=["alex.archive@example.org"],
                send_at_iso=send_at_iso,
                is_test=False,
                now=t0,
            )
            # Scheduling marks contact as Scheduled
            self.assertEqual(db_mod.get_contact(paths.db_path, "PN7777")["decision"], "Scheduled")

            sent_payloads: list[bytes] = []

            def fake_smtp(message, from_email, pw, bcc_addrs=None):
                sent_payloads.append(message.as_bytes())

            with mock.patch.object(mailer, "send_via_gmail_smtp", side_effect=fake_smtp):
                results = mailer.dispatch_due_scheduled(paths, now=t0 + timedelta(minutes=5))

            self.assertEqual(len(results), 1)
            self.assertEqual(results[0]["status"], "sent")
            self.assertEqual(len(sent_payloads), 1)
            parsed_sent = email.message_from_bytes(sent_payloads[0])
            self.assertNotEqual(parsed_sent["Date"], "Mon, 01 Jan 2024 00:00:00 +0000")

            # Contact updated to Sent with today's date
            c_after = db_mod.get_contact(paths.db_path, "PN7777")
            self.assertEqual(c_after["decision"], "Sent")
            self.assertTrue(c_after["sent_on"].startswith("202"))

            # Stale sending job recovers to failed (no auto-retry)
            stale_job = mailer.schedule_message(
                paths,
                msg,
                note=note,
                template_id=tpl["id"],
                from_email=profile["from_email"],
                from_name=profile["from_name"],
                to_addr=note["to"],
                bcc_addrs=[],
                send_at_iso=send_at_iso,
                is_test=True,
                now=t0,
            )
            old_ts = (t0 - timedelta(minutes=30)).isoformat()
            db_mod.update_scheduled_job(paths.db_path, stale_job["id"], status="sending", sending_started_at=old_ts)
            with mock.patch.object(mailer, "send_via_gmail_smtp") as smtp_mock:
                res2 = mailer.dispatch_due_scheduled(paths, now=t0 + timedelta(minutes=5))
                smtp_mock.assert_not_called()
            self.assertEqual(res2[0]["status"], "failed")
            self.assertIn("interrupted while sending", res2[0]["error"].lower())


class TestWSGIApp(unittest.TestCase):
    def test_per_request_env_data_dir_and_api_regressions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            paths = make_temp_paths(Path(td))
            app = wsgi_mod.create_wsgi_app()  # No explicit state: must honor WSGI environ!
            req_env = {
                "PERENNOTE_DATA_DIR": str(paths.data_dir),
                "PERENNOTE_SMTP_ENV": str(paths.smtp_env_path),
            }
            hdrs = {"X-Requested-With": "perennote-app"}

            code, _, body = wsgi_call(app, "GET", "/api/config", extra_environ=req_env)
            self.assertEqual(code, 200)
            cfg = json.loads(body)
            self.assertEqual(cfg["from_email"], "alex@example.org")
            self.assertTrue(cfg["smtp_configured"])

            # CSRF enforcement on POST
            code, _, _ = wsgi_call(app, "POST", "/api/contacts", body={"name": "No CSRF"}, extra_environ=req_env)
            self.assertEqual(code, 403)

            # Create and query contact
            code, _, body = wsgi_call(
                app, "POST", "/api/contacts",
                body={"id": "PN2001", "name": "Dana Brooks", "wave": "A", "email": "dana@example.com"},
                headers=hdrs,
                extra_environ=req_env,
            )
            self.assertEqual(code, 200)
            self.assertEqual(json.loads(body)["contact"]["id"], "PN2001")

            # Preview tolerates intermediate invalid slug
            code, _, body = wsgi_call(
                app, "POST", "/api/preview",
                body={"slug": "bad slug!!", "template": "holiday-classic", "salutation": "Dear Dana,", "paragraphs": ["Hi!"]},
                headers=hdrs,
                extra_environ=req_env,
            )
            self.assertEqual(code, 200)
            self.assertIn("Dear Dana,", json.loads(body)["html"])

            # Save a draft, then verify failed 400 schedule does NOT overwrite it
            code, _, _ = wsgi_call(
                app, "POST", "/api/notes/2026-12-holidays-dana",
                body={"template": "holiday-classic", "to": "dana@example.com", "subject": "Original Subject", "paragraphs": ["Original"]},
                headers=hdrs,
                extra_environ=req_env,
            )
            self.assertEqual(code, 200)

            code, _, _ = wsgi_call(
                app, "POST", "/api/scheduled",
                body={
                    "mode": "live",
                    "send_at": "not-a-timestamp",
                    "save_draft": True,
                    "note": {"slug": "2026-12-holidays-dana", "template": "holiday-classic", "to": "dana@example.com", "subject": "Mutated Subject", "paragraphs": ["Mutated"]},
                },
                headers=hdrs,
                extra_environ=req_env,
            )
            self.assertEqual(code, 400)
            code, _, body = wsgi_call(app, "GET", "/api/notes/2026-12-holidays-dana", extra_environ=req_env)
            self.assertEqual(json.loads(body)["note"]["subject"], "Original Subject")

            # Schedule valid job, verify GET/POST /api/scheduled/<id> returns 404 (not delete!), empty-body cancel works
            future = (datetime.now(tz=timezone.utc) + timedelta(hours=2)).isoformat()
            code, _, body = wsgi_call(
                app, "POST", "/api/scheduled",
                body={
                    "mode": "live",
                    "send_at": future,
                    "save_draft": True,
                    "note": {"slug": "2026-12-holidays-dana", "contact_id": "PN2001", "template": "holiday-classic", "to": "dana@example.com", "subject": "Hi Dana", "paragraphs": ["Hello!"]},
                },
                headers=hdrs,
                extra_environ=req_env,
            )
            self.assertEqual(code, 200)
            jid = json.loads(body)["job"]["id"]

            code, _, _ = wsgi_call(app, "GET", f"/api/scheduled/{jid}", extra_environ=req_env)
            self.assertEqual(code, 404)
            code, _, _ = wsgi_call(app, "POST", f"/api/scheduled/{jid}", body={}, headers=hdrs, extra_environ=req_env)
            self.assertEqual(code, 404)

            code, _, body = wsgi_call(app, "POST", f"/api/scheduled/{jid}/cancel", body=b"", headers=hdrs, extra_environ=req_env)
            self.assertEqual(code, 200)
            self.assertEqual(json.loads(body)["job"]["status"], "cancelled")

            # Export .xlsx endpoint returns real workbook bytes
            code, resp_hdrs, body = wsgi_call(app, "GET", "/api/export.xlsx", extra_environ=req_env)
            self.assertEqual(code, 200)
            self.assertTrue(body.startswith(b"PK"))
            self.assertIn("spreadsheetml", resp_hdrs["content-type"])


class TestPlaywrightUI(unittest.TestCase):
    def test_browser_triage_compose_and_schedule(self) -> None:
        chromium = Path("/snap/bin/chromium")
        if not chromium.exists():
            self.skipTest("Chromium not installed at /snap/bin/chromium")
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest("playwright not installed")

        with tempfile.TemporaryDirectory() as td:
            paths = make_temp_paths(Path(td))
            db_mod.create_contact(
                paths.db_path,
                {
                    "id": "PN3001",
                    "name": "Elena Morris",
                    "wave": "A",
                    "circle": "Mentors",
                    "email": "elena@example.com",
                    "affiliation": "Harbor Lab",
                    "position": "Lead Scientist",
                    "history": "Worked together on coastal mapping.",
                    "note_idea": "Personal · Mention the autumn seminar.",
                    "note_idea_comment": "Alternate: ask how the new fellowship is going.",
                    "address_source": "Gmail",
                    "evidence": "3 threads",
                    "gmail_url": "https://mail.google.com/mail/u/0/#all/xyz",
                },
            )
            db_mod.create_contact(
                paths.db_path,
                {
                    "id": "PN3002",
                    "name": "Marcus Vance",
                    "wave": "B",
                    "circle": "Peers",
                    "email": "marcus@example.com",
                    "affiliation": "Beacon Energy",
                    "position": "CTO",
                },
            )
            httpd = cli_mod.create_dev_server("127.0.0.1", 0, paths)
            port = httpd.server_address[1]
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            console_errors: list[str] = []
            page_errors: list[str] = []
            try:
                with sync_playwright() as p:
                    browser = p.chromium.launch(headless=True, executable_path=str(chromium))
                    page = browser.new_page(viewport={"width": 1360, "height": 900})
                    page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
                    page.on("pageerror", lambda e: page_errors.append(str(e)))

                    page.goto(f"http://127.0.0.1:{port}/", wait_until="networkidle")
                    page.wait_for_selector("#cdName")
                    self.assertEqual(page.locator("#cdName").inner_text(), "Elena Morris")

                    # Instant live search filters immediately on client side
                    page.fill("#contactSearchInput", "Beacon")
                    self.assertEqual(page.locator(".queue-item").count(), 1)
                    self.assertEqual(page.locator("#cdName").inner_text(), "Marcus Vance")
                    page.click("#clearSearchBtn")
                    self.assertEqual(page.locator(".queue-item").count(), 2)
                    page.click('.queue-item[data-cid="PN3001"]')
                    page.wait_for_function("document.getElementById('cNameInput').value === 'Elena Morris'")

                    # Edit previously read-only fields: name, position, affiliation, history, note_idea, source, evidence
                    page.fill("#cNameInput", "Elena M. Morris")
                    page.fill("#cPositionInput", "Principal Investigator")
                    page.fill("#cAffiliationInput", "Oceanic Institute")
                    page.fill("#cHistoryInput", "Collaborated on 2024 coastal mapping grant.")
                    page.fill("#cNoteIdeaInput", "Personal · Mention the winter symposium.")
                    page.locator("#contactMetaDetails summary").click()
                    page.fill("#cAddressSourceInput", "Direct email")
                    page.fill("#cEvidenceInput", "5 threads")

                    # Copy updated suggested idea into Approved Detail and save
                    page.click("#copyIdeaBtn")
                    self.assertEqual(
                        page.locator("#cApprovedDetailInput").input_value(),
                        "Mention the winter symposium.",
                    )
                    page.click("#saveContactBtn")
                    page.wait_for_selector("#banner.show.ok")
                    self.assertEqual(page.locator("#cdName").inner_text(), "Elena M. Morris")
                    self.assertIn("Principal Investigator", page.locator("#cdMeta").inner_text())
                    self.assertIn("Oceanic Institute", page.locator("#cdMeta").inner_text())

                    # Verify DB persisted all edited fields
                    saved = db_mod.get_contact(paths.db_path, "PN3001")
                    self.assertEqual(saved["name"], "Elena M. Morris")
                    self.assertEqual(saved["position"], "Principal Investigator")
                    self.assertEqual(saved["affiliation"], "Oceanic Institute")
                    self.assertEqual(saved["history"], "Collaborated on 2024 coastal mapping grant.")
                    self.assertEqual(saved["address_source"], "Direct email")
                    self.assertEqual(saved["evidence"], "5 threads")

                    # Click Compose Card -> switches to Compose view with prefilled fields
                    page.click("#composeForContactBtn")
                    page.wait_for_selector("#composeView.active")
                    self.assertIn("elena@example.com", page.locator("#toInput").input_value())
                    self.assertEqual(page.locator("#salutationInput").input_value(), "Dear Elena,")
                    self.assertIn("Mention the winter symposium.", page.locator("#bodyInput").input_value())

                    # Schedule & cancel from UI
                    page.click("#scheduleBtn")
                    page.wait_for_selector("#scheduleDialog[open]")
                    page.click("#confirmScheduleBtn")
                    page.wait_for_selector("#scheduledPanel")
                    page.wait_for_selector("text=elena@example.com")

                    browser.close()
            finally:
                httpd.shutdown()
                httpd.server_close()

            self.assertEqual(console_errors, [])
            self.assertEqual(page_errors, [])


if __name__ == "__main__":
    unittest.main()
