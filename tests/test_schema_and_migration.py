"""Tests for Perennote v1.0.0 schema, tenant isolation, AEAD crypto, and prototype migration."""

from __future__ import annotations

import base64
import io
import json
import os
import sqlite3
import stat
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path

from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig
from sqlalchemy import delete, func, inspect, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import aliased

REPO_DIR = Path(__file__).resolve().parent.parent
if str(REPO_DIR) not in sys.path:
    sys.path.insert(0, str(REPO_DIR))

from perennote import cli as cli_mod  # noqa: E402
from perennote import config as cfg_mod  # noqa: E402
from perennote import crypto as crypto_mod  # noqa: E402
from perennote import db as proto_db  # noqa: E402
from perennote import db_session  # noqa: E402
from perennote import migrate_proto  # noqa: E402
from perennote.models import (  # noqa: E402
    ALL_TABLES,
    TENANT_SCOPED_TABLES,
    BackgroundJob,
    Campaign,
    CampaignItem,
    CardDraft,
    DirectoryEntry,
    GenerationJob,
    Household,
    Interaction,
    InteractionParticipant,
    MediaAsset,
    OccasionDate,
    Person,
    PersonChannel,
    ScheduledJob,
    SentMessage,
    Signer,
    SignerGroup,
    SignerGroupMember,
    UserMembership,
    Workspace,
    WorkspaceCredential,
    utc_now,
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


class TestAlembicAndSchema(unittest.TestCase):
    def test_alembic_upgrade_downgrade_and_all_tables_and_pragmas(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "schema_test.db"
            url = f"sqlite:///{db_path}"
            cfg = _make_alembic_config(url)

            alembic_command.upgrade(cfg, "head")
            engine = db_session.create_db_engine(url)
            try:
                tables = set(inspect(engine).get_table_names())
                self.assertEqual(len(TENANT_SCOPED_TABLES), 22)
                self.assertEqual(len(ALL_TABLES), 23)
                for table_name in ALL_TABLES:
                    self.assertIn(table_name, tables)

                with engine.connect() as conn:
                    fk_on = conn.execute(text("PRAGMA foreign_keys")).scalar()
                    journal_mode = conn.execute(text("PRAGMA journal_mode")).scalar()
                    busy_timeout = conn.execute(text("PRAGMA busy_timeout")).scalar()
                self.assertEqual(fk_on, 1)
                self.assertEqual(str(journal_mode).lower(), "wal")
                self.assertEqual(busy_timeout, 5000)
            finally:
                engine.dispose()

            alembic_command.downgrade(cfg, "base")
            engine = db_session.create_db_engine(url)
            try:
                remaining = set(inspect(engine).get_table_names()) - {"alembic_version"}
                self.assertEqual(remaining, set())
            finally:
                engine.dispose()

            alembic_command.upgrade(cfg, "head")
            engine = db_session.create_db_engine(url)
            try:
                rebuilt = set(inspect(engine).get_table_names())
                for table_name in ALL_TABLES:
                    self.assertIn(table_name, rebuilt)
            finally:
                engine.dispose()

    def test_composite_fk_blocks_cross_workspace_inserts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            _, url = _upgrade_fresh_sqlite(Path(td))
            engine = db_session.create_db_engine(url)
            try:
                with db_session.open_system_session(engine, reason="test-seed") as s:
                    s.add_all([
                        Workspace(id="ws-a", name="Workspace A", slug="ws-a"),
                        Workspace(id="ws-b", name="Workspace B", slug="ws-b"),
                    ])
                    s.flush()
                    hh_b = Household(id="hh-b", workspace_id="ws-b", name="B Household")
                    p_a = Person(id="p-a", workspace_id="ws-a", name="Alice A")
                    p_b = Person(id="p-b", workspace_id="ws-b", name="Bob B")
                    asset_b = MediaAsset(
                        id="asset-b",
                        workspace_id="ws-b",
                        asset_kind="photo",
                        blob_key="photos/b.jpg",
                    )
                    sg_b = SignerGroup(id="sg-b", workspace_id="ws-b", name="B Signers")
                    camp_b = Campaign(id="camp-b", workspace_id="ws-b", name="B Holidays")
                    s.add_all([hh_b, p_a, p_b, asset_b, sg_b, camp_b])
                    s.commit()

                # Cross-workspace person -> household FK fails
                with self.assertRaises(IntegrityError):
                    with db_session.open_system_session(engine, reason="test-cross-fk") as s:
                        s.add(Person(id="p-bad", workspace_id="ws-a", household_id="hh-b", name="Bad"))
                        s.commit()

                # Cross-workspace signer -> media_asset FK fails
                with self.assertRaises(IntegrityError):
                    with db_session.open_system_session(engine, reason="test-cross-fk") as s:
                        s.add(
                            Signer(
                                id="sig-bad",
                                workspace_id="ws-a",
                                display_name="Bad Signer",
                                signature_media_asset_id="asset-b",
                            )
                        )
                        s.commit()

                # Cross-workspace card_draft -> signer_group FK fails
                with self.assertRaises(IntegrityError):
                    with db_session.open_system_session(engine, reason="test-cross-fk") as s:
                        s.add(
                            CardDraft(
                                id="draft-bad",
                                workspace_id="ws-a",
                                person_id="p-a",
                                household_id=None,
                                signer_group_id="sg-b",
                            )
                        )
                        s.commit()

                # Cross-workspace campaign_item -> campaign FK fails
                with self.assertRaises(IntegrityError):
                    with db_session.open_system_session(engine, reason="test-cross-fk") as s:
                        s.add(
                            CampaignItem(
                                id="ci-bad",
                                workspace_id="ws-a",
                                campaign_id="camp-b",
                                person_id="p-a",
                                household_id=None,
                            )
                        )
                        s.commit()
            finally:
                engine.dispose()

    def test_xor_constraints_and_downstream_columns_and_enums(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            _, url = _upgrade_fresh_sqlite(Path(td))
            engine = db_session.create_db_engine(url)
            try:
                with db_session.open_system_session(engine, reason="test-seed") as s:
                    ws = Workspace(
                        id="ws-1",
                        name="Solo",
                        slug="solo",
                        writing_style_md="Keep notes warm and concise.",
                    )
                    s.add(ws)
                    s.flush()
                    hh = Household(id="hh-1", workspace_id="ws-1", name="Lee Family")
                    person = Person(
                        id="p-1",
                        workspace_id="ws-1",
                        name="Morgan Lee",
                        keep_in_touch_days=90,
                        last_contacted_at=utc_now(),
                        extra_links_json='{"Blog": "https://example.org/blog"}',
                        extra_comments_json='{"History": "Met at seminar"}',
                    )
                    sg = SignerGroup(
                        id="sg-1",
                        workspace_id="ws-1",
                        name="Personal",
                        style_notes_md="Use first-person singular.",
                    )
                    camp = Campaign(id="c-1", workspace_id="ws-1", name="2026 Holidays")
                    membership = UserMembership(
                        id="um-1",
                        workspace_id="ws-1",
                        user_id="owner@example.org",
                        email="owner@example.org",
                        role="owner",
                        is_instance_admin=True,
                    )
                    s.add_all([hh, person, sg, camp, membership])
                    s.commit()

                # campaign_items XOR: both NULL fails
                with self.assertRaises(IntegrityError):
                    with db_session.open_system_session(engine, reason="test-xor") as s:
                        s.add(
                            CampaignItem(
                                id="ci-both-null",
                                workspace_id="ws-1",
                                campaign_id="c-1",
                                person_id=None,
                                household_id=None,
                            )
                        )
                        s.commit()

                # campaign_items XOR: both populated fails
                with self.assertRaises(IntegrityError):
                    with db_session.open_system_session(engine, reason="test-xor") as s:
                        s.add(
                            CampaignItem(
                                id="ci-both-set",
                                workspace_id="ws-1",
                                campaign_id="c-1",
                                person_id="p-1",
                                household_id="hh-1",
                            )
                        )
                        s.commit()

                # card_drafts XOR: both NULL fails
                with self.assertRaises(IntegrityError):
                    with db_session.open_system_session(engine, reason="test-xor") as s:
                        s.add(
                            CardDraft(
                                id="cd-both-null",
                                workspace_id="ws-1",
                                person_id=None,
                                household_id=None,
                            )
                        )
                        s.commit()

                # card_drafts XOR: both populated fails
                with self.assertRaises(IntegrityError):
                    with db_session.open_system_session(engine, reason="test-xor") as s:
                        s.add(
                            CardDraft(
                                id="cd-both-set",
                                workspace_id="ws-1",
                                person_id="p-1",
                                household_id="hh-1",
                            )
                        )
                        s.commit()

                # Valid XOR targets, nullable card_draft_id on scheduled_jobs & sent_messages, and status enums
                with db_session.open_system_session(engine, reason="test-valid") as s:
                    s.add_all([
                        CampaignItem(
                            id="ci-person",
                            workspace_id="ws-1",
                            campaign_id="c-1",
                            person_id="p-1",
                            household_id=None,
                        ),
                        CampaignItem(
                            id="ci-hh",
                            workspace_id="ws-1",
                            campaign_id="c-1",
                            person_id=None,
                            household_id="hh-1",
                        ),
                        CardDraft(
                            id="cd-adhoc",
                            workspace_id="ws-1",
                            campaign_item_id=None,
                            person_id="p-1",
                            household_id=None,
                        ),
                        ScheduledJob(
                            id="sj-stale",
                            workspace_id="ws-1",
                            card_draft_id=None,
                            status="stale_review_required",
                            send_at=utc_now(),
                        ),
                        SentMessage(
                            id="sm-nodraft",
                            workspace_id="ws-1",
                            card_draft_id=None,
                            archive_warning="Archive failed after SMTP accept",
                            sent_at=utc_now(),
                        ),
                        BackgroundJob(
                            id="bj-1",
                            workspace_id="ws-1",
                            job_type="card_png_render",
                            status="timed_out",
                        ),
                        GenerationJob(
                            id="gj-1",
                            workspace_id="ws-1",
                            status="queued",
                        ),
                    ])
                    s.commit()

                # Invalid job status fails check constraint
                with self.assertRaises(IntegrityError):
                    with db_session.open_system_session(engine, reason="test-bad-status") as s:
                        s.add(
                            ScheduledJob(
                                id="sj-bad",
                                workspace_id="ws-1",
                                status="bogus_status",
                                send_at=utc_now(),
                            )
                        )
                        s.commit()
            finally:
                engine.dispose()


class TestWorkspaceScopedSession(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        _, self.url = _upgrade_fresh_sqlite(Path(self._td.name))
        self.engine = db_session.create_db_engine(self.url)
        with db_session.open_system_session(self.engine, reason="seed-two-tenants") as s:
            s.add_all([
                Workspace(id="ws-a", name="Tenant A", slug="tenant-a"),
                Workspace(id="ws-b", name="Tenant B", slug="tenant-b"),
            ])
            s.flush()
            s.add_all([
                Household(id="hh-a1", workspace_id="ws-a", name="A House"),
                Household(id="hh-b1", workspace_id="ws-b", name="B House"),
                Person(id="p-a1", workspace_id="ws-a", name="Alice A", circle="Friends"),
                Person(id="p-a2", workspace_id="ws-a", name="Aaron A", circle="Friends"),
                Person(id="p-b1", workspace_id="ws-b", name="Bob B", circle="Peers"),
                Campaign(id="camp-a", workspace_id="ws-a", name="A Campaign"),
            ])
            s.commit()

    def tearDown(self) -> None:
        self.engine.dispose()
        self._td.cleanup()

    def test_scoped_select_update_delete_flush_and_raw_sql_isolation(self) -> None:
        # 1. Scoped SELECT (direct, column, aggregate, alias, get, Workspace)
        with db_session.open_workspace_session(self.engine, "ws-a") as sa:
            people = sa.scalars(select(Person).order_by(Person.id)).all()
            self.assertEqual([p.id for p in people], ["p-a1", "p-a2"])
            ids = sa.scalars(select(Person.id).order_by(Person.id)).all()
            self.assertEqual(ids, ["p-a1", "p-a2"])
            self.assertEqual(sa.scalar(select(func.count(Person.id))), 2)

            p_alias = aliased(Person)
            aliased_ids = sa.scalars(select(p_alias.id).order_by(p_alias.id)).all()
            self.assertEqual(aliased_ids, ["p-a1", "p-a2"])

            self.assertIsNone(sa.get(Person, "p-b1"))
            self.assertEqual([w.id for w in sa.scalars(select(Workspace)).all()], ["ws-a"])

        # 2. Scoped bulk UPDATE affects only workspace A; workspace_id reassignment raises
        with db_session.open_workspace_session(self.engine, "ws-a") as sa:
            sa.execute(update(Person).values(circle="UpdatedByA"))
            sa.commit()
            with self.assertRaises(db_session.TenantIsolationError):
                sa.execute(update(Person).values(workspace_id="ws-b"))
            with self.assertRaises(db_session.TenantIsolationError):
                sa.execute(
                    update(Person),
                    [{"id": "p-a1", "workspace_id": "ws-b"}],
                    execution_options={"synchronize_session": None},
                )
            sa.execute(
                update(Person),
                [{"id": "p-b1", "circle": "CrossTenantAttempt"}],
                execution_options={"synchronize_session": None},
            )
            sa.commit()

        with db_session.open_system_session(self.engine, reason="verify-update") as sys_s:
            self.assertEqual(sys_s.get(Person, "p-a1").workspace_id, "ws-a")
            self.assertEqual(sys_s.get(Person, "p-a1").circle, "UpdatedByA")
            self.assertEqual(sys_s.get(Person, "p-b1").circle, "Peers")

        # 3. Scoped bulk DELETE affects only workspace A (never deletes B)
        with db_session.open_workspace_session(self.engine, "ws-a") as sa:
            sa.execute(delete(Person).where(Person.id == "p-b1"))
            sa.commit()
        with db_session.open_system_session(self.engine, reason="verify-delete") as sys_s:
            self.assertIsNotNone(sys_s.get(Person, "p-b1"))

        # 4. Foreign-workspace flush (insert, dirty, delete) raises TenantIsolationError
        with db_session.open_workspace_session(self.engine, "ws-a") as sa:
            sa.add(Person(id="p-foreign", workspace_id="ws-b", name="Intruder"))
            with self.assertRaises(db_session.TenantIsolationError):
                sa.flush()
            sa.rollback()

            p_a1 = sa.get(Person, "p-a1")
            p_a1.workspace_id = "ws-b"
            with self.assertRaises(db_session.TenantIsolationError):
                sa.flush()
            sa.rollback()

            p_a1_del = sa.get(Person, "p-a1")
            p_a1_del.workspace_id = "ws-b"
            sa.delete(p_a1_del)
            with self.assertRaises(db_session.TenantIsolationError):
                sa.flush()
            sa.rollback()

        # 5. Unscoped raw text() SQL and non-ORM Core statements raise TenantIsolationError
        with db_session.open_workspace_session(self.engine, "ws-a") as sa:
            with self.assertRaises(db_session.TenantIsolationError):
                sa.execute(text("SELECT id FROM people"))
            with self.assertRaises(db_session.TenantIsolationError):
                sa.execute(select(Person).from_statement(text("SELECT * FROM people")))
            with self.assertRaises(db_session.TenantIsolationError):
                sa.execute(select(Person.__table__))

        # 6. open_system_session requires non-empty reason
        with self.assertRaises(ValueError):
            db_session.open_system_session(self.engine, reason="   ")

    def test_postgresql_after_begin_emits_parameterized_set_config(self) -> None:
        recorded: list[tuple[str, dict[str, str]]] = []

        class FakeDialect:
            name = "postgresql"

        class FakeConnection:
            dialect = FakeDialect()

            def execute(self, statement, params=None):
                recorded.append((str(statement), dict(params or {})))

        hostile_wid = "ws-a'; DROP TABLE people; --"
        with db_session.open_workspace_session(self.engine, hostile_wid) as sa:
            db_session._ws_after_begin(sa, None, FakeConnection())  # type: ignore[arg-type]

        self.assertEqual(len(recorded), 1)
        sql_text, params = recorded[0]
        self.assertEqual(sql_text, "SELECT set_config('app.workspace_id', :wid, true)")
        self.assertEqual(params, {"wid": hostile_wid})
        self.assertNotIn("SET LOCAL", sql_text.upper())
        self.assertNotIn(hostile_wid, sql_text)

    def test_bidirectional_card_draft_and_campaign_item_target_match(self) -> None:
        with db_session.open_workspace_session(self.engine, "ws-a") as sa:
            ci = CampaignItem(
                id="ci-a1",
                workspace_id="ws-a",
                campaign_id="camp-a",
                person_id="p-a1",
                household_id=None,
            )
            sa.add(ci)
            sa.commit()

            # Direction 1a: inserting a CardDraft with a different person_id fails in before_flush
            sa.add(
                CardDraft(
                    id="cd-mismatch-1",
                    workspace_id="ws-a",
                    campaign_item_id="ci-a1",
                    person_id="p-a2",
                    household_id=None,
                )
            )
            with self.assertRaises(db_session.TargetMismatchError):
                sa.flush()
            sa.rollback()

            # Direction 1b: inserting a CardDraft with household_id instead of person_id fails
            sa.add(
                CardDraft(
                    id="cd-mismatch-2",
                    workspace_id="ws-a",
                    campaign_item_id="ci-a1",
                    person_id=None,
                    household_id="hh-a1",
                )
            )
            with self.assertRaises(db_session.TargetMismatchError):
                sa.flush()
            sa.rollback()

            # Valid matching link succeeds
            draft = CardDraft(
                id="cd-good",
                workspace_id="ws-a",
                campaign_item_id="ci-a1",
                person_id="p-a1",
                household_id=None,
            )
            sa.add(draft)
            sa.commit()

            # Direction 1c: updating CardDraft target away from CampaignItem fails
            draft.person_id = "p-a2"
            with self.assertRaises(db_session.TargetMismatchError):
                sa.flush()
            sa.rollback()

            # Direction 2a: updating CampaignItem target away from linked CardDraft fails
            ci_loaded = sa.get(CampaignItem, "ci-a1")
            ci_loaded.person_id = "p-a2"
            with self.assertRaises(db_session.TargetMismatchError):
                sa.flush()
            sa.rollback()

            # Direction 2b: updating CampaignItem from person to household while draft targets person fails
            ci_loaded = sa.get(CampaignItem, "ci-a1")
            ci_loaded.person_id = None
            ci_loaded.household_id = "hh-a1"
            with self.assertRaises(db_session.TargetMismatchError):
                sa.flush()
            sa.rollback()

            # Direction 2c: bulk ORM update on CampaignItem causing mismatch raises and rolls back savepoint
            with self.assertRaises(db_session.TargetMismatchError):
                sa.execute(
                    update(CampaignItem)
                    .where(CampaignItem.id == "ci-a1")
                    .values(person_id="p-a2")
                )
            sa.commit()
            self.assertEqual(sa.get(CampaignItem, "ci-a1").person_id, "p-a1")

            # Direction 1d: bulk ORM update on CardDraft causing mismatch raises and rolls back savepoint
            with self.assertRaises(db_session.TargetMismatchError):
                sa.execute(
                    update(CardDraft)
                    .where(CardDraft.id == "cd-good")
                    .values(person_id="p-a2")
                )
            sa.commit()
            self.assertEqual(sa.get(CardDraft, "cd-good").person_id, "p-a1")

            # Synchronized update of both CampaignItem and CardDraft in one transaction succeeds
            ci_loaded = sa.get(CampaignItem, "ci-a1")
            draft_loaded = sa.get(CardDraft, "cd-good")
            ci_loaded.person_id = None
            ci_loaded.household_id = "hh-a1"
            draft_loaded.person_id = None
            draft_loaded.household_id = "hh-a1"
            sa.commit()


class TestAEADCrypto(unittest.TestCase):
    def test_envelope_encryption_opaque_db_row_and_rotation_v1_to_v2(self) -> None:
        key_v1 = os.urandom(32)
        key_v2 = os.urandom(32)
        ring_v1 = crypto_mod.KeyRing(keys={"v1": key_v1}, active_version="v1")
        ring_v1_v2 = crypto_mod.KeyRing(keys={"v1": key_v1, "v2": key_v2}, active_version="v2")
        ring_v2_only = crypto_mod.KeyRing(keys={"v2": key_v2}, active_version="v2")

        secret_payload = {"host": "smtp.example.org", "password": "super-secret-smtp-password"}
        kv, env1 = crypto_mod.encrypt_json(
            secret_payload,
            workspace_id="ws-alpha",
            credential_id="cred-smtp-1",
            purpose="smtp",
            key_ring=ring_v1,
        )
        kv_dup, env2 = crypto_mod.encrypt_json(
            secret_payload,
            workspace_id="ws-alpha",
            credential_id="cred-smtp-1",
            purpose="smtp",
            key_ring=ring_v1,
        )
        self.assertEqual(kv, "v1")
        self.assertEqual(kv_dup, "v1")
        self.assertNotEqual(env1, env2)  # Fresh DEK + fresh nonces every time
        self.assertNotIn("super-secret-smtp-password", env1)
        self.assertTrue(crypto_mod.is_valid_envelope(env1, expected_key_version="v1"))

        # Persist into SQLite workspace_credentials and inspect raw DB row
        with tempfile.TemporaryDirectory() as td:
            db_path, url = _upgrade_fresh_sqlite(Path(td))
            engine = db_session.create_db_engine(url)
            try:
                with db_session.open_system_session(engine, reason="test-cred") as s:
                    s.add(Workspace(id="ws-alpha", name="Alpha", slug="alpha"))
                    s.flush()
                    s.add(
                        WorkspaceCredential(
                            id="cred-smtp-1",
                            workspace_id="ws-alpha",
                            purpose="smtp",
                            label="Primary SMTP",
                            key_version=kv,
                            ciphertext=env1,
                        )
                    )
                    s.commit()
            finally:
                engine.dispose()

            raw_conn = sqlite3.connect(str(db_path))
            try:
                raw_kv, raw_ct = raw_conn.execute(
                    "SELECT key_version, ciphertext FROM workspace_credentials WHERE id = ?",
                    ("cred-smtp-1",),
                ).fetchone()
            finally:
                raw_conn.close()

            self.assertEqual(raw_kv, "v1")
            self.assertNotIn("super-secret-smtp-password", raw_ct)
            self.assertEqual(
                crypto_mod.decrypt_json(
                    raw_ct,
                    workspace_id="ws-alpha",
                    credential_id="cred-smtp-1",
                    purpose="smtp",
                    key_ring=ring_v1,
                    expected_key_version=raw_kv,
                ),
                secret_payload,
            )

        # Rotate v1 -> v2 and verify decryption succeeds under v2-only key ring
        new_kv, rotated_env = crypto_mod.rotate_payload(
            env1,
            workspace_id="ws-alpha",
            credential_id="cred-smtp-1",
            purpose="smtp",
            key_ring=ring_v1_v2,
            expected_key_version="v1",
        )
        self.assertEqual(new_kv, "v2")
        self.assertEqual(
            crypto_mod.decrypt_json(
                rotated_env,
                workspace_id="ws-alpha",
                credential_id="cred-smtp-1",
                purpose="smtp",
                key_ring=ring_v2_only,
                expected_key_version="v2",
            ),
            secret_payload,
        )

    def test_tampering_aad_transplantation_and_delimiter_collision_fail(self) -> None:
        key_v1 = os.urandom(32)
        key_b64 = base64.b64encode(key_v1).decode("ascii")
        ring = crypto_mod.KeyRing(keys={"v1": key_v1}, active_version="v1")
        plaintext = b"very-private-oauth-refresh-token"

        _, envelope = crypto_mod.encrypt_payload(
            plaintext,
            workspace_id="ws:a",
            credential_id="cred-1",
            purpose="linkedin_oauth",
            key_ring=ring,
        )

        # Tamper ciphertext byte
        parsed = json.loads(envelope)
        ct_bytes = bytearray(base64.b64decode(parsed["ciphertext"]))
        ct_bytes[0] ^= 0xFF
        parsed["ciphertext"] = base64.b64encode(bytes(ct_bytes)).decode("ascii")
        with self.assertRaises(crypto_mod.CryptoError) as ctx_tamper:
            crypto_mod.decrypt_payload(
                json.dumps(parsed),
                workspace_id="ws:a",
                credential_id="cred-1",
                purpose="linkedin_oauth",
                key_ring=ring,
            )
        self.assertNotIn("very-private-oauth-refresh-token", str(ctx_tamper.exception))
        self.assertNotIn(key_b64, str(ctx_tamper.exception))

        # Transplant to wrong workspace_id, credential_id, or purpose
        for kwargs in (
            {"workspace_id": "ws:b", "credential_id": "cred-1", "purpose": "linkedin_oauth"},
            {"workspace_id": "ws:a", "credential_id": "cred-2", "purpose": "linkedin_oauth"},
            {"workspace_id": "ws:a", "credential_id": "cred-1", "purpose": "gmail_oauth"},
            # Delimiter-collision attempt (ws="ws", cred="a:cred-1")
            {"workspace_id": "ws", "credential_id": "a:cred-1", "purpose": "linkedin_oauth"},
        ):
            with self.assertRaises(crypto_mod.CryptoError):
                crypto_mod.decrypt_payload(envelope, key_ring=ring, **kwargs)

    def test_master_key_file_0600_enforcement_and_env_loading(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            key_path = Path(td) / "master.key"
            created_path, generated_ring = crypto_mod.generate_master_key_file(key_path)
            self.assertEqual(created_path, key_path)
            self.assertEqual(stat.S_IMODE(key_path.stat().st_mode), 0o600)

            loaded = crypto_mod.load_master_keyring(
                env={"PERENNOTE_MASTER_KEY_FILE": str(key_path)}
            )
            self.assertEqual(loaded.active_version, "v1")
            self.assertEqual(loaded.get_key("v1"), generated_ring.get_key("v1"))

            # Loosen permissions -> refuse fail-closed
            os.chmod(key_path, 0o640)
            with self.assertRaises(crypto_mod.InsecureKeyPermissionsError):
                crypto_mod.load_master_keyring(key_file=key_path)

            os.chmod(key_path, 0o644)
            with self.assertRaises(crypto_mod.InsecureKeyPermissionsError):
                crypto_mod.load_master_keyring(env={"PERENNOTE_MASTER_KEY_FILE": str(key_path)})

            # Single-key and multi-key env loading (standard base64 with trailing '=', colon, and equals)
            raw_k1 = os.urandom(32)
            raw_k2 = os.urandom(32)
            k1 = base64.b64encode(raw_k1).decode("ascii")
            k2 = base64.b64encode(raw_k2).decode("ascii")
            self.assertTrue(k1.endswith("="))

            single_b64_ring = crypto_mod.load_master_keyring(
                env={"PERENNOTE_MASTER_KEY": k1}
            )
            self.assertEqual(single_b64_ring.active_version, "v1")
            self.assertEqual(single_b64_ring.get_key("v1"), raw_k1)

            single_hex_ring = crypto_mod.load_master_keyring(
                env={"PERENNOTE_MASTER_KEY": raw_k1.hex()}
            )
            self.assertEqual(single_hex_ring.get_key("v1"), raw_k1)

            colon_ring = crypto_mod.load_master_keyring(
                env={"PERENNOTE_MASTER_KEYS": f"v1:{k1},v2:{k2}"}
            )
            self.assertEqual(colon_ring.active_version, "v2")
            self.assertEqual(colon_ring.get_key("v1"), raw_k1)
            self.assertEqual(colon_ring.get_key("v2"), raw_k2)

            env_ring = crypto_mod.load_master_keyring(
                env={"PERENNOTE_MASTER_KEYS": f"v1={k1},v2={k2}"}
            )
            self.assertEqual(env_ring.active_version, "v2")
            self.assertEqual(env_ring.get_key("v1"), raw_k1)
            self.assertEqual(env_ring.get_key("v2"), raw_k2)


class TestPrototypeMigrationAndCLI(unittest.TestCase):
    def _build_synthetic_prototype(self, root: Path, *, write_profile: bool = True) -> tuple[Path, Path]:
        proto_dir = root / "proto_data"
        proto_db_path = proto_dir / "db" / "perennote.db"
        proto_db.init_db(proto_db_path)

        if write_profile:
            (proto_dir / "assets").mkdir(parents=True, exist_ok=True)
            (proto_dir / "assets" / "signature.png").write_bytes(TINY_PNG)
            (proto_dir / "profile.json").write_text(
                json.dumps(SYNTHETIC_PROFILE), encoding="utf-8"
            )

        proto_db.create_contact(
            proto_db_path,
            {
                "id": "PN1001",
                "name": "Jordan Kim",
                "wave": "A",
                "circle": "Research",
                "history": "Collaborated on 2024 workshop.",
                "note_idea": "Specific · Ask about the new lab.",
                "note_idea_comment": "Alternate: mention the autumn keynote.",
                "email": "jordan@example.edu",
                "email_verified": True,
                "address_source": "Gmail",
                "address_source_url": "https://mail.google.com/mail/u/0/#all/addr1",
                "salutation_name": "Jordan",
                "decision": "Sent",
                "approved_detail": "Congrats on the new coastal lab!",
                "private_notes": "Prefers short notes.",
                "private_notes_url": "https://example.org/notes/jordan",
                "followup_plan": "Coffee in March",
                "geography": "Boston, MA",
                "affiliation": "Harbor University",
                "position": "Professor",
                "evidence": "3 threads",
                "evidence_url": "https://mail.google.com/mail/u/0/#all/evid1",
                "connected_date": "2024-03-10",
                "latest_sample": "2025-11-01",
                "gmail_url": "https://mail.google.com/mail/u/0/#all/abc123",
                "linkedin_url": "https://www.linkedin.com/in/jordankim",
                "birthday": "1981-05-14",
                "sent_on": "2025-12-20",
                "follow_up_date": "2026-03-15",
                "extra_links": {"Lab Site": "https://example.edu/lab"},
                "extra_comments": {"Affiliation": "Moving departments in fall"},
                "sort_order": 1,
            },
        )
        proto_db.create_contact(
            proto_db_path,
            {
                "id": "PN1002",
                "name": "Casey Lin",
                "wave": "B",
                "circle": "Peers",
                "email": "casey@example.com",
                "decision": "Draft",
                "birthday": "08-22",
                "sort_order": 2,
            },
        )

        # Directory entries (one unpromoted, one promoted to PN1001)
        now_iso = proto_db.now_utc_iso()
        with proto_db.connect(proto_db_path) as conn:
            conn.execute(
                """
                INSERT INTO directory (
                    id, name, status_at_import, organization, role_at_export,
                    connected_date, messages_out_in, endorsements, linkedin_url,
                    export_email, promoted_contact_id, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "DIR001",
                    "Jordan Kim",
                    "Promoted",
                    "Harbor University",
                    "Professor",
                    "2024-03-10",
                    "2 / 2",
                    "1 / 1",
                    "https://www.linkedin.com/in/jordankim",
                    "jordan@example.edu",
                    "PN1001",
                    now_iso,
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
                    "DIR002",
                    "Taylor Wu",
                    "Directory only",
                    "Coastal Systems",
                    "VP Product",
                    "2023-05-01",
                    "1 / 1",
                    "",
                    "https://www.linkedin.com/in/taylorwu",
                    "taylor@example.com",
                    "",
                    now_iso,
                ),
            )

        # Draft 1: linked to PN1001
        proto_db.save_draft(
            proto_db_path,
            {
                "slug": "2026-12-jordan",
                "contact_id": "PN1001",
                "template": "holiday-classic",
                "to": "Jordan Kim <jordan@example.edu>",
                "subject": "Warm wishes for the year ahead",
                "title": "Season's Greetings",
                "subtitle": "Portland, Maine",
                "salutation": "Dear Jordan,",
                "paragraphs": ["Congrats on the new coastal lab!"],
                "closing": "Warmly,",
                "include_signature_image": True,
                "footer_style": "work",
            },
        )
        # Draft 2: orphan contact_id="" matching Casey's email
        proto_db.save_draft(
            proto_db_path,
            {
                "slug": "2026-12-casey-orphan-email",
                "contact_id": "",
                "template": "holiday-classic",
                "to": "Casey Lin <casey@example.com>",
                "subject": "Happy Holidays Casey",
                "salutation": "Dear Casey,",
                "paragraphs": ["Hope your winter is going well."],
                "footer_style": "personal",
            },
        )
        # Draft 3: orphan unmatched contact_id and unmatched email -> placeholder person
        proto_db.save_draft(
            proto_db_path,
            {
                "slug": "2026-12-guest-orphan",
                "contact_id": "MISSING999",
                "template": "holiday-classic",
                "to": "Sam Guest <guest@example.org>",
                "subject": "Hello Sam",
                "salutation": "Dear Sam,",
                "paragraphs": ["Great to cross paths!"],
                "footer_style": "personal",
            },
        )

        t0 = datetime(2026, 12, 20, 15, 0, tzinfo=timezone.utc)
        # Scheduled job 1: pending scheduled for PN1001
        proto_db.insert_scheduled_job(
            proto_db_path,
            {
                "id": "job-sched-1",
                "contact_id": "PN1001",
                "slug": "2026-12-jordan",
                "status": "scheduled",
                "send_at": (t0 + timedelta(days=2)).isoformat(),
                "created_at": t0.isoformat(),
                "template": "holiday-classic",
                "from_email": "alex@example.org",
                "from_name": "Alex Rivera",
                "to": "Jordan Kim <jordan@example.edu>",
                "bcc": ["alex.archive@example.org"],
                "subject": "Warm wishes for the year ahead",
                "is_test": False,
                "eml_file": "scheduled/job-sched-1.eml",
                "note": {"slug": "2026-12-jordan"},
            },
        )
        # Scheduled job 2: already sent for Casey
        proto_db.insert_scheduled_job(
            proto_db_path,
            {
                "id": "job-sched-2",
                "contact_id": "PN1002",
                "slug": "2026-12-casey-orphan-email",
                "status": "sent",
                "send_at": t0.isoformat(),
                "sent_at": (t0 + timedelta(minutes=1)).isoformat(),
                "created_at": (t0 - timedelta(hours=1)).isoformat(),
                "template": "holiday-classic",
                "from_email": "alex@example.org",
                "from_name": "Alex Rivera",
                "to": "Casey Lin <casey@example.com>",
                "bcc": [],
                "subject": "Happy Holidays Casey",
                "is_test": False,
                "eml_file": "scheduled/job-sched-2.eml",
                "sent_eml_file": "sent/casey.eml",
            },
        )

        # Sent message 1: linked to job-sched-2
        proto_db.insert_sent_message(
            proto_db_path,
            {
                "contact_id": "PN1002",
                "slug": "2026-12-casey-orphan-email",
                "scheduled_id": "job-sched-2",
                "template": "holiday-classic",
                "from": "alex@example.org",
                "to": "Casey Lin <casey@example.com>",
                "bcc": [],
                "subject": "Happy Holidays Casey",
                "is_test": False,
                "status": "sent",
                "eml_file": "sent/casey.eml",
                "timestamp": (t0 + timedelta(minutes=1)).isoformat(),
            },
        )
        # Sent message 2: ad-hoc sent message with deleted draft (card_draft_id=None)
        proto_db.insert_sent_message(
            proto_db_path,
            {
                "contact_id": "PN1001",
                "slug": "deleted-draft-slug",
                "scheduled_id": "",
                "template": "holiday-classic",
                "from": "alex@example.org",
                "to": "Jordan Kim <jordan@example.edu>",
                "bcc": ["alex.archive@example.org"],
                "subject": "Thank you note",
                "is_test": False,
                "status": "sent",
                "eml_file": "sent/jordan-thanks.eml",
                "timestamp": (t0 + timedelta(days=1)).isoformat(),
            },
        )
        return proto_db_path, proto_dir / "profile.json"

    def test_cli_migrate_proto_lossless_and_no_stray_data_dir(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src_db, src_profile = self._build_synthetic_prototype(root, write_profile=True)
            target_db = root / "v1_target" / "perennote_v1.db"
            cwd_dir = root / "isolated_cwd"
            cwd_dir.mkdir()

            old_cwd = Path.cwd()
            stdout_buf = io.StringIO()
            stderr_buf = io.StringIO()
            try:
                os.chdir(cwd_dir)
                with redirect_stdout(stdout_buf), redirect_stderr(stderr_buf):
                    rc = cli_mod.main([
                        "migrate-proto",
                        "--source-db",
                        str(src_db),
                        "--source-profile",
                        str(src_profile),
                        "--target-db",
                        str(target_db),
                        "--workspace-name",
                        "Alex Solo Workspace",
                    ])
            finally:
                os.chdir(old_cwd)

            self.assertEqual(rc, 0, stderr_buf.getvalue())
            self.assertFalse((cwd_dir / "data").exists(), "CLI must not create a stray ./data directory")
            stats = json.loads(stdout_buf.getvalue())
            self.assertEqual(stats["people"], 3)  # 2 contacts + 1 orphan placeholder
            self.assertEqual(stats["orphan_people_created"], 1)
            self.assertEqual(stats["person_channels"], 5)  # PN1001 (3) + PN1002 (1) + orphan (1)
            self.assertEqual(stats["occasion_dates"], 3)  # PN1001 bday+followup, PN1002 bday
            self.assertEqual(stats["directory_entries"], 2)
            self.assertEqual(stats["campaign_items"], 2)
            self.assertEqual(stats["signers"], 1)
            self.assertEqual(stats["signer_groups"], 3)
            self.assertEqual(stats["media_assets"], 1)
            self.assertEqual(stats["card_drafts"], 3)
            self.assertEqual(stats["scheduled_jobs"], 2)
            self.assertEqual(stats["sent_messages"], 2)
            self.assertEqual(stats["interactions"], 3)  # 2 sent + 1 un-sent scheduled
            self.assertEqual(stats["interaction_participants"], 3)

            engine = db_session.create_db_engine(f"sqlite:///{target_db}")
            try:
                with db_session.open_workspace_session(engine, stats["workspace_id"]) as s:
                    ws = s.get(Workspace, stats["workspace_id"])
                    self.assertEqual(ws.name, "Alex Solo Workspace")
                    self.assertEqual(ws.from_email, "alex@example.org")

                    jordan = s.get(Person, "PN1001")
                    self.assertEqual(jordan.address_source_url, "https://mail.google.com/mail/u/0/#all/addr1")
                    self.assertEqual(jordan.private_notes_url, "https://example.org/notes/jordan")
                    self.assertEqual(jordan.evidence_url, "https://mail.google.com/mail/u/0/#all/evid1")
                    self.assertEqual(json.loads(jordan.extra_links_json), {"Lab Site": "https://example.edu/lab"})
                    self.assertEqual(
                        json.loads(jordan.extra_comments_json),
                        {"Affiliation": "Moving departments in fall"},
                    )

                    j_channels = {
                        ch.channel_type: ch
                        for ch in s.scalars(select(PersonChannel).where(PersonChannel.person_id == "PN1001")).all()
                    }
                    self.assertEqual(set(j_channels.keys()), {"email", "gmail", "linkedin"})
                    self.assertTrue(j_channels["email"].verified)
                    self.assertEqual(j_channels["gmail"].value, "https://mail.google.com/mail/u/0/#all/abc123")

                    j_occasions = {
                        oc.occasion_type: oc
                        for oc in s.scalars(select(OccasionDate).where(OccasionDate.person_id == "PN1001")).all()
                    }
                    self.assertEqual((j_occasions["birthday"].year, j_occasions["birthday"].month, j_occasions["birthday"].day), (1981, 5, 14))
                    self.assertEqual(j_occasions["follow_up"].raw_date, "2026-03-15")

                    j_ci = s.scalars(select(CampaignItem).where(CampaignItem.person_id == "PN1001")).one()
                    self.assertEqual(j_ci.note_idea_comment, "Alternate: mention the autumn keynote.")
                    self.assertEqual(j_ci.approved_detail, "Congrats on the new coastal lab!")

                    # Orphan draft #2 matched Casey by email
                    d_casey = s.scalars(select(CardDraft).where(CardDraft.slug == "2026-12-casey-orphan-email")).one()
                    self.assertEqual(d_casey.person_id, "PN1002")
                    self.assertIsNone(d_casey.household_id)
                    self.assertIsNone(d_casey.campaign_item_id)

                    # Orphan draft #3 linked to deterministic placeholder person
                    d_guest = s.scalars(select(CardDraft).where(CardDraft.slug == "2026-12-guest-orphan")).one()
                    self.assertIsNotNone(d_guest.person_id)
                    placeholder = s.get(Person, d_guest.person_id)
                    self.assertTrue(placeholder.is_placeholder)
                    self.assertEqual(placeholder.name, "Sam Guest")

                    # Directory promotion link preserved
                    dir1 = s.get(DirectoryEntry, "DIR001")
                    self.assertEqual(dir1.promoted_person_id, "PN1001")
                    dir2 = s.get(DirectoryEntry, "DIR002")
                    self.assertIsNone(dir2.promoted_person_id)

                    # Signature media asset metadata & signer groups migrated
                    sig_asset = s.scalars(select(MediaAsset)).one()
                    self.assertEqual(sig_asset.asset_kind, "signature")
                    self.assertEqual(sig_asset.byte_size, len(TINY_PNG))
                    self.assertEqual(s.scalar(select(func.count(SignerGroupMember.id))), 3)

                    # Sent message with missing draft keeps card_draft_id=None and logs interaction
                    sm_nodraft = s.scalars(select(SentMessage).where(SentMessage.slug == "deleted-draft-slug")).one()
                    self.assertIsNone(sm_nodraft.card_draft_id)
                    ixs = s.scalars(select(Interaction)).all()
                    self.assertEqual(len(ixs), 3)
                    ixps = s.scalars(select(InteractionParticipant)).all()
                    self.assertEqual(len(ixps), 3)
            finally:
                engine.dispose()

    def test_missing_profile_falls_back_to_default_profile(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src_db, _ = self._build_synthetic_prototype(root, write_profile=False)
            target_db = root / "fallback_v1.db"
            stats = migrate_proto.migrate_prototype(src_db, target_db=target_db)
            self.assertEqual(stats["media_assets"], 0)
            self.assertEqual(stats["signers"], 1)
            engine = db_session.create_db_engine(f"sqlite:///{target_db}")
            try:
                with db_session.open_workspace_session(engine, stats["workspace_id"]) as s:
                    ws = s.get(Workspace, stats["workspace_id"])
                    self.assertEqual(ws.from_email, cfg_mod.DEFAULT_PROFILE["from_email"])
                    self.assertEqual(ws.from_name, cfg_mod.DEFAULT_PROFILE["from_name"])
            finally:
                engine.dispose()

    def test_non_empty_target_refusal_overwrite_and_atomic_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src_db, src_profile = self._build_synthetic_prototype(root, write_profile=True)
            target_db = root / "target_v1.db"

            # Initial seed via Alembic + sentinel row
            alembic_command.upgrade(_make_alembic_config(f"sqlite:///{target_db}"), "head")
            engine = db_session.create_db_engine(f"sqlite:///{target_db}")
            try:
                with db_session.open_system_session(engine, reason="seed-sentinel") as s:
                    s.add(Workspace(id="ws-sentinel", name="Existing Sentinel", slug="sentinel"))
                    s.flush()
                    s.add(Person(id="p-sentinel", workspace_id="ws-sentinel", name="Do Not Lose"))
                    s.commit()
            finally:
                engine.dispose()

            # 1. Refused without --overwrite (CLI exits nonzero with zero mutation)
            stdout_buf = io.StringIO()
            stderr_buf = io.StringIO()
            with redirect_stdout(stdout_buf), redirect_stderr(stderr_buf):
                rc = cli_mod.main([
                    "migrate-proto",
                    "--source-db",
                    str(src_db),
                    "--source-profile",
                    str(src_profile),
                    "--target-db",
                    str(target_db),
                ])
            self.assertNotEqual(rc, 0)
            self.assertIn("overwrite", stderr_buf.getvalue().lower())

            engine = db_session.create_db_engine(f"sqlite:///{target_db}")
            try:
                with db_session.open_system_session(engine, reason="verify-zero-mutation") as s:
                    self.assertEqual(s.scalar(select(func.count(Workspace.id))), 1)
                    self.assertIsNotNone(s.get(Workspace, "ws-sentinel"))
                    self.assertIsNotNone(s.get(Person, "p-sentinel"))
            finally:
                engine.dispose()

            # 1b. Non-v1 target database (e.g. another SQLite DB with unrelated tables) is refused without mutation
            unrelated_db = root / "unrelated.db"
            u_conn = sqlite3.connect(str(unrelated_db))
            try:
                u_conn.execute("CREATE TABLE legacy_notes (id INTEGER PRIMARY KEY, body TEXT)")
                u_conn.execute("INSERT INTO legacy_notes (body) VALUES ('keep-me')")
                u_conn.commit()
            finally:
                u_conn.close()
            stdout_buf = io.StringIO()
            stderr_buf = io.StringIO()
            with redirect_stdout(stdout_buf), redirect_stderr(stderr_buf):
                rc_unrel = cli_mod.main([
                    "migrate-proto",
                    "--source-db",
                    str(src_db),
                    "--source-profile",
                    str(src_profile),
                    "--target-db",
                    str(unrelated_db),
                ])
            self.assertNotEqual(rc_unrel, 0)
            u_conn = sqlite3.connect(str(unrelated_db))
            try:
                tables_after = {
                    row[0]
                    for row in u_conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                }
                self.assertEqual(tables_after, {"legacy_notes"})
            finally:
                u_conn.close()

            # 2. Mid-migration failure under --overwrite rolls back completely (sentinel intact)
            def _boom(_session) -> None:
                raise RuntimeError("Simulated mid-migration failure")

            with self.assertRaisesRegex(RuntimeError, "Simulated mid-migration failure"):
                migrate_proto.migrate_prototype(
                    src_db,
                    source_profile=src_profile,
                    target_db=target_db,
                    overwrite=True,
                    _after_populate_hook=_boom,
                )

            engine = db_session.create_db_engine(f"sqlite:///{target_db}")
            try:
                with db_session.open_system_session(engine, reason="verify-rollback") as s:
                    self.assertEqual(s.scalar(select(func.count(Workspace.id))), 1)
                    self.assertIsNotNone(s.get(Workspace, "ws-sentinel"))
                    self.assertIsNotNone(s.get(Person, "p-sentinel"))
                    self.assertIsNone(s.get(Person, "PN1001"))
            finally:
                engine.dispose()

            # 3. Clean --overwrite replaces sentinel atomically
            stdout_buf = io.StringIO()
            stderr_buf = io.StringIO()
            with redirect_stdout(stdout_buf), redirect_stderr(stderr_buf):
                rc_ok = cli_mod.main([
                    "migrate-proto",
                    "--source-db",
                    str(src_db),
                    "--source-profile",
                    str(src_profile),
                    "--target-db",
                    str(target_db),
                    "--overwrite",
                ])
            self.assertEqual(rc_ok, 0, stderr_buf.getvalue())

            engine = db_session.create_db_engine(f"sqlite:///{target_db}")
            try:
                with db_session.open_system_session(engine, reason="verify-overwrite") as s:
                    self.assertIsNone(s.get(Workspace, "ws-sentinel"))
                    self.assertIsNotNone(s.get(Person, "PN1001"))
                    self.assertEqual(s.scalar(select(func.count(CardDraft.id))), 3)
            finally:
                engine.dispose()


if __name__ == "__main__":
    unittest.main()
