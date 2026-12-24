"""Unit and cross-adapter integration tests for Milestone 1b.

Covers:
- LocalMediaStoreAdapter (workspace isolation, traversal/symlink refusal,
  atomic 0600 .eml permissions, rollback-safe vs. committed orphan-blob deletion)
- SMTPMailTransportAdapter (AAD-bound credential decryption, transplanted-row
  rejection, TLS enforcement, SSRF/IP-pinning hook seam, all six mailer.py
  invariants including Bcc stripping and stale_review_required, raw and base64
  credential redaction)
- Lossless v1.0.0 .xlsx round-trip (People, Directory, Sent History, multiple
  typed person_channels and occasion_dates, hyperlinks, openpyxl comments,
  legacy Contacts/alias import, idempotency, and Cross-IPD prototype migration
  -> .xlsx export -> fresh-workspace re-import)
- Solo backup pruning and security (online backup without live-DB mutation,
  background_jobs/generation_jobs pruning with intact DDL, default media/ and
  *.key exclusion + opt-in include_media=True, fail-closed plaintext credential
  rejection, and prototype SQLite compatibility)
"""

from __future__ import annotations

import base64
import email
import json
import os
import sqlite3
import ssl
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from email import policy
from email.message import EmailMessage
from pathlib import Path
from unittest import mock

import openpyxl
from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig
from openpyxl.comments import Comment
from sqlalchemy import bindparam, delete, select

REPO_DIR = Path(__file__).resolve().parent.parent
if str(REPO_DIR) not in sys.path:
    sys.path.insert(0, str(REPO_DIR))

from perennote import backup as backup_mod  # noqa: E402
from perennote import config as cfg_mod  # noqa: E402
from perennote import crypto as crypto_mod  # noqa: E402
from perennote import db as proto_db  # noqa: E402
from perennote import db_session  # noqa: E402
from perennote import mail_transport  # noqa: E402
from perennote import mailer  # noqa: E402
from perennote import media_store  # noqa: E402
from perennote import migrate_proto  # noqa: E402
from perennote import xlsx_io  # noqa: E402
from perennote.models import (  # noqa: E402
    BackgroundJob,
    DirectoryEntry,
    GenerationJob,
    MediaAsset,
    OccasionDate,
    Person,
    PersonChannel,
    ScheduledJob,
    SentMessage,
    Workspace,
    WorkspaceCredential,
)

TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)

SYNTHETIC_PROFILE = {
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


def _make_alembic_config(db_url: str) -> AlembicConfig:
    cfg = AlembicConfig(str(REPO_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO_DIR / "perennote" / "migrations"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    return cfg


def _upgrade_fresh_sqlite(tmp_dir: Path, filename: str = "v1.db") -> tuple[Path, str]:
    db_path = tmp_dir / filename
    url = f"sqlite:///{db_path}"
    alembic_command.upgrade(_make_alembic_config(url), "head")
    return db_path, url


def _seed_workspaces(engine, *workspace_ids: str) -> None:
    with db_session.open_system_session(engine, reason="test-seed-workspaces") as s:
        for wid in workspace_ids:
            s.add(Workspace(id=wid, name=f"Workspace {wid}", slug=wid))
        s.commit()


def _add_encrypted_smtp_cred(
    session: db_session.WorkspaceScopedSession,
    *,
    cred_id: str,
    key_ring: crypto_mod.KeyRing,
    payload: dict[str, object],
    purpose: str = "smtp",
) -> WorkspaceCredential:
    kv, env = crypto_mod.encrypt_json(
        payload,
        workspace_id=session.workspace_id,
        credential_id=cred_id,
        purpose=purpose,
        key_ring=key_ring,
    )
    cred = WorkspaceCredential(
        id=cred_id,
        workspace_id=session.workspace_id,
        purpose=purpose,
        label="Test SMTP",
        key_version=kv,
        ciphertext=env,
    )
    session.add(cred)
    session.commit()
    return cred


def _build_sample_card_message(tmp_dir: Path, *, to_addr: str = '"Doe, Jane" <jane@example.com>') -> EmailMessage:
    sig_path = tmp_dir / "signature.png"
    sig_path.write_bytes(TINY_PNG)
    tpl = mailer.get_template("holiday-classic", cfg_mod.TEMPLATES_DIR, location="Portland, Maine")
    note = mailer.normalize_note(
        {
            "slug": "2026-12-holidays-doe",
            "template": "holiday-classic",
            "to": to_addr,
            "subject": "Warm seasonal wishes",
            "title": "Season's Greetings",
            "subtitle": "Portland, Maine · December 2026",
            "salutation": "Dear Jane,",
            "paragraphs": ["Wishing you a restorative year ahead."],
            "closing": "Warmly,",
            "footer_style": "personal",
        }
    )
    return mailer.build_message(
        note,
        tpl,
        SYNTHETIC_PROFILE,
        to_addr=to_addr,
        from_email="alex@example.org",
        from_name="Alex Rivera",
        signature_png=sig_path,
        assets_dir=cfg_mod.ASSETS_DIR,
    )


class _FakeSMTPServer:
    """In-memory SMTP/SMTPS double capturing TLS state, auth, and transmitted payloads."""

    def __init__(self, *, is_ssl: bool = False, fail_on_login: Exception | None = None, fail_on_send: Exception | None = None) -> None:
        self.is_ssl = is_ssl
        self.fail_on_login = fail_on_login
        self.fail_on_send = fail_on_send
        self._host: str = ""
        self.calls: list[str] = []
        self.starttls_context: ssl.SSLContext | None = None
        self.starttls_server_hostname: str = ""
        self.login_args: tuple[str, str] | None = None
        self.sent: list[dict[str, object]] = []

    def __enter__(self) -> "_FakeSMTPServer":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.calls.append("quit")

    def ehlo(self) -> tuple[int, bytes]:
        self.calls.append("ehlo")
        return (250, b"ok")

    def starttls(self, context: ssl.SSLContext | None = None) -> tuple[int, bytes]:
        self.calls.append("starttls")
        self.starttls_context = context
        self.starttls_server_hostname = self._host
        return (220, b"ready")

    def login(self, user: str, password: str) -> tuple[int, bytes]:
        self.calls.append("login")
        self.login_args = (user, password)
        if self.fail_on_login is not None:
            raise self.fail_on_login
        return (235, b"authenticated")

    def send_message(self, msg: EmailMessage, from_addr: str | None = None, to_addrs: list[str] | None = None) -> dict[str, object]:
        self.calls.append("send_message")
        if self.fail_on_send is not None:
            raise self.fail_on_send
        self.sent.append(
            {
                "from_addr": from_addr,
                "to_addrs": list(to_addrs or []),
                "raw_bytes": msg.as_bytes(),
                "bcc_header": msg.get_all("Bcc", []),
            }
        )
        return {}


class TestLocalMediaStoreAdapter(unittest.TestCase):
    def test_workspace_isolation_crud_and_0700_root(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = media_store.LocalMediaStoreAdapter(Path(td) / "media")
            key = store.put_blob("ws-alpha", "photos/card.png", TINY_PNG, content_type="image/png")
            self.assertEqual(key, "photos/card.png")
            self.assertTrue(store.exists("ws-alpha", "photos/card.png"))
            self.assertFalse(store.exists("ws-beta", "photos/card.png"))
            self.assertEqual(store.get_blob("ws-alpha", "photos/card.png"), TINY_PNG)

            with self.assertRaises(media_store.BlobNotFoundError):
                store.get_blob("ws-beta", "photos/card.png")

            ws_root = Path(td) / "media" / "ws-alpha"
            self.assertEqual(stat.S_IMODE(ws_root.stat().st_mode), 0o700)

            self.assertTrue(store.delete_blob("ws-alpha", "photos/card.png"))
            self.assertFalse(store.exists("ws-alpha", "photos/card.png"))
            # Idempotent delete on missing blob returns False without raising
            self.assertFalse(store.delete_blob("ws-alpha", "photos/card.png"))

    def test_rejects_traversal_absolute_workspace_id_and_symlink_escapes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store = media_store.LocalMediaStoreAdapter(root / "media")
            outside_file = root / "outside.txt"
            outside_file.write_bytes(b"sensitive")
            outside_dir = root / "outside_dir"
            outside_dir.mkdir()
            (outside_dir / "escape.txt").write_bytes(b"escaped")

            bad_workspace_ids = ["", "  ", "../evil", "/etc", "ws/a", "ws\\a", "ws\x00a", ".", "..", "a..b"]
            for bad_wid in bad_workspace_ids:
                with self.subTest(bad_wid=bad_wid):
                    with self.assertRaises(media_store.InvalidBlobPathError):
                        store.put_blob(bad_wid, "ok.txt", b"x")
                    with self.assertRaises(media_store.InvalidBlobPathError):
                        store.get_blob(bad_wid, "ok.txt")
                    with self.assertRaises(media_store.InvalidBlobPathError):
                        store.exists(bad_wid, "ok.txt")
                    with self.assertRaises(media_store.InvalidBlobPathError):
                        store.delete_blob(bad_wid, "ok.txt")

            bad_keys = [
                "",
                "   ",
                "../escape.txt",
                "sub/../../escape.txt",
                "/etc/passwd",
                "sub\\file.txt",
                "sub\x00file.txt",
                "sub//file.txt",
                "./file.txt",
                "sub/.",
                "sub/..",
            ]
            for bad_key in bad_keys:
                with self.subTest(bad_key=bad_key):
                    with self.assertRaises(media_store.InvalidBlobPathError):
                        store.put_blob("ws-alpha", bad_key, b"x")
                    with self.assertRaises(media_store.InvalidBlobPathError):
                        store.get_blob("ws-alpha", bad_key)
                    with self.assertRaises(media_store.InvalidBlobPathError):
                        store.exists("ws-alpha", bad_key)
                    with self.assertRaises(media_store.InvalidBlobPathError):
                        store.delete_blob("ws-alpha", bad_key)

            # Seed workspace root and plant symlink escapes
            store.put_blob("ws-alpha", "legit/a.txt", b"ok")
            ws_alpha = root / "media" / "ws-alpha"
            (ws_alpha / "link_file.txt").symlink_to(outside_file)
            (ws_alpha / "link_dir").symlink_to(outside_dir)
            (root / "media" / "ws-symlink").symlink_to(outside_dir)

            for wid, key in [
                ("ws-alpha", "link_file.txt"),
                ("ws-alpha", "link_dir/escape.txt"),
                ("ws-symlink", "escape.txt"),
            ]:
                with self.subTest(symlink=(wid, key)):
                    with self.assertRaises(media_store.InvalidBlobPathError):
                        store.get_blob(wid, key)
                    with self.assertRaises(media_store.InvalidBlobPathError):
                        store.put_blob(wid, key, b"overwrite")
                    with self.assertRaises(media_store.InvalidBlobPathError):
                        store.exists(wid, key)
                    with self.assertRaises(media_store.InvalidBlobPathError):
                        store.delete_blob(wid, key)

            # Confirm outside files were untouched
            self.assertEqual(outside_file.read_bytes(), b"sensitive")
            self.assertEqual((outside_dir / "escape.txt").read_bytes(), b"escaped")

    def test_atomic_0600_eml_permissions_even_under_permissive_umask(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = media_store.LocalMediaStoreAdapter(Path(td) / "media", default_file_mode=0o644)
            old_umask = os.umask(0o000)
            try:
                store.put_blob("ws-alpha", "sent/20261223-live-card.eml", b"From: a@example.org\r\n\r\nHi")
            finally:
                os.umask(old_umask)

            eml_path = Path(td) / "media" / "ws-alpha" / "sent" / "20261223-live-card.eml"
            self.assertTrue(eml_path.is_file())
            self.assertEqual(stat.S_IMODE(eml_path.stat().st_mode), 0o600)
            leftover_tmps = list(eml_path.parent.glob("*.tmp"))
            self.assertEqual(leftover_tmps, [])

    def test_commit_safe_orphan_blob_deletion_rollback_savepoint_and_commit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, url = _upgrade_fresh_sqlite(root)
            engine = db_session.create_db_engine(url)
            store = media_store.LocalMediaStoreAdapter(root / "media")
            try:
                _seed_workspaces(engine, "ws-alpha")
                store.put_blob("ws-alpha", "photos/asset-1.png", TINY_PNG)
                store.put_blob("ws-alpha", "photos/asset-2.png", TINY_PNG)
                store.put_blob("ws-alpha", "sent/msg-1.eml", b"From: a@example.org\r\n\r\nBody")
                store.put_blob("ws-alpha", "photos/bulk-del.png", TINY_PNG)

                with db_session.open_workspace_session(engine, "ws-alpha") as s:
                    detach = media_store.attach_blob_cleanup_hooks(s, store)
                    try:
                        s.add_all(
                            [
                                MediaAsset(
                                    id="ma-1",
                                    workspace_id="ws-alpha",
                                    asset_kind="photo",
                                    blob_key="photos/asset-1.png",
                                ),
                                MediaAsset(
                                    id="ma-2",
                                    workspace_id="ws-alpha",
                                    asset_kind="photo",
                                    blob_key="photos/asset-2.png",
                                ),
                                MediaAsset(
                                    id="ma-bulk",
                                    workspace_id="ws-alpha",
                                    asset_kind="photo",
                                    blob_key="photos/bulk-del.png",
                                ),
                                MediaAsset(
                                    id="ma-missing-blob",
                                    workspace_id="ws-alpha",
                                    asset_kind="photo",
                                    blob_key="photos/already-gone.png",
                                ),
                                SentMessage(
                                    id="sm-1",
                                    workspace_id="ws-alpha",
                                    eml_blob_key="sent/msg-1.eml",
                                    to_addr="jane@example.com",
                                    subject="Hello",
                                    status="sent",
                                ),
                            ]
                        )
                        s.commit()

                        # 1. Flush + rollback MUST preserve backing blobs on disk
                        ma1 = s.scalars(select(MediaAsset).where(MediaAsset.id == "ma-1")).one()
                        sm1 = s.scalars(select(SentMessage).where(SentMessage.id == "sm-1")).one()
                        s.delete(ma1)
                        s.delete(sm1)
                        s.flush()
                        self.assertTrue(store.exists("ws-alpha", "photos/asset-1.png"))
                        self.assertTrue(store.exists("ws-alpha", "sent/msg-1.eml"))
                        s.rollback()
                        self.assertTrue(store.exists("ws-alpha", "photos/asset-1.png"))
                        self.assertTrue(store.exists("ws-alpha", "sent/msg-1.eml"))

                        # 2. Rolled-back nested savepoint discards its queued delete even when outer commits
                        ma2 = s.scalars(select(MediaAsset).where(MediaAsset.id == "ma-2")).one()
                        try:
                            with s.begin_nested():
                                s.delete(ma2)
                                s.flush()
                                raise RuntimeError("abort savepoint")
                        except RuntimeError:
                            pass
                        s.commit()
                        self.assertTrue(store.exists("ws-alpha", "photos/asset-2.png"))

                        # 2b. Two-level nested savepoint: inner commits, outer rolls back -> blob survives
                        ma2 = s.scalars(select(MediaAsset).where(MediaAsset.id == "ma-2")).one()
                        try:
                            with s.begin_nested():
                                with s.begin_nested():
                                    s.delete(ma2)
                                    s.flush()
                                raise RuntimeError("abort outer savepoint")
                        except RuntimeError:
                            pass
                        s.commit()
                        self.assertTrue(store.exists("ws-alpha", "photos/asset-2.png"))

                        # 2c. Savepoint commits, then outer transaction rolls back -> blob survives
                        ma2 = s.scalars(select(MediaAsset).where(MediaAsset.id == "ma-2")).one()
                        with s.begin_nested():
                            s.delete(ma2)
                            s.flush()
                        self.assertTrue(store.exists("ws-alpha", "photos/asset-2.png"))
                        s.rollback()
                        self.assertTrue(store.exists("ws-alpha", "photos/asset-2.png"))

                        # 3. Committed delete removes backing blobs (and tolerates missing blobs idempotently)
                        ma1 = s.scalars(select(MediaAsset).where(MediaAsset.id == "ma-1")).one()
                        ma_missing = s.scalars(
                            select(MediaAsset).where(MediaAsset.id == "ma-missing-blob")
                        ).one()
                        sm1 = s.scalars(select(SentMessage).where(SentMessage.id == "sm-1")).one()
                        s.delete(ma1)
                        s.delete(ma_missing)
                        s.delete(sm1)
                        s.commit()
                        self.assertFalse(store.exists("ws-alpha", "photos/asset-1.png"))
                        self.assertFalse(store.exists("ws-alpha", "sent/msg-1.eml"))

                        # 4. Bulk ORM delete respects rollback vs commit (including parameterized bindparam)
                        s.execute(delete(MediaAsset).where(MediaAsset.id == "ma-bulk"))
                        self.assertTrue(store.exists("ws-alpha", "photos/bulk-del.png"))
                        s.rollback()
                        self.assertTrue(store.exists("ws-alpha", "photos/bulk-del.png"))

                        s.execute(
                            delete(MediaAsset).where(MediaAsset.id == bindparam("target_id")),
                            {"target_id": "ma-bulk"},
                        )
                        s.commit()
                        self.assertFalse(store.exists("ws-alpha", "photos/bulk-del.png"))
                    finally:
                        detach()
            finally:
                engine.dispose()


class TestSMTPMailTransportAdapter(unittest.TestCase):
    def test_aad_decryption_transplanted_row_rejection_and_tls_modes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, url = _upgrade_fresh_sqlite(root)
            engine = db_session.create_db_engine(url)
            store = media_store.LocalMediaStoreAdapter(root / "media")
            ring = crypto_mod.KeyRing(keys={"v1": os.urandom(32)}, active_version="v1")

            try:
                _seed_workspaces(engine, "ws-alpha", "ws-beta")
                with db_session.open_workspace_session(engine, "ws-alpha") as sa:
                    cred_alpha = _add_encrypted_smtp_cred(
                        sa,
                        cred_id="cred-starttls",
                        key_ring=ring,
                        payload={
                            "host": "smtp.example.org",
                            "port": 587,
                            "username": "alex@example.org",
                            "password": "app-password-alpha",
                            "tls_mode": "starttls",
                        },
                    )
                    _add_encrypted_smtp_cred(
                        sa,
                        cred_id="cred-smtps",
                        key_ring=ring,
                        payload={
                            "host": "smtps.example.org",
                            "port": 465,
                            "username": "alex@example.org",
                            "password": "app-password-smtps",
                            "tls_mode": "smtps",
                        },
                    )
                    # Transplant cred_alpha ciphertext into a different credential_id in same workspace
                    alpha_kv = cred_alpha.key_version
                    alpha_ct = cred_alpha.ciphertext
                    sa.add(
                        WorkspaceCredential(
                            id="cred-transplanted-id",
                            workspace_id="ws-alpha",
                            purpose="smtp",
                            key_version=alpha_kv,
                            ciphertext=alpha_ct,
                        )
                    )
                    sa.commit()

                # Transplant cred_alpha ciphertext into ws-beta in a second DB with identical credential_id
                _, url_beta = _upgrade_fresh_sqlite(root, filename="v1_beta.db")
                engine_beta = db_session.create_db_engine(url_beta)
                try:
                    _seed_workspaces(engine_beta, "ws-beta")
                    with db_session.open_workspace_session(engine_beta, "ws-beta") as sb:
                        sb.add(
                            WorkspaceCredential(
                                id="cred-starttls",
                                workspace_id="ws-beta",
                                purpose="smtp",
                                key_version=alpha_kv,
                                ciphertext=alpha_ct,
                            )
                        )
                        sb.commit()

                    adapter = mail_transport.SMTPMailTransportAdapter(media_store=store, key_ring=ring)
                    msg = _build_sample_card_message(root)

                    # Valid STARTTLS send succeeds with strict SSL context
                    fake_starttls = _FakeSMTPServer()
                    with mock.patch("smtplib.SMTP", return_value=fake_starttls) as smtp_cls:
                        with db_session.open_workspace_session(engine, "ws-alpha") as sa:
                            sent = adapter.send_message(sa, msg, credential_id="cred-starttls")
                            self.assertEqual(sent.status, "sent")
                    smtp_cls.assert_called_once_with("smtp.example.org", 587, timeout=30.0)
                    self.assertEqual(fake_starttls.calls, ["ehlo", "starttls", "ehlo", "login", "send_message", "quit"])
                    self.assertIsNotNone(fake_starttls.starttls_context)
                    assert fake_starttls.starttls_context is not None
                    self.assertTrue(fake_starttls.starttls_context.check_hostname)
                    self.assertEqual(fake_starttls.starttls_context.verify_mode, ssl.CERT_REQUIRED)

                    # Valid implicit SMTPS send succeeds with strict SSL context
                    fake_smtps = _FakeSMTPServer(is_ssl=True)
                    with mock.patch("smtplib.SMTP_SSL", return_value=fake_smtps) as smtps_cls:
                        with db_session.open_workspace_session(engine, "ws-alpha") as sa:
                            sent2 = adapter.send_message(sa, msg, credential_id="cred-smtps")
                            self.assertEqual(sent2.status, "sent")
                    self.assertEqual(smtps_cls.call_count, 1)
                    passed_ctx = smtps_cls.call_args.kwargs["context"]
                    self.assertTrue(passed_ctx.check_hostname)
                    self.assertEqual(passed_ctx.verify_mode, ssl.CERT_REQUIRED)
                    self.assertEqual(fake_smtps.calls, ["ehlo", "login", "send_message", "quit"])

                    # Transplanted credential_id fails closed
                    with db_session.open_workspace_session(engine, "ws-alpha") as sa:
                        with self.assertRaises(mail_transport.MailConfigurationError):
                            adapter.load_smtp_credentials(sa, credential_id="cred-transplanted-id")

                    # Cross-workspace transplanted ciphertext fails closed (same credential_id, different workspace_id)
                    with db_session.open_workspace_session(engine_beta, "ws-beta") as sb:
                        with self.assertRaises(mail_transport.MailConfigurationError):
                            adapter.load_smtp_credentials(sb, credential_id="cred-starttls")
                finally:
                    engine_beta.dispose()
            finally:
                engine.dispose()

    def test_refuses_plaintext_auth_and_exposes_host_validator_ip_pinning_seam(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, url = _upgrade_fresh_sqlite(root)
            engine = db_session.create_db_engine(url)
            store = media_store.LocalMediaStoreAdapter(root / "media")
            ring = crypto_mod.KeyRing(keys={"v1": os.urandom(32)}, active_version="v1")

            try:
                _seed_workspaces(engine, "ws-alpha")
                with db_session.open_workspace_session(engine, "ws-alpha") as sa:
                    for bad_mode in ("none", "plain", "plaintext", "off"):
                        _add_encrypted_smtp_cred(
                            sa,
                            cred_id=f"cred-{bad_mode}",
                            key_ring=ring,
                            payload={
                                "host": "smtp.example.org",
                                "port": 25,
                                "username": "alex@example.org",
                                "password": "secret-password",
                                "tls_mode": bad_mode,
                            },
                        )
                    _add_encrypted_smtp_cred(
                        sa,
                        cred_id="cred-valid",
                        key_ring=ring,
                        payload={
                            "host": "smtp.example.org",
                            "port": 587,
                            "username": "alex@example.org",
                            "password": "secret-password",
                            "tls_mode": "starttls",
                        },
                    )

                msg = _build_sample_card_message(root)
                adapter = mail_transport.SMTPMailTransportAdapter(media_store=store, key_ring=ring)

                # Plaintext TLS modes are refused before any socket opens
                with mock.patch("smtplib.SMTP") as smtp_mock, mock.patch("smtplib.SMTP_SSL") as smtps_mock:
                    with db_session.open_workspace_session(engine, "ws-alpha") as sa:
                        for bad_mode in ("none", "plain", "plaintext", "off"):
                            with self.subTest(bad_mode=bad_mode):
                                with self.assertRaises(mail_transport.MailConfigurationError):
                                    adapter.send_message(sa, msg, credential_id=f"cred-{bad_mode}")
                    smtp_mock.assert_not_called()
                    smtps_mock.assert_not_called()

                # Host validator SSRF refusal blocks before socket open
                def block_ssrf(host: str, port: int) -> mail_transport.SMTPTarget:
                    raise mail_transport.MailConfigurationError(f"Blocked SSRF target: {host}:{port}")

                ssrf_adapter = mail_transport.SMTPMailTransportAdapter(
                    media_store=store,
                    key_ring=ring,
                    host_validator=block_ssrf,
                )
                with mock.patch("smtplib.SMTP") as smtp_mock:
                    with db_session.open_workspace_session(engine, "ws-alpha") as sa:
                        with self.assertRaises(mail_transport.MailConfigurationError):
                            ssrf_adapter.send_message(sa, msg, credential_id="cred-valid")
                    smtp_mock.assert_not_called()

                # Host validator IP-pinning connects to pinned IP while preserving TLS server_hostname
                def pin_ip(host: str, port: int) -> mail_transport.SMTPTarget:
                    return mail_transport.SMTPTarget(
                        host=host,
                        port=port,
                        connect_host="198.51.100.25",
                        server_hostname=host,
                    )

                pinned_adapter = mail_transport.SMTPMailTransportAdapter(
                    media_store=store,
                    key_ring=ring,
                    host_validator=pin_ip,
                )
                fake_server = _FakeSMTPServer()
                with mock.patch("smtplib.SMTP", return_value=fake_server) as smtp_cls:
                    with db_session.open_workspace_session(engine, "ws-alpha") as sa:
                        pinned_adapter.send_message(sa, msg, credential_id="cred-valid")
                smtp_cls.assert_called_once_with("198.51.100.25", 587, timeout=30.0)
                self.assertEqual(fake_server.starttls_server_hostname, "smtp.example.org")

                # Reject boolean SMTP port values in credentials
                with db_session.open_workspace_session(engine, "ws-alpha") as sa:
                    _add_encrypted_smtp_cred(
                        sa,
                        cred_id="cred-bool-port",
                        key_ring=ring,
                        payload={
                            "host": "smtp.example.org",
                            "port": True,
                            "username": "alex@example.org",
                            "password": "secret-password",
                            "tls_mode": "starttls",
                        },
                    )
                    with self.assertRaises(mail_transport.MailConfigurationError):
                        adapter.load_smtp_credentials(sa, credential_id="cred-bool-port")

                    _add_encrypted_smtp_cred(
                        sa,
                        cred_id="cred-valid-smtps",
                        key_ring=ring,
                        payload={
                            "host": "smtps.example.org",
                            "port": 465,
                            "username": "alex@example.org",
                            "password": "secret-password",
                            "tls_mode": "smtps",
                        },
                    )

                # Implicit SMTPS with pinned IP uses _PinnedSMTPSSL with connect_host and server_hostname
                fake_ssl_server = _FakeSMTPServer(is_ssl=True)
                with mock.patch.object(
                    mail_transport, "_PinnedSMTPSSL", return_value=fake_ssl_server
                ) as pinned_ssl_cls:
                    with db_session.open_workspace_session(engine, "ws-alpha") as sa:
                        pinned_adapter.send_message(sa, msg, credential_id="cred-valid-smtps")
                self.assertEqual(pinned_ssl_cls.call_count, 1)
                self.assertEqual(pinned_ssl_cls.call_args.kwargs["connect_host"], "198.51.100.25")
                self.assertEqual(pinned_ssl_cls.call_args.kwargs["server_hostname"], "smtps.example.org")
                self.assertEqual(pinned_ssl_cls.call_args.kwargs["port"], 465)
            finally:
                engine.dispose()

    def test_six_invariants_bcc_stripping_header_injection_cid_and_0600_eml(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, url = _upgrade_fresh_sqlite(root)
            engine = db_session.create_db_engine(url)
            store = media_store.LocalMediaStoreAdapter(root / "media")
            ring = crypto_mod.KeyRing(keys={"v1": os.urandom(32)}, active_version="v1")

            try:
                _seed_workspaces(engine, "ws-alpha")
                with db_session.open_workspace_session(engine, "ws-alpha") as sa:
                    _add_encrypted_smtp_cred(
                        sa,
                        cred_id="cred-1",
                        key_ring=ring,
                        payload={
                            "host": "smtp.example.org",
                            "port": 587,
                            "username": "alex@example.org",
                            "password": "secret-password",
                            "tls_mode": "starttls",
                        },
                    )

                msg = _build_sample_card_message(root, to_addr='"Doe, Jane" <jane@example.com>')
                msg["Bcc"] = "header-hidden@example.org"
                adapter = mail_transport.SMTPMailTransportAdapter(media_store=store, key_ring=ring)

                # Invariant 1 (header-injection refusal)
                injected = EmailMessage(policy=policy.compat32)
                injected["From"] = "alex@example.org"
                injected["To"] = "jane@example.com"
                injected["Subject"] = "Hello\r\nBcc: attacker@example.com"
                injected.set_payload("Hi")
                with mock.patch("smtplib.SMTP") as smtp_mock:
                    with db_session.open_workspace_session(engine, "ws-alpha") as sa:
                        with self.assertRaises(ValueError):
                            adapter.send_message(sa, injected)
                    smtp_mock.assert_not_called()

                # Invariants 1 (RFC 5322 + Bcc stripping), 2 (inline cid inside multipart/related inside multipart/alternative), 6 (0600 .eml)
                fake_server = _FakeSMTPServer()
                with mock.patch("smtplib.SMTP", return_value=fake_server):
                    with db_session.open_workspace_session(engine, "ws-alpha") as sa:
                        sent = adapter.send_message(
                            sa,
                            msg,
                            bcc_addrs=["explicit-bcc@example.org"],
                            slug="holidays-doe",
                        )
                        self.assertEqual(sent.status, "sent")
                        self.assertTrue(sent.eml_blob_key.endswith(".eml"))

                self.assertEqual(len(fake_server.sent), 1)
                tx = fake_server.sent[0]
                self.assertEqual(
                    tx["to_addrs"],
                    ["jane@example.com", "header-hidden@example.org", "explicit-bcc@example.org"],
                )
                self.assertEqual(tx["bcc_header"], [])
                raw_tx = tx["raw_bytes"]
                assert isinstance(raw_tx, bytes)
                self.assertNotIn(b"header-hidden@example.org", raw_tx)
                self.assertNotIn(b"explicit-bcc@example.org", raw_tx)
                self.assertNotIn(b"\nBcc:", raw_tx)

                # Verify MIME structure: multipart/alternative containing multipart/related with inline cid images
                parsed = email.message_from_bytes(raw_tx, policy=policy.default)
                self.assertEqual(parsed.get_content_type(), "multipart/alternative")
                subparts = list(parsed.iter_parts())
                self.assertEqual(subparts[0].get_content_type(), "text/plain")
                self.assertEqual(subparts[1].get_content_type(), "multipart/related")
                related_types = [p.get_content_type() for p in subparts[1].iter_parts()]
                self.assertIn("text/html", related_types)
                self.assertIn("image/png", related_types)
                self.assertIn(b"cid:", raw_tx)

                # Verify archived .eml file has 0600 permissions and matches transmitted MIME bytes
                eml_path = store.resolve_path("ws-alpha", sent.eml_blob_key)
                self.assertEqual(stat.S_IMODE(eml_path.stat().st_mode), 0o600)
                archived_bytes = store.get_blob("ws-alpha", sent.eml_blob_key)
                self.assertNotIn(b"header-hidden@example.org", archived_bytes)
                self.assertIn(b"cid:", archived_bytes)
            finally:
                engine.dispose()

    def test_dispatch_date_refresh_archive_error_isolation_and_stale_review_required(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, url = _upgrade_fresh_sqlite(root)
            engine = db_session.create_db_engine(url)
            store = media_store.LocalMediaStoreAdapter(root / "media")
            ring = crypto_mod.KeyRing(keys={"v1": os.urandom(32)}, active_version="v1")

            try:
                _seed_workspaces(engine, "ws-alpha")
                t0 = datetime(2026, 12, 20, 15, 0, 0, tzinfo=timezone.utc)
                msg = _build_sample_card_message(root, to_addr="Casey Lin <casey@example.com>")
                del msg["Date"]
                old_date = "Mon, 01 Jan 2024 00:00:00 +0000"
                msg["Date"] = old_date
                store.put_blob("ws-alpha", "scheduled/job-1.eml", msg.as_bytes())
                store.put_blob("ws-alpha", "scheduled/job-archive-err.eml", msg.as_bytes())

                with db_session.open_workspace_session(engine, "ws-alpha") as sa:
                    _add_encrypted_smtp_cred(
                        sa,
                        cred_id="cred-1",
                        key_ring=ring,
                        payload={
                            "host": "smtp.example.org",
                            "port": 587,
                            "username": "alex@example.org",
                            "password": "secret-dispatch-pw",
                            "tls_mode": "starttls",
                        },
                    )
                    person = Person(id="P-CASEY", workspace_id="ws-alpha", name="Casey Lin")
                    sa.add(person)
                    sa.flush()

                    # Job 1: due scheduled job
                    sa.add(
                        ScheduledJob(
                            id="job-due-1",
                            workspace_id="ws-alpha",
                            person_id="P-CASEY",
                            slug="holidays-casey",
                            status="scheduled",
                            send_at=t0 - timedelta(minutes=2),
                            template="holiday-classic",
                            from_email="alex@example.org",
                            from_name="Alex Rivera",
                            to_addr="Casey Lin <casey@example.com>",
                            bcc_json=json.dumps(["alex.archive@example.org"]),
                            subject="Warm seasonal wishes",
                            is_test=False,
                            eml_blob_key="scheduled/job-1.eml",
                        )
                    )
                    # Job 2: stale sending (> 15 min)
                    sa.add(
                        ScheduledJob(
                            id="job-stale-1",
                            workspace_id="ws-alpha",
                            person_id="P-CASEY",
                            slug="holidays-stale",
                            status="sending",
                            send_at=t0 - timedelta(minutes=30),
                            sending_started_at=t0 - timedelta(minutes=20),
                            from_email="alex@example.org",
                            to_addr="casey@example.com",
                            subject="Stale job",
                            eml_blob_key="scheduled/job-1.eml",
                        )
                    )
                    # Job 3: fresh sending (< 15 min) must NOT be transitioned
                    sa.add(
                        ScheduledJob(
                            id="job-recent-sending",
                            workspace_id="ws-alpha",
                            person_id="P-CASEY",
                            slug="holidays-recent",
                            status="sending",
                            send_at=t0 - timedelta(minutes=5),
                            sending_started_at=t0 - timedelta(minutes=5),
                            from_email="alex@example.org",
                            to_addr="casey@example.com",
                            subject="Recent job",
                            eml_blob_key="scheduled/job-1.eml",
                        )
                    )
                    sa.commit()

                adapter = mail_transport.SMTPMailTransportAdapter(media_store=store, key_ring=ring)
                fake_server = _FakeSMTPServer()
                with mock.patch("smtplib.SMTP", return_value=fake_server):
                    with db_session.open_workspace_session(engine, "ws-alpha") as sa:
                        results = adapter.dispatch_due_scheduled(sa, now=t0)
                        by_id = {j.id: j for j in results}
                        self.assertEqual(by_id["job-stale-1"].status, "stale_review_required")
                        self.assertIn("sent folder", by_id["job-stale-1"].error.lower())
                        self.assertIn("automatic retry is disabled", by_id["job-stale-1"].error.lower())
                        self.assertNotIn("job-recent-sending", by_id)
                        self.assertEqual(by_id["job-due-1"].status, "sent")
                        self.assertTrue(by_id["job-due-1"].sent_eml_blob_key.endswith(".eml"))

                        # Recent sending job remains 'sending'
                        recent = sa.scalars(
                            select(ScheduledJob).where(ScheduledJob.id == "job-recent-sending")
                        ).one()
                        self.assertEqual(recent.status, "sending")

                        # Person.last_contacted_at updated
                        p_after = sa.scalars(select(Person).where(Person.id == "P-CASEY")).one()
                        self.assertIsNotNone(p_after.last_contacted_at)

                # Only job-due-1 invoked SMTP (zero blind retry of stale job)
                self.assertEqual(len(fake_server.sent), 1)
                tx_bytes = fake_server.sent[0]["raw_bytes"]
                assert isinstance(tx_bytes, bytes)
                parsed_tx = email.message_from_bytes(tx_bytes, policy=policy.default)
                self.assertNotEqual(parsed_tx["Date"], old_date)
                self.assertIn("2026", str(parsed_tx["Date"]))
                self.assertEqual(fake_server.sent[0]["to_addrs"], ["casey@example.com", "alex.archive@example.org"])

                # Post-SMTP archive error isolation: mark 'sent' with redacted archive_warning, zero SMTP retry
                with db_session.open_workspace_session(engine, "ws-alpha") as sa:
                    sa.add(
                        ScheduledJob(
                            id="job-archive-err",
                            workspace_id="ws-alpha",
                            person_id="P-CASEY",
                            slug="holidays-archive-err",
                            status="scheduled",
                            send_at=t0 - timedelta(minutes=1),
                            from_email="alex@example.org",
                            to_addr="casey@example.com",
                            subject="Archive failure test",
                            eml_blob_key="scheduled/job-archive-err.eml",
                        )
                    )
                    sa.commit()

                fake_server2 = _FakeSMTPServer()
                with mock.patch("smtplib.SMTP", return_value=fake_server2), mock.patch.object(
                    store,
                    "put_blob",
                    side_effect=OSError("Disk full while archiving for secret-dispatch-pw"),
                ):
                    with db_session.open_workspace_session(engine, "ws-alpha") as sa:
                        res2 = adapter.dispatch_due_scheduled(sa, now=t0)
                        self.assertEqual(len(res2), 1)
                        self.assertEqual(res2[0].status, "sent")
                        self.assertIn("archiving .eml failed", res2[0].error.lower())
                        self.assertNotIn("secret-dispatch-pw", res2[0].error)
                        self.assertIn("[REDACTED]", res2[0].error)

                        sm_row = sa.scalars(
                            select(SentMessage).where(
                                SentMessage.scheduled_job_id == "job-archive-err"
                            )
                        ).one()
                        self.assertEqual(sm_row.status, "sent")
                        self.assertEqual(sm_row.eml_blob_key, "")
                        self.assertIn("archiving .eml failed", sm_row.archive_warning.lower())
                        self.assertNotIn("secret-dispatch-pw", sm_row.archive_warning)
                        self.assertIn("[REDACTED]", sm_row.archive_warning)
                # SMTP called exactly once (never retried after archive error)
                self.assertEqual(len(fake_server2.sent), 1)
            finally:
                engine.dispose()

    def test_redacts_raw_and_base64_smtp_credentials_in_errors(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, url = _upgrade_fresh_sqlite(root)
            engine = db_session.create_db_engine(url)
            store = media_store.LocalMediaStoreAdapter(root / "media")
            ring = crypto_mod.KeyRing(keys={"v1": os.urandom(32)}, active_version="v1")

            username = "smtp-user@example.org"
            password = "S3cr3t-Password-9988!"
            pw_b64 = base64.b64encode(password.encode("utf-8")).decode("ascii")
            user_b64 = base64.b64encode(username.encode("utf-8")).decode("ascii")
            sasl_plain_b64 = base64.b64encode(f"\x00{username}\x00{password}".encode("utf-8")).decode("ascii")

            leaky_exc = RuntimeError(
                f"535 Auth failed user={username} pw={password} b64pw={pw_b64} "
                f"b64user={user_b64} sasl={sasl_plain_b64}"
            )

            try:
                _seed_workspaces(engine, "ws-alpha")
                msg = _build_sample_card_message(root)
                store.put_blob("ws-alpha", "scheduled/fail.eml", msg.as_bytes())
                t0 = datetime(2026, 12, 20, 16, 0, 0, tzinfo=timezone.utc)

                with db_session.open_workspace_session(engine, "ws-alpha") as sa:
                    _add_encrypted_smtp_cred(
                        sa,
                        cred_id="cred-1",
                        key_ring=ring,
                        payload={
                            "host": "smtp.example.org",
                            "port": 587,
                            "username": username,
                            "password": password,
                            "tls_mode": "starttls",
                        },
                    )
                    sa.add(
                        ScheduledJob(
                            id="job-auth-fail",
                            workspace_id="ws-alpha",
                            status="scheduled",
                            send_at=t0 - timedelta(minutes=1),
                            from_email="alex@example.org",
                            to_addr="jane@example.com",
                            subject="Auth fail test",
                            eml_blob_key="scheduled/fail.eml",
                        )
                    )
                    sa.commit()

                adapter = mail_transport.SMTPMailTransportAdapter(media_store=store, key_ring=ring)
                fake_server = _FakeSMTPServer(fail_on_login=leaky_exc)

                # 1. Direct send_message raises redacted MailDeliveryError
                with mock.patch("smtplib.SMTP", return_value=fake_server):
                    with db_session.open_workspace_session(engine, "ws-alpha") as sa:
                        with self.assertRaises(mail_transport.MailDeliveryError) as ctx:
                            adapter.send_message(sa, msg)
                        err_text = str(ctx.exception)
                        for secret in (username, password, pw_b64, user_b64, sasl_plain_b64):
                            self.assertNotIn(secret, err_text)
                        self.assertIn("[REDACTED]", err_text)

                # 2. Scheduled dispatch stores redacted error on ScheduledJob and SentMessage
                with mock.patch("smtplib.SMTP", return_value=fake_server):
                    with db_session.open_workspace_session(engine, "ws-alpha") as sa:
                        res = adapter.dispatch_due_scheduled(sa, now=t0)
                        self.assertEqual(len(res), 1)
                        self.assertEqual(res[0].status, "failed")
                        sm_err = sa.scalars(
                            select(SentMessage).where(SentMessage.scheduled_job_id == "job-auth-fail")
                        ).one()
                        for stored in (res[0].error, sm_err.error):
                            for secret in (username, password, pw_b64, user_b64, sasl_plain_b64):
                                self.assertNotIn(secret, stored)
                            self.assertIn("[REDACTED]", stored)
            finally:
                engine.dispose()


class TestWorkspaceXlsxRoundTrip(unittest.TestCase):
    def test_v1_round_trip_people_channels_occasions_directory_sent_links_comments(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, url = _upgrade_fresh_sqlite(root)
            engine = db_session.create_db_engine(url)
            try:
                _seed_workspaces(engine, "ws-src", "ws-dst")
                contacted_ts = datetime(2026, 11, 15, 14, 30, 0, tzinfo=timezone.utc)

                with db_session.open_workspace_session(engine, "ws-src") as s_src:
                    p1 = Person(
                        id="P-001",
                        workspace_id="ws-src",
                        name="Jordan Kim",
                        salutation_name="Jordan",
                        circle="Research",
                        history="Met at 2024 workshop",
                        private_notes="Prefers concise updates",
                        private_notes_url="https://notes.example.org/jordan",
                        followup_plan="Coffee in spring",
                        geography="Boston, MA",
                        affiliation="Harbor University",
                        position="Professor",
                        address_source="Gmail",
                        address_source_url="https://mail.google.com/mail/u/0/#inbox/src1",
                        evidence="3 threads",
                        evidence_url="https://mail.google.com/mail/u/0/#search/jordan",
                        connected_date="2024-03-10",
                        latest_sample="2025-11-01",
                        keep_in_touch_days=90,
                        last_contacted_at=contacted_ts,
                        extra_links_json=json.dumps(
                            {
                                "geography": "https://maps.example.org/boston",
                                "custom ref": "https://example.org/jordan-paper",
                            }
                        ),
                        extra_comments_json=json.dumps(
                            {
                                "private notes": "Verified office move in Oct.",
                                "holiday note idea": "Mention the keynote talk.",
                            }
                        ),
                        sort_order=1,
                        is_placeholder=False,
                    )
                    p2 = Person(
                        id="P-002",
                        workspace_id="ws-src",
                        name="Morgan Lee",
                        salutation_name="Morgan",
                        circle="Colleagues",
                        geography="",
                        private_notes="",
                        private_notes_url="https://notes.example.org/morgan-only-link",
                        extra_links_json=json.dumps({"geography": "https://maps.example.org/morgan"}),
                        sort_order=2,
                        is_placeholder=True,
                    )
                    s_src.add_all([p1, p2])
                    s_src.flush()

                    s_src.add_all(
                        [
                            PersonChannel(
                                workspace_id="ws-src",
                                person_id="P-001",
                                channel_type="email",
                                label="work",
                                value="jordan@example.edu",
                                is_primary=True,
                                verified=True,
                                source="Gmail",
                            ),
                            PersonChannel(
                                workspace_id="ws-src",
                                person_id="P-001",
                                channel_type="email",
                                label="personal",
                                value="jordan.home@example.com",
                                is_primary=False,
                                verified=False,
                                source="Card",
                            ),
                            PersonChannel(
                                workspace_id="ws-src",
                                person_id="P-001",
                                channel_type="gmail",
                                label="gmail",
                                value="https://mail.google.com/mail/u/0/#all/abc123",
                                is_primary=False,
                                verified=False,
                                source="prototype",
                            ),
                            PersonChannel(
                                workspace_id="ws-src",
                                person_id="P-001",
                                channel_type="linkedin",
                                label="linkedin",
                                value="https://www.linkedin.com/in/jordankim",
                                is_primary=False,
                                verified=False,
                                source="prototype",
                            ),
                            PersonChannel(
                                workspace_id="ws-src",
                                person_id="P-001",
                                channel_type="phone",
                                label="mobile",
                                value="+1-555-0100",
                                is_primary=False,
                                verified=True,
                                source="Directory",
                            ),
                            PersonChannel(
                                workspace_id="ws-src",
                                person_id="P-001",
                                channel_type="postal",
                                label="office",
                                value="100 Harbor Way, Boston, MA",
                                is_primary=False,
                                verified=False,
                                source="Website",
                            ),
                        ]
                    )

                    s_src.add_all(
                        [
                            OccasionDate(
                                workspace_id="ws-src",
                                person_id="P-001",
                                occasion_type="birthday",
                                label="Birthday",
                                raw_date="1985-04-12",
                                month=4,
                                day=12,
                                year=1985,
                                recurrence="annual",
                                notes="Likes handwritten cards",
                            ),
                            OccasionDate(
                                workspace_id="ws-src",
                                person_id="P-001",
                                occasion_type="work_anniversary",
                                label="Lab founding",
                                raw_date="09-15",
                                month=9,
                                day=15,
                                year=None,
                                recurrence="annual",
                                notes="",
                            ),
                            OccasionDate(
                                workspace_id="ws-src",
                                person_id="P-001",
                                occasion_type="follow_up",
                                label="Spring follow-up",
                                raw_date="2027-03-01",
                                month=3,
                                day=1,
                                year=2027,
                                recurrence="none",
                                notes="Check conference schedule",
                            ),
                        ]
                    )

                    s_src.add_all(
                        [
                            DirectoryEntry(
                                id="DIR-001",
                                workspace_id="ws-src",
                                name="Jordan Kim",
                                status_at_import="Promoted",
                                organization="Harbor University",
                                role_at_export="Professor",
                                connected_date="2024-03-10",
                                messages_out_in="4 / 3",
                                endorsements="2 / 1",
                                linkedin_url="https://www.linkedin.com/in/jordankim",
                                export_email="jordan@example.edu",
                                promoted_person_id="P-001",
                                extra_links_json=json.dumps({"organization": "https://harbor.example.edu"}),
                                extra_comments_json=json.dumps({"organization": "Department chair"}),
                            ),
                            DirectoryEntry(
                                id="DIR-002",
                                workspace_id="ws-src",
                                name="Taylor Wu",
                                status_at_import="Directory only",
                                organization="Coastal Systems",
                                role_at_export="VP Product",
                                connected_date="2023-05-01",
                                messages_out_in="1 / 1",
                                endorsements="1 / 0",
                                linkedin_url="https://www.linkedin.com/in/taylorwu",
                                export_email="taylor@example.org",
                                promoted_person_id=None,
                                extra_links_json=json.dumps({"extra profile": "https://coastal.example.org/taylor"}),
                                extra_comments_json=json.dumps({"extra note": "Met at symposium"}),
                            ),
                        ]
                    )

                    s_src.add(
                        SentMessage(
                            id="SM-001",
                            workspace_id="ws-src",
                            person_id="P-001",
                            slug="holidays-jordan",
                            template="holiday-classic",
                            from_email="alex@example.org",
                            to_addr="Jordan Kim <jordan@example.edu>",
                            bcc_json=json.dumps(["alex.archive@example.org"]),
                            subject="Warm wishes",
                            is_test=False,
                            status="sent",
                            eml_blob_key="sent/20261220-live-jordan.eml",
                            archive_warning="",
                            sent_at=contacted_ts,
                        )
                    )
                    s_src.commit()

                    out_xlsx = root / "exported.xlsx"
                    xlsx_io.export_workbook(s_src, out_xlsx)

                # Verify workbook sheets, real openpyxl hyperlinks, and real Comment objects
                wb = openpyxl.load_workbook(str(out_xlsx), data_only=True)
                try:
                    self.assertEqual(wb.sheetnames, ["People", "Directory", "Sent History"])

                    ws_p = wb["People"]
                    p_headers = {str(ws_p.cell(1, c).value).lower(): c for c in range(1, ws_p.max_column + 1)}
                    self.assertEqual(
                        ws_p.cell(2, p_headers["address source"]).hyperlink.target,
                        "https://mail.google.com/mail/u/0/#inbox/src1",
                    )
                    self.assertEqual(
                        ws_p.cell(2, p_headers["private notes"]).hyperlink.target,
                        "https://notes.example.org/jordan",
                    )
                    self.assertEqual(
                        ws_p.cell(2, p_headers["evidence"]).hyperlink.target,
                        "https://mail.google.com/mail/u/0/#search/jordan",
                    )
                    self.assertEqual(
                        ws_p.cell(2, p_headers["geography"]).hyperlink.target,
                        "https://maps.example.org/boston",
                    )
                    self.assertEqual(
                        ws_p.cell(2, p_headers["custom ref"]).hyperlink.target,
                        "https://example.org/jordan-paper",
                    )
                    self.assertEqual(
                        ws_p.cell(2, p_headers["private notes"]).comment.text,
                        "Verified office move in Oct.",
                    )
                    self.assertEqual(
                        ws_p.cell(2, p_headers["holiday note idea"]).comment.text,
                        "Mention the keynote talk.",
                    )

                    ws_d = wb["Directory"]
                    d_headers = {str(ws_d.cell(1, c).value).lower(): c for c in range(1, ws_d.max_column + 1)}
                    self.assertEqual(
                        ws_d.cell(2, d_headers["profile"]).hyperlink.target,
                        "https://www.linkedin.com/in/jordankim",
                    )
                    self.assertEqual(
                        ws_d.cell(2, d_headers["organization"]).hyperlink.target,
                        "https://harbor.example.edu",
                    )
                    self.assertEqual(
                        ws_d.cell(2, d_headers["organization"]).comment.text,
                        "Department chair",
                    )
                    self.assertEqual(
                        ws_d.cell(3, d_headers["extra profile"]).hyperlink.target,
                        "https://coastal.example.org/taylor",
                    )
                    self.assertEqual(
                        ws_d.cell(3, d_headers["extra note"]).comment.text,
                        "Met at symposium",
                    )

                    ws_s = wb["Sent History"]
                    self.assertEqual(ws_s.max_row, 2)
                    self.assertEqual(ws_s.cell(2, 2).value, "P-001")
                    self.assertEqual(ws_s.cell(2, 8).value, "Warm wishes")
                finally:
                    wb.close()

                # Import into clean workspace ws-dst (fresh SQLite DB) via unified dispatch
                _, url_dst = _upgrade_fresh_sqlite(root, filename="v1_dst.db")
                engine_dst = db_session.create_db_engine(url_dst)
                try:
                    _seed_workspaces(engine_dst, "ws-dst")
                    with db_session.open_workspace_session(engine_dst, "ws-dst") as s_dst:
                        stats1 = xlsx_io.import_workbook(out_xlsx, s_dst, overwrite_existing=False)
                        self.assertEqual(stats1["people_imported"], 2)
                        self.assertEqual(stats1["channels_imported"], 6)
                        self.assertEqual(stats1["occasions_imported"], 3)
                        self.assertEqual(stats1["directory_imported"], 2)

                        # Re-import with overwrite_existing=False is idempotent
                        stats2 = xlsx_io.import_workbook(out_xlsx, s_dst, overwrite_existing=False)
                        self.assertEqual(stats2["people_imported"], 0)
                        self.assertEqual(stats2["people_skipped"], 2)
                        self.assertEqual(stats2["directory_imported"], 0)
                        self.assertEqual(stats2["directory_skipped"], 2)
                        self.assertEqual(stats2["channels_imported"], 0)
                        self.assertEqual(stats2["occasions_imported"], 0)

                        # Verify 100% fidelity on ws-dst
                        p1_dst = s_dst.scalars(select(Person).where(Person.id == "P-001")).one()
                        self.assertEqual(p1_dst.name, "Jordan Kim")
                        self.assertEqual(p1_dst.salutation_name, "Jordan")
                        self.assertEqual(p1_dst.private_notes, "Prefers concise updates")
                        self.assertEqual(p1_dst.private_notes_url, "https://notes.example.org/jordan")
                        self.assertEqual(p1_dst.address_source, "Gmail")
                        self.assertEqual(p1_dst.address_source_url, "https://mail.google.com/mail/u/0/#inbox/src1")
                        self.assertEqual(p1_dst.evidence, "3 threads")
                        self.assertEqual(p1_dst.evidence_url, "https://mail.google.com/mail/u/0/#search/jordan")
                        self.assertEqual(p1_dst.keep_in_touch_days, 90)
                        self.assertEqual(p1_dst.last_contacted_at, contacted_ts)
                        self.assertEqual(
                            json.loads(p1_dst.extra_links_json),
                            {
                                "geography": "https://maps.example.org/boston",
                                "custom ref": "https://example.org/jordan-paper",
                            },
                        )
                        self.assertEqual(
                            json.loads(p1_dst.extra_comments_json),
                            {
                                "private notes": "Verified office move in Oct.",
                                "holiday note idea": "Mention the keynote talk.",
                            },
                        )

                        p2_dst = s_dst.scalars(select(Person).where(Person.id == "P-002")).one()
                        self.assertEqual(p2_dst.geography, "")
                        self.assertEqual(
                            json.loads(p2_dst.extra_links_json),
                            {"geography": "https://maps.example.org/morgan"},
                        )
                        self.assertEqual(p2_dst.private_notes, "")
                        self.assertEqual(p2_dst.private_notes_url, "https://notes.example.org/morgan-only-link")
                        self.assertTrue(p2_dst.is_placeholder)

                        channels_dst = {
                            (c.channel_type, c.label, c.value, c.is_primary, c.verified, c.source)
                            for c in s_dst.scalars(
                                select(PersonChannel).where(PersonChannel.person_id == "P-001")
                            ).all()
                        }
                        self.assertEqual(len(channels_dst), 6)
                        self.assertIn(("email", "work", "jordan@example.edu", True, True, "Gmail"), channels_dst)
                        self.assertIn(("email", "personal", "jordan.home@example.com", False, False, "Card"), channels_dst)
                        self.assertIn(("phone", "mobile", "+1-555-0100", False, True, "Directory"), channels_dst)
                        self.assertIn(("postal", "office", "100 Harbor Way, Boston, MA", False, False, "Website"), channels_dst)

                        occasions_dst = {
                            (o.occasion_type, o.label, o.raw_date, o.month, o.day, o.year, o.recurrence, o.notes)
                            for o in s_dst.scalars(
                                select(OccasionDate).where(OccasionDate.person_id == "P-001")
                            ).all()
                        }
                        self.assertEqual(
                            occasions_dst,
                            {
                                ("birthday", "Birthday", "1985-04-12", 4, 12, 1985, "annual", "Likes handwritten cards"),
                                ("work_anniversary", "Lab founding", "09-15", 9, 15, None, "annual", ""),
                                ("follow_up", "Spring follow-up", "2027-03-01", 3, 1, 2027, "none", "Check conference schedule"),
                            },
                        )

                        d1_dst = s_dst.scalars(select(DirectoryEntry).where(DirectoryEntry.id == "DIR-001")).one()
                        self.assertEqual(d1_dst.promoted_person_id, "P-001")
                        self.assertEqual(d1_dst.linkedin_url, "https://www.linkedin.com/in/jordankim")
                        self.assertEqual(json.loads(d1_dst.extra_links_json), {"organization": "https://harbor.example.edu"})
                        self.assertEqual(json.loads(d1_dst.extra_comments_json), {"organization": "Department chair"})

                        d2_dst = s_dst.scalars(select(DirectoryEntry).where(DirectoryEntry.id == "DIR-002")).one()
                        self.assertIsNone(d2_dst.promoted_person_id)
                        self.assertEqual(
                            json.loads(d2_dst.extra_links_json),
                            {"extra profile": "https://coastal.example.org/taylor"},
                        )
                        self.assertEqual(json.loads(d2_dst.extra_comments_json), {"extra note": "Met at symposium"})

                        # Overwrite re-import updates without duplicating channels or occasions
                        stats3 = xlsx_io.import_workspace_workbook(out_xlsx, s_dst, overwrite_existing=True)
                        self.assertEqual(stats3["people_updated"], 2)
                        self.assertEqual(stats3["directory_updated"], 2)
                        self.assertEqual(len(s_dst.scalars(select(PersonChannel)).all()), 6)
                        self.assertEqual(len(s_dst.scalars(select(OccasionDate)).all()), 3)
                finally:
                    engine_dst.dispose()
            finally:
                engine.dispose()

    def test_legacy_contacts_sheet_and_directory_header_aliases(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, url = _upgrade_fresh_sqlite(root)
            engine = db_session.create_db_engine(url)
            try:
                _seed_workspaces(engine, "ws-legacy")

                wb = openpyxl.Workbook()
                ws = wb.active
                ws.title = "Contacts"
                headers = [
                    "Contact", "Circle", "History together", "Holiday note idea",
                    "Email to verify", "Address source", "Dear…", "Private notes",
                    "January conversation (private)", "Geography clue", "Affiliation in source",
                    "Position in export", "Evidence", "Connected", "Latest sample",
                    "Email record", "Profile", "ID", "Sent on", "Follow up", "Birthday",
                ]
                for idx, h in enumerate(headers, start=2):
                    ws.cell(4, idx, h)
                vals = [
                    "Samira Chen", "Mentors", "2023 conference", "Ask about book launch",
                    "samira@example.org", "Gmail", "Samira", "Prefers morning email",
                    "Lunch in April", "Seattle, WA", "Pacific Labs",
                    "Chief Scientist", "4 threads", "2023-01-15", "2025-10-01",
                    "Thread", "LinkedIn", "LEG-01", "2025-12-20", "2026-04-15", "May 8",
                ]
                for offset, v in enumerate(vals):
                    ws.cell(5, 2 + offset, v)
                ws.cell(5, 5).comment = Comment("Alternate: congratulate on award.", "Author")
                ws.cell(5, 17).hyperlink = "https://mail.google.com/mail/u/0/#all/samira1"
                ws.cell(5, 18).hyperlink = "https://www.linkedin.com/in/samirachen"

                ws_dir = wb.create_sheet("Directory")
                dir_headers = [
                    "Contact", "Status at import", "Organization", "Role at export",
                    "Connected", "Messages (out/in)", "Endorsements", "LinkedIn", "Export email", "ID",
                ]
                for idx, h in enumerate(dir_headers, start=2):
                    ws_dir.cell(4, idx, h)
                ws_dir.cell(5, 2, "Devon Ortiz")
                ws_dir.cell(5, 3, "Directory only")
                ws_dir.cell(5, 4, "Northwind Co")
                ws_dir.cell(5, 5, "Director")
                ws_dir.cell(5, 6, "2022-07-01")
                ws_dir.cell(5, 7, "2 / 3")
                ws_dir.cell(5, 8, "1 / 2")
                ws_dir.cell(5, 9, "Profile").hyperlink = "https://www.linkedin.com/in/devonortiz"
                ws_dir.cell(5, 10, "devon@example.com")
                ws_dir.cell(5, 11, "DIR-LEG-1")

                legacy_xlsx = root / "legacy.xlsx"
                wb.save(str(legacy_xlsx))
                wb.close()

                with db_session.open_workspace_session(engine, "ws-legacy") as s:
                    stats = xlsx_io.import_workspace_workbook(legacy_xlsx, s)
                    self.assertEqual(stats["people_imported"], 1)
                    self.assertEqual(stats["directory_imported"], 1)
                    self.assertEqual(stats["channels_imported"], 3)
                    self.assertEqual(stats["occasions_imported"], 2)

                    p = s.scalars(select(Person).where(Person.id == "LEG-01")).one()
                    self.assertEqual(p.name, "Samira Chen")
                    self.assertEqual(
                        json.loads(p.extra_comments_json),
                        {"holiday note idea": "Alternate: congratulate on award."},
                    )

                    d = s.scalars(select(DirectoryEntry).where(DirectoryEntry.id == "DIR-LEG-1")).one()
                    self.assertEqual(d.messages_out_in, "2 / 3")
                    self.assertEqual(d.endorsements, "1 / 2")
                    self.assertEqual(d.linkedin_url, "https://www.linkedin.com/in/devonortiz")
                    self.assertEqual(d.export_email, "devon@example.com")
            finally:
                engine.dispose()

    def test_prototype_directory_import_without_id_column(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = "Contacts"
            ws.append(["Contact", "Email"])
            ws.append(["Alex Rivera", "alex@example.org"])
            ws_dir = wb.create_sheet("Directory")
            ws_dir.append(["Contact", "Organization", "Profile"])
            ws_dir.append(["Devon Ortiz", "Northwind Co", "LinkedIn"])
            ws_dir.cell(2, 3).hyperlink = "https://www.linkedin.com/in/devonortiz"

            proto_xlsx = root / "proto_no_dir_id.xlsx"
            wb.save(str(proto_xlsx))
            wb.close()

            proto_db_path = root / "proto.db"
            stats = xlsx_io.import_workbook(proto_xlsx, proto_db_path)
            self.assertEqual(stats["contacts_imported"], 1)
            self.assertEqual(stats["directory_imported"], 1)
            with proto_db.connect(proto_db_path) as conn:
                row = conn.execute("SELECT id, name, linkedin_url FROM directory").fetchone()
            self.assertIsNotNone(row)
            assert row is not None
            self.assertEqual(row["id"], "DIR00002")
            self.assertEqual(row["name"], "Devon Ortiz")
            self.assertEqual(row["linkedin_url"], "https://www.linkedin.com/in/devonortiz")

    def test_cross_ipd_migrated_prototype_to_xlsx_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proto_data = root / "proto_data"
            proto_db_path = proto_data / "db" / "perennote.db"
            proto_db.init_db(proto_db_path)
            (proto_data / "assets").mkdir(parents=True, exist_ok=True)
            (proto_data / "assets" / "signature.png").write_bytes(TINY_PNG)
            profile_path = proto_data / "profile.json"
            profile_path.write_text(json.dumps(SYNTHETIC_PROFILE), encoding="utf-8")

            # Seed rich synthetic prototype records
            proto_db.create_contact(
                proto_db_path,
                {
                    "id": "PN0101",
                    "name": "Avery Brooks",
                    "wave": "A",
                    "circle": "Collaborators",
                    "history": "Co-authored 2024 RFC",
                    "note_idea": "Specific · Ask about autumn release",
                    "note_idea_comment": "Alternate: mention sailboat race",
                    "email": "avery@example.org",
                    "email_verified": True,
                    "address_source": "Direct email",
                    "address_source_url": "https://mail.google.com/mail/u/0/#inbox/avery",
                    "salutation_name": "Avery",
                    "decision": "Sent",
                    "private_notes": "Prefers short notes",
                    "private_notes_url": "https://notes.example.org/avery",
                    "followup_plan": "Q2 catchup",
                    "geography": "Denver, CO",
                    "affiliation": "Summit Labs",
                    "position": "Staff Engineer",
                    "evidence": "5 threads",
                    "evidence_url": "https://mail.google.com/mail/u/0/#search/avery",
                    "connected_date": "2022-05-10",
                    "latest_sample": "2025-11-15",
                    "gmail_url": "https://mail.google.com/mail/u/0/#all/avery-thread",
                    "linkedin_url": "https://www.linkedin.com/in/averybrooks",
                    "birthday": "1988-07-22",
                    "sent_on": "2025-12-18",
                    "follow_up_date": "2026-04-01",
                },
            )
            with proto_db.connect(proto_db_path) as conn:
                conn.execute(
                    "UPDATE contacts SET extra_links_json = ?, extra_comments_json = ? WHERE id = ?",
                    (
                        json.dumps({"geography": "https://maps.example.org/denver"}),
                        json.dumps({"affiliation": "Promoted in 2025"}),
                        "PN0101",
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO directory (
                        id, name, status_at_import, organization, role_at_export,
                        connected_date, messages_out_in, endorsements, linkedin_url,
                        export_email, promoted_contact_id, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        "DIR-P1",
                        "Avery Brooks",
                        "Promoted",
                        "Summit Labs",
                        "Staff Engineer",
                        "2022-05-10",
                        "6 / 5",
                        "3 / 2",
                        "https://www.linkedin.com/in/averybrooks",
                        "avery@example.org",
                        "PN0101",
                        proto_db.now_utc_iso(),
                    ),
                )
            proto_db.insert_sent_message(
                proto_db_path,
                {
                    "contact_id": "PN0101",
                    "slug": "holidays-avery",
                    "template": "holiday-classic",
                    "from": "alex@example.org",
                    "to": "Avery Brooks <avery@example.org>",
                    "bcc": ["alex.archive@example.org"],
                    "subject": "Season's Greetings",
                    "status": "sent",
                    "eml_file": "20251218-live-avery.eml",
                },
            )

            # Step 1: Migrate prototype DB using 40jut-saz48's migrator
            v1_db_path = root / "v1_migrated.db"
            mig_stats = migrate_proto.migrate_prototype(
                proto_db_path,
                source_profile=profile_path,
                target_db=v1_db_path,
            )
            migrated_wid = mig_stats["workspace_id"]

            # Step 2: Export migrated workspace to .xlsx and re-import into a fresh workspace DB
            engine = db_session.create_db_engine(f"sqlite:///{v1_db_path}")
            _, clean_url = _upgrade_fresh_sqlite(root, filename="v1_clean.db")
            engine_clean = db_session.create_db_engine(clean_url)
            try:
                _seed_workspaces(engine_clean, "ws-reimported")
                roundtrip_xlsx = root / "migrated_export.xlsx"

                with db_session.open_workspace_session(engine, migrated_wid) as s_mig:
                    xlsx_io.export_workspace_workbook(s_mig, roundtrip_xlsx)
                    src_people = {p.id: p for p in s_mig.scalars(select(Person)).all()}
                    src_channels = {
                        (c.person_id, c.channel_type, c.label, c.value, c.is_primary, c.verified, c.source)
                        for c in s_mig.scalars(select(PersonChannel)).all()
                    }
                    src_occasions = {
                        (o.person_id, o.occasion_type, o.label, o.raw_date, o.month, o.day, o.year, o.recurrence)
                        for o in s_mig.scalars(select(OccasionDate)).all()
                    }
                    src_dirs = {d.id: d for d in s_mig.scalars(select(DirectoryEntry)).all()}

                with db_session.open_workspace_session(engine_clean, "ws-reimported") as s_new:
                    xlsx_io.import_workspace_workbook(roundtrip_xlsx, s_new)
                    dst_people = {p.id: p for p in s_new.scalars(select(Person)).all()}
                    dst_channels = {
                        (c.person_id, c.channel_type, c.label, c.value, c.is_primary, c.verified, c.source)
                        for c in s_new.scalars(select(PersonChannel)).all()
                    }
                    dst_occasions = {
                        (o.person_id, o.occasion_type, o.label, o.raw_date, o.month, o.day, o.year, o.recurrence)
                        for o in s_new.scalars(select(OccasionDate)).all()
                    }
                    dst_dirs = {d.id: d for d in s_new.scalars(select(DirectoryEntry)).all()}

                self.assertEqual(set(src_people.keys()), set(dst_people.keys()))
                sp, dp = src_people["PN0101"], dst_people["PN0101"]
                for field in (
                    "name",
                    "salutation_name",
                    "circle",
                    "history",
                    "private_notes",
                    "private_notes_url",
                    "followup_plan",
                    "geography",
                    "affiliation",
                    "position",
                    "address_source",
                    "address_source_url",
                    "evidence",
                    "evidence_url",
                    "connected_date",
                    "latest_sample",
                ):
                    self.assertEqual(getattr(sp, field), getattr(dp, field), f"Mismatch on {field}")
                self.assertEqual(json.loads(sp.extra_links_json), json.loads(dp.extra_links_json))
                self.assertEqual(json.loads(sp.extra_comments_json), json.loads(dp.extra_comments_json))
                self.assertEqual(src_channels, dst_channels)
                self.assertEqual(src_occasions, dst_occasions)

                self.assertEqual(set(src_dirs.keys()), set(dst_dirs.keys()))
                sd, dd = src_dirs["DIR-P1"], dst_dirs["DIR-P1"]
                self.assertEqual(sd.name, dd.name)
                self.assertEqual(sd.linkedin_url, dd.linkedin_url)
                self.assertEqual(sd.promoted_person_id, dd.promoted_person_id)
                self.assertEqual(sd.messages_out_in, dd.messages_out_in)
                self.assertEqual(sd.endorsements, dd.endorsements)
            finally:
                engine_clean.dispose()
                engine.dispose()

    def test_cross_workspace_xlsx_import_avoids_global_pk_collision_and_remaps_promoted_id(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, url = _upgrade_fresh_sqlite(root)
            engine = db_session.create_db_engine(url)
            try:
                long_wid = "ws-" + ("x" * 122)  # 125 chars (fits String(128), exceeds with -ROW0002 suffix)
                _seed_workspaces(engine, "ws-a", "ws-b", "ws-c", long_wid)

                with db_session.open_workspace_session(engine, "ws-a") as s_a:
                    s_a.add(
                        Person(
                            id="P-001",
                            workspace_id="ws-a",
                            name="Jordan Kim",
                            salutation_name="Jordan",
                            circle="Peers",
                            extra_links_json=json.dumps({"ref": "https://example.org/ref"}),
                            extra_comments_json=json.dumps({"contact": "Check travel"}),
                        )
                    )
                    s_a.flush()
                    s_a.add(
                        PersonChannel(
                            workspace_id="ws-a",
                            person_id="P-001",
                            channel_type="email",
                            label="work",
                            value="jordan@example.edu",
                            is_primary=True,
                            verified=True,
                        )
                    )
                    s_a.add(
                        OccasionDate(
                            workspace_id="ws-a",
                            person_id="P-001",
                            occasion_type="birthday",
                            label="Birthday",
                            raw_date="1985-04-12",
                            month=4,
                            day=12,
                            year=1985,
                            recurrence="annual",
                        )
                    )
                    s_a.add(
                        DirectoryEntry(
                            id="DIR-001",
                            workspace_id="ws-a",
                            name="Jordan Kim",
                            organization="Harbor Lab",
                            linkedin_url="https://www.linkedin.com/in/jordankim",
                            promoted_person_id="P-001",
                        )
                    )
                    s_a.commit()
                    out_xlsx = root / "ws_a_export.xlsx"
                    xlsx_io.export_workspace_workbook(s_a, out_xlsx)

                # Import ws-a's workbook into ws-b in the SAME multi-tenant DB
                with db_session.open_workspace_session(engine, "ws-b") as s_b:
                    stats1 = xlsx_io.import_workspace_workbook(out_xlsx, s_b, overwrite_existing=False)
                    self.assertEqual(stats1["people_imported"], 1)
                    self.assertEqual(stats1["directory_imported"], 1)
                    self.assertEqual(stats1["channels_imported"], 1)
                    self.assertEqual(stats1["occasions_imported"], 1)

                    p_b = s_b.scalars(select(Person)).one()
                    d_b = s_b.scalars(select(DirectoryEntry)).one()
                    self.assertNotEqual(p_b.id, "P-001")
                    self.assertNotEqual(d_b.id, "DIR-001")
                    self.assertEqual(d_b.promoted_person_id, p_b.id)
                    self.assertEqual(p_b.name, "Jordan Kim")
                    self.assertEqual(len(s_b.scalars(select(PersonChannel)).all()), 1)
                    self.assertEqual(len(s_b.scalars(select(OccasionDate)).all()), 1)

                    # Re-import with overwrite_existing=False is idempotent
                    stats2 = xlsx_io.import_workspace_workbook(out_xlsx, s_b, overwrite_existing=False)
                    self.assertEqual(stats2["people_imported"], 0)
                    self.assertEqual(stats2["people_skipped"], 1)
                    self.assertEqual(stats2["directory_imported"], 0)
                    self.assertEqual(stats2["directory_skipped"], 1)

                    # Re-import with overwrite_existing=True updates in place without duplicating
                    stats3 = xlsx_io.import_workspace_workbook(out_xlsx, s_b, overwrite_existing=True)
                    self.assertEqual(stats3["people_updated"], 1)
                    self.assertEqual(stats3["directory_updated"], 1)
                    self.assertEqual(len(s_b.scalars(select(Person)).all()), 1)
                    self.assertEqual(len(s_b.scalars(select(DirectoryEntry)).all()), 1)
                    self.assertEqual(len(s_b.scalars(select(PersonChannel)).all()), 1)
                    self.assertEqual(len(s_b.scalars(select(OccasionDate)).all()), 1)
                    d_b_after = s_b.scalars(select(DirectoryEntry)).one()
                    self.assertEqual(d_b_after.promoted_person_id, p_b.id)

                    # Directory-only workbook referencing raw P-001 remaps to ws-b's scoped person ID
                    dir_only_xlsx = root / "dir_only.xlsx"
                    wb_dir = openpyxl.Workbook()
                    ws_d = wb_dir.active
                    ws_d.title = "Directory"
                    ws_d.append(["ID", "Contact", "Promoted Person ID"])
                    ws_d.append(["DIR-002", "Jordan Kim (Dir Only)", "P-001"])
                    wb_dir.save(str(dir_only_xlsx))
                    wb_dir.close()
                    stats_dir = xlsx_io.import_workspace_workbook(dir_only_xlsx, s_b)
                    self.assertEqual(stats_dir["directory_imported"], 1)
                    d2_b = s_b.scalars(
                        select(DirectoryEntry).where(DirectoryEntry.name == "Jordan Kim (Dir Only)")
                    ).one()
                    self.assertEqual(d2_b.promoted_person_id, p_b.id)

                # Confirm ws-a rows are completely untouched
                with db_session.open_workspace_session(engine, "ws-a") as s_a:
                    p_a = s_a.scalars(select(Person)).one()
                    d_a = s_a.scalars(select(DirectoryEntry)).one()
                    self.assertEqual(p_a.id, "P-001")
                    self.assertEqual(d_a.id, "DIR-001")
                    self.assertEqual(d_a.promoted_person_id, "P-001")

                # scope_new_ids=True (hosted mode) always scopes even globally unused raw IDs
                uniq_xlsx = root / "unique_ids.xlsx"
                wb_u = openpyxl.Workbook()
                ws_up = wb_u.active
                ws_up.title = "People"
                ws_up.append(["ID", "Contact"])
                ws_up.append(["UNIQUE-P-99", "Riley Patel"])
                ws_ud = wb_u.create_sheet("Directory")
                ws_ud.append(["ID", "Contact", "Promoted Person ID"])
                ws_ud.append(["UNIQUE-DIR-99", "Riley Patel", "UNIQUE-P-99"])
                wb_u.save(str(uniq_xlsx))
                wb_u.close()
                with db_session.open_workspace_session(engine, "ws-c") as s_c:
                    stats_c = xlsx_io.import_workspace_workbook(uniq_xlsx, s_c, scope_new_ids=True)
                    self.assertEqual(stats_c["people_imported"], 1)
                    self.assertEqual(stats_c["directory_imported"], 1)
                    p_c = s_c.scalars(select(Person)).one()
                    d_c = s_c.scalars(select(DirectoryEntry)).one()
                    self.assertNotEqual(p_c.id, "UNIQUE-P-99")
                    self.assertNotEqual(d_c.id, "UNIQUE-DIR-99")
                    self.assertEqual(d_c.promoted_person_id, p_c.id)

                # Long workspace ID without ID column produces valid <=128 char primary keys
                no_id_xlsx = root / "no_id.xlsx"
                wb_n = openpyxl.Workbook()
                ws_np = wb_n.active
                ws_np.title = "People"
                ws_np.append(["Contact"])
                ws_np.append(["Casey Nguyen"])
                ws_nd = wb_n.create_sheet("Directory")
                ws_nd.append(["Contact"])
                ws_nd.append(["Casey Nguyen"])
                wb_n.save(str(no_id_xlsx))
                wb_n.close()
                with db_session.open_workspace_session(engine, long_wid) as s_l:
                    stats_l = xlsx_io.import_workspace_workbook(no_id_xlsx, s_l)
                    self.assertEqual(stats_l["people_imported"], 1)
                    self.assertEqual(stats_l["directory_imported"], 1)
                    p_l = s_l.scalars(select(Person)).one()
                    d_l = s_l.scalars(select(DirectoryEntry)).one()
                    self.assertLessEqual(len(p_l.id), 128)
                    self.assertLessEqual(len(d_l.id), 128)
            finally:
                engine.dispose()


class TestSoloBackupPruningAndSecurity(unittest.TestCase):
    def _init_git_repo(self, data_dir: Path) -> None:
        (data_dir / ".gitignore").write_text(
            "db/*.db\ndb/*.db-wal\ndb/*.db-shm\n.backup.lock\n.dispatch.lock\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "-C", str(data_dir), "init", "-b", "main"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(data_dir), "config", "user.email", "test@example.org"], check=True)
        subprocess.run(["git", "-C", str(data_dir), "config", "user.name", "Test User"], check=True)

    def test_v1_backup_prunes_transient_jobs_keeps_ddl_and_live_db_excludes_media_and_keys(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_dir = root / "data"
            paths = cfg_mod.PerennotePaths.from_data_dir(data_dir)
            paths.ensure_dirs()
            self._init_git_repo(data_dir)

            # Initialize v1.0.0 schema at paths.db_path
            url = f"sqlite:///{paths.db_path}"
            alembic_command.upgrade(_make_alembic_config(url), "head")
            engine = db_session.create_db_engine(url)
            ring = crypto_mod.KeyRing(keys={"v1": os.urandom(32)}, active_version="v1")

            try:
                _seed_workspaces(engine, "ws-solo")
                with db_session.open_workspace_session(engine, "ws-solo") as s:
                    s.add(Person(id="P-BACKUP", workspace_id="ws-solo", name="Robin Patel"))
                    _add_encrypted_smtp_cred(
                        s,
                        cred_id="cred-enc-1",
                        key_ring=ring,
                        payload={
                            "host": "smtp.example.org",
                            "port": 587,
                            "username": "robin@example.org",
                            "password": "super-secret-backup-pw",
                            "tls_mode": "starttls",
                        },
                    )
                    s.add(
                        BackgroundJob(
                            id="bg-1",
                            workspace_id="ws-solo",
                            job_type="render_png",
                            status="queued",
                            payload_json='{"draft":"d1"}',
                        )
                    )
                    s.add(
                        GenerationJob(
                            id="gen-1",
                            workspace_id="ws-solo",
                            status="running",
                            request_json='{"prompt":"draft"}',
                        )
                    )
                    s.commit()

                # Place media files and *.key files inside data_dir
                (data_dir / "assets").mkdir(exist_ok=True)
                (data_dir / "assets" / "signature.png").write_bytes(TINY_PNG)
                (data_dir / "assets" / "master.key").write_text("do-not-commit", encoding="utf-8")
                (data_dir / "root.key").write_text("do-not-commit", encoding="utf-8")
                (data_dir / "media" / "ws-solo").mkdir(parents=True, exist_ok=True)
                (data_dir / "media" / "ws-solo" / "photo.png").write_bytes(TINY_PNG)
                (data_dir / "media" / "ws-solo" / "nested.key").write_text("do-not-commit", encoding="utf-8")

                # 1. Default backup (include_media=False)
                res1 = backup_mod.backup_data_repo(paths, push=False)
                self.assertTrue(res1["ok"])
                self.assertTrue(res1["committed"])
                self.assertFalse(res1["include_media"])

                sql_path = paths.snapshots_dir / "db-dump.sql"
                dump1 = sql_path.read_text(encoding="utf-8")
                self.assertNotIn("super-secret-backup-pw", dump1)
                self.assertNotIn("bg-1", dump1)
                self.assertNotIn("gen-1", dump1)
                self.assertIn("CREATE TABLE background_jobs", dump1)
                self.assertIn("CREATE TABLE generation_jobs", dump1)

                # Deterministic dump check
                res1_repeat = backup_mod.backup_data_repo(paths, push=False)
                self.assertFalse(res1_repeat["committed"])
                self.assertEqual(sql_path.read_text(encoding="utf-8"), dump1)

                # Live DB still has its background_jobs and generation_jobs rows intact
                with db_session.open_workspace_session(engine, "ws-solo") as s:
                    self.assertEqual(len(s.scalars(select(BackgroundJob)).all()), 1)
                    self.assertEqual(len(s.scalars(select(GenerationJob)).all()), 1)

                # SQL restore rebuilds a valid schema with people + credentials + empty job tables
                restored_db = root / "restored_v1.db"
                rconn = sqlite3.connect(str(restored_db))
                try:
                    rconn.executescript(dump1)
                    self.assertEqual(rconn.execute("SELECT COUNT(*) FROM people").fetchone()[0], 1)
                    self.assertEqual(
                        rconn.execute("SELECT COUNT(*) FROM workspace_credentials").fetchone()[0], 1
                    )
                    self.assertEqual(rconn.execute("SELECT COUNT(*) FROM background_jobs").fetchone()[0], 0)
                    self.assertEqual(rconn.execute("SELECT COUNT(*) FROM generation_jobs").fetchone()[0], 0)
                finally:
                    rconn.close()

                # Git tracking excludes media/ and ALL *.key files by default
                tracked_default = subprocess.run(
                    ["git", "-C", str(data_dir), "ls-files"],
                    check=True,
                    text=True,
                    capture_output=True,
                ).stdout.splitlines()
                self.assertIn("snapshots/db-dump.sql", tracked_default)
                self.assertIn("assets/signature.png", tracked_default)
                self.assertFalse(any(p.startswith("media/") for p in tracked_default))
                self.assertFalse(any(p.endswith(".key") for p in tracked_default))

                # 2. Opt-in include_media=True tracks media/ while STILL excluding all *.key files
                res2 = backup_mod.backup_data_repo(paths, push=False, include_media=True)
                self.assertTrue(res2["ok"])
                self.assertTrue(res2["committed"])
                self.assertTrue(res2["include_media"])

                tracked_with_media = subprocess.run(
                    ["git", "-C", str(data_dir), "ls-files"],
                    check=True,
                    text=True,
                    capture_output=True,
                ).stdout.splitlines()
                self.assertIn("media/ws-solo/photo.png", tracked_with_media)
                self.assertFalse(any(p.endswith(".key") for p in tracked_with_media))
            finally:
                engine.dispose()

    def test_backup_fails_closed_on_plaintext_credentials_before_writing_or_committing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_dir = root / "data"
            paths = cfg_mod.PerennotePaths.from_data_dir(data_dir)
            paths.ensure_dirs()
            self._init_git_repo(data_dir)

            url = f"sqlite:///{paths.db_path}"
            alembic_command.upgrade(_make_alembic_config(url), "head")
            engine = db_session.create_db_engine(url)
            try:
                _seed_workspaces(engine, "ws-bad")
                with db_session.open_workspace_session(engine, "ws-bad") as s:
                    s.add(
                        WorkspaceCredential(
                            id="cred-plaintext",
                            workspace_id="ws-bad",
                            purpose="smtp",
                            key_version="v1",
                            ciphertext='{"host":"smtp.example.org","password":"LEAKED-PLAINTEXT-PW"}',
                        )
                    )
                    s.commit()

                sql_path = paths.snapshots_dir / "db-dump.sql"
                with self.assertRaises(backup_mod.BackupSecurityError) as ctx:
                    backup_mod.backup_data_repo(paths, push=False)
                self.assertNotIn("LEAKED-PLAINTEXT-PW", str(ctx.exception))
                self.assertFalse(sql_path.exists())

                # Verify no git commit was created
                rev = subprocess.run(
                    ["git", "-C", str(data_dir), "rev-parse", "--verify", "HEAD"],
                    capture_output=True,
                    text=True,
                )
                self.assertNotEqual(rev.returncode, 0)
            finally:
                engine.dispose()

    def test_backup_succeeds_on_prototype_sqlite_database(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_dir = root / "data"
            paths = cfg_mod.PerennotePaths.from_data_dir(data_dir)
            paths.ensure_dirs()
            self._init_git_repo(data_dir)

            proto_db.init_db(paths.db_path)
            proto_db.create_contact(paths.db_path, {"id": "PN9999", "name": "Quinn Park", "wave": "A"})
            (data_dir / "media").mkdir(exist_ok=True)
            (data_dir / "media" / "pic.png").write_bytes(TINY_PNG)
            (data_dir / "secret.key").write_text("top-secret", encoding="utf-8")

            res = backup_mod.backup_data_repo(paths, push=False)
            self.assertTrue(res["ok"])
            self.assertTrue(res["committed"])

            restored = root / "restored_proto.db"
            proto_db.restore_from_sql(paths.snapshots_dir / "db-dump.sql", restored)
            contact = proto_db.get_contact(restored, "PN9999")
            self.assertIsNotNone(contact)
            assert contact is not None
            self.assertEqual(contact["name"], "Quinn Park")

            tracked = subprocess.run(
                ["git", "-C", str(data_dir), "ls-files"],
                check=True,
                text=True,
                capture_output=True,
            ).stdout.splitlines()
            self.assertIn("snapshots/db-dump.sql", tracked)
            self.assertNotIn("media/pic.png", tracked)
            self.assertNotIn("secret.key", tracked)

    def test_dump_pruned_sql_preserves_rows_when_path_contains_uri_special_chars(self) -> None:
        with tempfile.TemporaryDirectory(prefix="dir?q=1#hash_") as td:
            root = Path(td)
            db_path = root / "perennote.db"
            proto_db.init_db(db_path)
            proto_db.create_contact(db_path, {"id": "PN8888", "name": "Casey Lin", "wave": "A"})

            sql_out = root / "snapshots" / "db-dump.sql"
            backup_mod.dump_pruned_sql(db_path, sql_out)
            dump_text = sql_out.read_text(encoding="utf-8")
            self.assertIn("PN8888", dump_text)
            self.assertIn("Casey Lin", dump_text)


if __name__ == "__main__":
    unittest.main()
