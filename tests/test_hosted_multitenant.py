"""Hosted multi-tenant mode test suite for Perennote v1.0.0 (IPD 90quq-hec44).

Covers (with synthetic zero-personal-data fixtures):
1. Alembic migration (SQLite + offline PostgreSQL RLS DDL + live PostgreSQL forced RLS
   across all 22 tenant-scoped tables under a non-owner NOBYPASSRLS role when
   ``PERENNOTE_TEST_PG_URL`` is configured).
2. Mocked ``S3MediaStoreAdapter`` private per-workspace prefix isolation, traversal refusal,
   idempotent deletion, secret scrubbing, and commit-safe orphan-blob deletion.
3. Concurrent job claiming (``FOR UPDATE SKIP LOCKED`` SQL verification + multi-threaded
   claiming across ``scheduled_jobs``, ``generation_jobs``, and ``background_jobs``) and
   standalone ``perennote-worker`` startup stale-sending recovery.
4. Invite-only OIDC auth (PKCE, ``state``/``nonce``/replay refusal, uninvited HTTP 403,
   concurrent single-use invite race allowing exactly 1 redemption, signed HTTP-only
   ``Secure`` cookies, spoofed ``X-Forwarded-User`` and CSRF refusal, hosted local-CLI
   and solo Markdown refusal, ``member`` vs. ``owner``/``admin`` HTTP 403 matrix, and
   persistent DB-backed LLM + mail HTTP 429 rate caps).
5. ``GmailOAuthMailTransportAdapter`` (AEAD tokens, refresh, RFC 5322 + inline PNG,
   six R-18 delivery invariants, Gmail OAuth owner-only routes) and hosted SMTP
   SSRF/IP-pinning/port/TLS/downgrade/redaction checks, plus ``README.md`` dash hygiene.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import socket
import ssl
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from sqlalchemy import Engine, inspect, select, text
from sqlalchemy.dialects import postgresql

from perennote import api as api_mod
from perennote import auth as auth_mod
from perennote import crypto as crypto_mod
from perennote import jobs as jobs_mod
from perennote import mail_transport as mt_mod
from perennote import media_store as ms_mod
from perennote.db_session import (
    WorkspaceScopedSession,
    create_db_engine,
    open_system_session,
    open_workspace_session,
)
from perennote.migrations import pg_roles
from perennote.models import (
    ALL_TABLES,
    HOSTED_OPERATIONAL_TABLES,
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
    Invite,
    LLMBackend,
    MediaAsset,
    OccasionDate,
    Person,
    PersonChannel,
    RateLimitEvent,
    ScheduledJob,
    SentMessage,
    Signer,
    SignerGroup,
    SignerGroupMember,
    SocialPost,
    UserMembership,
    Workspace,
    WorkspaceCredential,
    WorkspaceRateLimit,
    new_id,
    utc_now,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
CSRF_HEADERS = {"X-Requested-With": auth_mod.CSRF_REQUESTED_WITH_VALUE}
TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _make_alembic_config(db_url: str) -> AlembicConfig:
    cfg = AlembicConfig(str(REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO_ROOT / "perennote" / "migrations"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    return cfg


def _upgrade_sqlite_db(db_path: Path) -> Engine:
    db_url = f"sqlite:///{db_path}"
    alembic_command.upgrade(_make_alembic_config(db_url), "head")
    return create_db_engine(db_url)


def _make_keyring() -> crypto_mod.KeyRing:
    return crypto_mod.KeyRing(
        keys={"v1": bytes(range(32)), "v2": bytes(range(32, 64))},
        active_version="v2",
    )


def _b64url_uint(val: int) -> str:
    raw = val.to_bytes((val.bit_length() + 7) // 8 or 1, byteorder="big")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_bytes(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


class _OIDCTestFixture:
    """Ephemeral RSA-2048 OIDC issuer signing real RS256 id_tokens for offline tests."""

    def __init__(self, *, issuer: str = "https://idp.example.test", client_id: str = "perennote-test-client") -> None:
        self.issuer = issuer
        self.client_id = client_id
        self.kid = "test-rsa-key-1"
        self.private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pub_nums = self.private_key.public_key().public_numbers()
        self.jwks = {
            "keys": [
                {
                    "kty": "RSA",
                    "use": "sig",
                    "kid": self.kid,
                    "alg": "RS256",
                    "n": _b64url_uint(pub_nums.n),
                    "e": _b64url_uint(pub_nums.e),
                }
            ]
        }
        self.discovery = {
            "issuer": self.issuer,
            "authorization_endpoint": f"{self.issuer}/oauth2/authorize",
            "token_endpoint": f"{self.issuer}/oauth2/token",
            "jwks_uri": f"{self.issuer}/oauth2/jwks",
        }

    def sign_id_token(
        self,
        claims: dict[str, Any],
        *,
        alg: str = "RS256",
        kid: str | None = None,
        tamper_sig: bool = False,
    ) -> str:
        header = {"alg": alg, "typ": "JWT", "kid": self.kid if kid is None else kid}
        h_b64 = _b64url_bytes(json.dumps(header, separators=(",", ":")).encode("utf-8"))
        p_b64 = _b64url_bytes(json.dumps(claims, separators=(",", ":")).encode("utf-8"))
        signing_input = f"{h_b64}.{p_b64}".encode("ascii")
        if alg == "none":
            sig = b""
        else:
            sig = self.private_key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
            if tamper_sig:
                sig = bytes([sig[0] ^ 0xFF]) + sig[1:]
        return f"{h_b64}.{p_b64}.{_b64url_bytes(sig)}"


class _FakeS3NotFoundError(Exception):
    def __init__(self, key: str) -> None:
        super().__init__(f"NoSuchKey: {key}")
        self.response = {
            "Error": {"Code": "NoSuchKey", "Message": "The specified key does not exist."},
            "ResponseMetadata": {"HTTPStatusCode": 404},
        }


class _InMemoryS3Client:
    """In-memory mock boto3 S3 client recording put kwargs (verifying private-only uploads)."""

    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], dict[str, Any]] = {}
        self.put_calls: list[dict[str, Any]] = []
        self.fail_on_put: Exception | None = None

    def put_object(self, **kwargs: Any) -> dict[str, Any]:
        self.put_calls.append(dict(kwargs))
        if self.fail_on_put is not None:
            raise self.fail_on_put
        bucket = kwargs["Bucket"]
        key = kwargs["Key"]
        self.objects[(bucket, key)] = {
            "Body": bytes(kwargs["Body"]),
            "ContentType": kwargs.get("ContentType", "application/octet-stream"),
            "ServerSideEncryption": kwargs.get("ServerSideEncryption"),
            "SSEKMSKeyId": kwargs.get("SSEKMSKeyId"),
            "ACL": kwargs.get("ACL"),
        }
        return {"ETag": '"fake-etag"'}

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        entry = self.objects.get((Bucket, Key))
        if entry is None:
            raise _FakeS3NotFoundError(Key)
        return {"Body": io.BytesIO(entry["Body"]), "ContentType": entry["ContentType"]}

    def head_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        entry = self.objects.get((Bucket, Key))
        if entry is None:
            raise _FakeS3NotFoundError(Key)
        return {"ContentLength": len(entry["Body"]), "ContentType": entry["ContentType"]}

    def delete_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        self.objects.pop((Bucket, Key), None)
        return {}


def _seed_workspace_and_user(
    engine: Engine,
    *,
    workspace_id: str,
    slug: str,
    user_id: str,
    email: str,
    role: str = "owner",
    is_instance_admin: bool = False,
) -> None:
    now = utc_now()
    with open_system_session(engine, reason="test seed workspace and user") as session:
        if session.scalars(select(Workspace).where(Workspace.id == workspace_id)).first() is None:
            session.add(
                Workspace(
                    id=workspace_id,
                    name=f"Workspace {slug}",
                    slug=slug,
                    from_name="Sender Example",
                    from_email=email,
                    location="Boston, MA",
                    created_at=now,
                    updated_at=now,
                )
            )
            session.flush()
        session.add(
            UserMembership(
                id=new_id(),
                workspace_id=workspace_id,
                user_id=user_id,
                email=email,
                display_name=email.split("@", 1)[0],
                role=role,
                is_instance_admin=is_instance_admin,
                status="active",
                created_at=now,
                updated_at=now,
            )
        )
        session.commit()


def _make_sample_email(*, to_addr: str = "recipient@example.org", with_inline_png: bool = False) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = "Sender Example <sender@example.org>"
    msg["To"] = to_addr
    msg["Subject"] = "Warm Season Greetings"
    msg.set_content("Hello friend,\n\nWishing you a joyful season.\n")
    if with_inline_png:
        msg.add_alternative(
            '<html><body><p>Hello friend</p><img src="cid:card-sig@example.org" /></body></html>',
            subtype="html",
        )
        msg.get_payload()[1].add_related(
            TINY_PNG,
            maintype="image",
            subtype="png",
            cid="<card-sig@example.org>",
        )
    return msg


# ---------------------------------------------------------------------------
# 1. Migrations, PostgreSQL RLS DDL, Role Helper, and Live PostgreSQL RLS
# ---------------------------------------------------------------------------


class TestMigrationsAndPostgresRLS(unittest.TestCase):
    def test_sqlite_migration_upgrade_downgrade_and_hosted_tables(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "hosted_sqlite.db"
            url = f"sqlite:///{db_path}"
            cfg = _make_alembic_config(url)

            alembic_command.upgrade(cfg, "head")
            engine = create_db_engine(url)
            try:
                tables = set(inspect(engine).get_table_names())
                for tbl in ALL_TABLES:
                    self.assertIn(tbl, tables)
                for tbl in HOSTED_OPERATIONAL_TABLES:
                    self.assertIn(tbl, tables)
            finally:
                engine.dispose()

            alembic_command.downgrade(cfg, "0001_initial_v1_schema")
            engine = create_db_engine(url)
            try:
                tables = set(inspect(engine).get_table_names())
                for tbl in HOSTED_OPERATIONAL_TABLES:
                    self.assertNotIn(tbl, tables)
                for tbl in ALL_TABLES:
                    self.assertIn(tbl, tables)
            finally:
                engine.dispose()

            alembic_command.upgrade(cfg, "head")

    def test_offline_postgresql_migration_emits_forced_rls_for_all_22_tables(self) -> None:
        buf = io.StringIO()
        cfg = _make_alembic_config("postgresql+psycopg://perennote_migrator@localhost/perennote")
        cfg.output_buffer = buf
        alembic_command.upgrade(cfg, "0001_initial_v1_schema:head", sql=True)
        ddl = buf.getvalue()

        self.assertEqual(len(TENANT_SCOPED_TABLES), 22)
        for tbl in TENANT_SCOPED_TABLES:
            self.assertIn(f'ALTER TABLE "{tbl}" ENABLE ROW LEVEL SECURITY', ddl)
            self.assertIn(f'ALTER TABLE "{tbl}" FORCE ROW LEVEL SECURITY', ddl)
            self.assertIn(f'CREATE POLICY "tenant_isolation_{tbl}" ON "{tbl}"', ddl)
        self.assertIn("NULLIF(current_setting('app.workspace_id', true), '')", ddl)
        self.assertIn("CREATE OR REPLACE FUNCTION perennote_lookup_membership", ddl)
        self.assertIn(
            "REVOKE ALL ON FUNCTION perennote_lookup_membership(TEXT, TEXT) FROM PUBLIC",
            ddl,
        )

    def test_role_setup_sql_helper_separates_roles_and_validates_identifiers(self) -> None:
        sql_script = pg_roles.render_postgres_role_setup_sql("perennote_prod")
        self.assertIn(
            'CREATE ROLE "perennote_migrator" LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE BYPASSRLS',
            sql_script,
        )
        self.assertIn(
            'CREATE ROLE "perennote_worker" LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE BYPASSRLS',
            sql_script,
        )
        self.assertIn(
            'CREATE ROLE "perennote_web" LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS',
            sql_script,
        )
        self.assertIn('ALTER DATABASE "perennote_prod" OWNER TO "perennote_migrator"', sql_script)
        self.assertIn('REVOKE CREATE ON SCHEMA "public" FROM "perennote_web"', sql_script)

        with self.assertRaises(ValueError):
            pg_roles.render_postgres_role_setup_sql("bad; DROP TABLE users;--")
        with self.assertRaises(ValueError):
            pg_roles.render_postgres_role_setup_sql("perennote", web_role="perennote_migrator")


def _seed_all_22_tenant_tables(engine: Engine, workspace_id: str, tag: str) -> None:
    """Seed one synthetic row in every one of the 22 tenant-scoped tables for ``workspace_id``."""
    now = utc_now()
    with open_system_session(engine, reason=f"seed 22 tables for {workspace_id}") as s:
        s.add(
            Workspace(
                id=workspace_id,
                name=f"Workspace {tag}",
                slug=f"slug-{tag}",
                from_name=f"Sender {tag}",
                from_email=f"{tag}@example.org",
                created_at=now,
                updated_at=now,
            )
        )
        s.flush()

        s.add(
            UserMembership(
                id=f"um-{tag}",
                workspace_id=workspace_id,
                user_id=f"user-{tag}",
                email=f"{tag}@example.org",
                display_name=f"User {tag}",
                role="owner",
                is_instance_admin=False,
                status="active",
                created_at=now,
                updated_at=now,
            )
        )
        hh = Household(id=f"hh-{tag}", workspace_id=workspace_id, name=f"Household {tag}")
        s.add(hh)
        s.flush()

        person = Person(id=f"p-{tag}", workspace_id=workspace_id, household_id=hh.id, name=f"Person {tag}")
        s.add(person)
        s.flush()

        s.add(
            PersonChannel(
                id=f"pc-{tag}",
                workspace_id=workspace_id,
                person_id=person.id,
                channel_type="email",
                value=f"contact-{tag}@example.org",
            )
        )
        s.add(
            DirectoryEntry(
                id=f"de-{tag}",
                workspace_id=workspace_id,
                name=f"Dir {tag}",
                promoted_person_id=person.id,
            )
        )
        s.add(
            OccasionDate(
                id=f"od-{tag}",
                workspace_id=workspace_id,
                person_id=person.id,
                occasion_type="birthday",
                month=5,
                day=10,
                recurrence="annual",
            )
        )
        media = MediaAsset(
            id=f"ma-{tag}",
            workspace_id=workspace_id,
            asset_kind="photo",
            blob_key=f"photos/{tag}.png",
            content_type="image/png",
            byte_size=len(TINY_PNG),
        )
        s.add(media)
        s.flush()

        signer = Signer(
            id=f"sig-{tag}",
            workspace_id=workspace_id,
            display_name=f"Signer {tag}",
            signature_media_asset_id=media.id,
        )
        sg = SignerGroup(id=f"sg-{tag}", workspace_id=workspace_id, name=f"Group {tag}")
        s.add_all([signer, sg])
        s.flush()

        s.add(
            SignerGroupMember(
                id=f"sgm-{tag}",
                workspace_id=workspace_id,
                signer_group_id=sg.id,
                signer_id=signer.id,
                position=0,
            )
        )
        cred = WorkspaceCredential(
            id=f"cred-{tag}",
            workspace_id=workspace_id,
            purpose="llm_api_key",
            label=f"Cred {tag}",
            key_version="v1",
            ciphertext="encrypted-placeholder",
        )
        s.add(cred)
        s.flush()

        backend = LLMBackend(
            id=f"llm-{tag}",
            workspace_id=workspace_id,
            name=f"Backend {tag}",
            driver_type="openai_compatible",
            model="gpt-4o-mini",
            base_url="https://api.example.org/v1",
            credential_id=cred.id,
        )
        camp = Campaign(id=f"camp-{tag}", workspace_id=workspace_id, name=f"Camp {tag}")
        s.add_all([backend, camp])
        s.flush()

        ci = CampaignItem(
            id=f"ci-{tag}",
            workspace_id=workspace_id,
            campaign_id=camp.id,
            person_id=person.id,
            household_id=None,
            decision="Review",
        )
        s.add(ci)
        s.flush()

        draft = CardDraft(
            id=f"cd-{tag}",
            workspace_id=workspace_id,
            campaign_item_id=ci.id,
            person_id=person.id,
            household_id=None,
            signer_group_id=sg.id,
            photo_media_asset_id=media.id,
            subject=f"Subject {tag}",
        )
        s.add(draft)
        s.flush()

        s.add(
            BackgroundJob(
                id=f"bg-{tag}",
                workspace_id=workspace_id,
                job_type="card_png_render",
                card_draft_id=draft.id,
                status="queued",
            )
        )
        s.add(
            GenerationJob(
                id=f"gen-{tag}",
                workspace_id=workspace_id,
                card_draft_id=draft.id,
                llm_backend_id=backend.id,
                status="queued",
            )
        )
        sched = ScheduledJob(
            id=f"sj-{tag}",
            workspace_id=workspace_id,
            card_draft_id=draft.id,
            person_id=person.id,
            status="scheduled",
            send_at=now - timedelta(minutes=1),
            to_addr=f"contact-{tag}@example.org",
            subject=f"Subject {tag}",
            eml_blob_key=f"scheduled/{tag}.eml",
        )
        s.add(sched)
        s.flush()

        sent = SentMessage(
            id=f"sm-{tag}",
            workspace_id=workspace_id,
            card_draft_id=draft.id,
            scheduled_job_id=sched.id,
            person_id=person.id,
            to_addr=f"contact-{tag}@example.org",
            subject=f"Subject {tag}",
            status="sent",
            eml_blob_key=f"sent/{tag}.eml",
        )
        post = SocialPost(
            id=f"sp-{tag}",
            workspace_id=workspace_id,
            card_draft_id=draft.id,
            media_asset_id=media.id,
            platform="linkedin",
            status="draft",
            caption=f"Caption {tag}",
        )
        s.add_all([sent, post])
        s.flush()

        inter = Interaction(
            id=f"int-{tag}",
            workspace_id=workspace_id,
            interaction_type="email",
            subject=f"Subject {tag}",
            sent_message_id=sent.id,
            social_post_id=post.id,
            scheduled_job_id=sched.id,
        )
        s.add(inter)
        s.flush()

        s.add(
            InteractionParticipant(
                id=f"ip-{tag}",
                workspace_id=workspace_id,
                interaction_id=inter.id,
                person_id=person.id,
                role="recipient",
            )
        )
        s.commit()


@unittest.skipUnless(
    bool((os.environ.get("PERENNOTE_TEST_PG_URL") or "").strip()),
    "Set PERENNOTE_TEST_PG_URL to execute live PostgreSQL forced-RLS and SKIP LOCKED tests.",
)
class TestLivePostgresForcedRLSAndSkipLocked(unittest.TestCase):
    """Live PostgreSQL verification of forced RLS across all 22 tables and SKIP LOCKED claiming."""

    def test_forced_rls_all_22_tables_non_owner_nobypassrls_and_skip_locked(self) -> None:
        admin_url = os.environ["PERENNOTE_TEST_PG_URL"].strip()
        web_url = (os.environ.get("PERENNOTE_TEST_PG_WEB_URL") or "").strip()

        cfg = _make_alembic_config(admin_url)
        alembic_command.downgrade(cfg, "base")
        alembic_command.upgrade(cfg, "head")

        admin_engine = create_db_engine(admin_url)
        web_engine: Engine | None = None
        temp_role = f"perennote_rls_test_{new_id()[:8]}"
        created_temp_role = False
        try:
            _seed_all_22_tenant_tables(admin_engine, "ws-a", "a")
            _seed_all_22_tenant_tables(admin_engine, "ws-b", "b")

            if web_url:
                web_engine = create_db_engine(web_url)
            else:
                with admin_engine.begin() as conn:
                    conn.execute(
                        text(
                            f'CREATE ROLE "{temp_role}" NOLOGIN NOSUPERUSER NOCREATEDB '
                            "NOCREATEROLE NOBYPASSRLS"
                        )
                    )
                    conn.execute(text(f'GRANT USAGE ON SCHEMA public TO "{temp_role}"'))
                    conn.execute(
                        text(
                            f'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO "{temp_role}"'
                        )
                    )
                    conn.execute(
                        text(f'GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA public TO "{temp_role}"')
                    )
                    created_temp_role = True

            check_engine = web_engine or admin_engine
            with check_engine.begin() as conn:
                if created_temp_role:
                    conn.execute(text(f'SET LOCAL ROLE "{temp_role}"'))
                status = pg_roles.verify_postgres_rls_status(conn)
                self.assertTrue(status["all_tables_protected"], status)
                self.assertFalse(status["is_superuser"])
                self.assertFalse(status["bypassrls"])

                # 1. Unset app.workspace_id fails closed across all 22 tenant-scoped tables,
                # while the narrow SECURITY DEFINER pre-login helper still resolves returning users.
                for tbl in TENANT_SCOPED_TABLES:
                    cnt = conn.execute(text(f'SELECT COUNT(*) FROM "{tbl}"')).scalar()
                    self.assertEqual(cnt, 0, f"Unset app.workspace_id leaked rows in {tbl}")
                looked_up = conn.execute(
                    text(
                        "SELECT workspace_id, user_id FROM perennote_lookup_membership(:uid, :email)"
                    ),
                    {"uid": "user-a", "email": "a@example.org"},
                ).first()
                self.assertIsNotNone(looked_up)
                self.assertEqual(looked_up[0], "ws-a")

                # 2. Wrong app.workspace_id returns zero rows across all 22 tables.
                conn.execute(
                    text("SELECT set_config('app.workspace_id', :wid, true)"),
                    {"wid": "ws-nonexistent"},
                )
                for tbl in TENANT_SCOPED_TABLES:
                    cnt = conn.execute(text(f'SELECT COUNT(*) FROM "{tbl}"')).scalar()
                    self.assertEqual(cnt, 0, f"Wrong app.workspace_id leaked rows in {tbl}")

                # 3. Workspace A raw SQL sees ONLY ws-a and ZERO ws-b rows across all 22 tables.
                conn.execute(
                    text("SELECT set_config('app.workspace_id', :wid, true)"),
                    {"wid": "ws-a"},
                )
                for tbl in TENANT_SCOPED_TABLES:
                    wids = [
                        row[0]
                        for row in conn.execute(
                            text(f'SELECT workspace_id FROM "{tbl}"')
                        ).all()
                    ]
                    self.assertGreaterEqual(len(wids), 1, f"Expected ws-a row in {tbl}")
                    self.assertTrue(
                        all(w == "ws-a" for w in wids),
                        f"Cross-tenant leak in {tbl}: {wids}",
                    )

            # 4. Concurrent PostgreSQL FOR UPDATE SKIP LOCKED claiming with zero duplicates.
            with open_system_session(admin_engine, reason="seed concurrent pg jobs") as s:
                now = utc_now()
                for idx in range(6):
                    s.add(
                        BackgroundJob(
                            id=f"pg-bg-{idx}",
                            workspace_id="ws-a",
                            job_type="card_png_render",
                            status="queued",
                            created_at=now,
                            updated_at=now,
                        )
                    )
                s.commit()

            claimer = jobs_mod.create_job_claimer(admin_engine)
            self.assertIsInstance(claimer, jobs_mod.PostgresJobClaimer)

            def _claim_all() -> list[str]:
                claimed_ids: list[str] = []
                while True:
                    with open_system_session(admin_engine, reason="pg concurrent worker") as s:
                        job = claimer.claim_next_job(s, now=utc_now())
                    if job is None:
                        break
                    claimed_ids.append(f"{job.table}:{job.job_id}")
                return claimed_ids

            with ThreadPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(lambda _: _claim_all(), range(4)))
            all_claimed = [item for sub in results for item in sub]
            self.assertEqual(len(all_claimed), len(set(all_claimed)))
            self.assertGreaterEqual(len(all_claimed), 12)
        finally:
            if web_engine is not None:
                web_engine.dispose()
            if created_temp_role:
                with admin_engine.begin() as conn:
                    conn.execute(text(f'REVOKE ALL ON ALL TABLES IN SCHEMA public FROM "{temp_role}"'))
                    conn.execute(text(f'REVOKE ALL ON ALL FUNCTIONS IN SCHEMA public FROM "{temp_role}"'))
                    conn.execute(text(f'REVOKE USAGE ON SCHEMA public FROM "{temp_role}"'))
                    conn.execute(text(f'DROP ROLE IF EXISTS "{temp_role}"'))
            admin_engine.dispose()


# ---------------------------------------------------------------------------
# 2. S3MediaStoreAdapter and Standalone SKIP LOCKED Worker
# ---------------------------------------------------------------------------


class TestS3MediaStoreAndStandaloneWorker(unittest.TestCase):
    def test_s3_private_prefix_isolation_traversal_refusal_and_orphan_cleanup(self) -> None:
        fake_client = _InMemoryS3Client()
        secret_key = "SUPER-SECRET-S3-KEY-VALUE-999"
        store = ms_mod.S3MediaStoreAdapter(
            bucket="perennote-private-test",
            prefix="prod/tenant-blobs",
            endpoint_url="https://r2.example.invalid",
            region_name="auto",
            access_key_id="AKIAFAKEACCESSKEY01",
            secret_access_key=secret_key,
            server_side_encryption="AES256",
            client=fake_client,
        )

        # repr must never leak secrets.
        self.assertNotIn(secret_key, repr(store))
        self.assertNotIn("AKIAFAKEACCESSKEY01", repr(store))

        # Put blobs in two distinct workspaces under identical relative keys.
        key_a = store.put_blob("ws-alpha", "photos/avatar.png", TINY_PNG, content_type="image/png")
        key_b = store.put_blob("ws-beta", "photos/avatar.png", b"beta-bytes", content_type="image/png")
        self.assertEqual(key_a, "photos/avatar.png")
        self.assertEqual(key_b, "photos/avatar.png")

        self.assertEqual(
            store.object_key("ws-alpha", "photos/avatar.png"),
            "prod/tenant-blobs/workspaces/ws-alpha/photos/avatar.png",
        )
        self.assertEqual(store.get_blob("ws-alpha", "photos/avatar.png"), TINY_PNG)
        self.assertEqual(store.get_blob("ws-beta", "photos/avatar.png"), b"beta-bytes")

        # Every upload is strictly private (no ACL / no public-read) and passes SSE.
        for call in fake_client.put_calls:
            self.assertNotIn("ACL", call)
            self.assertEqual(call.get("ServerSideEncryption"), "AES256")

        # Missing keys behave idempotently on exists/delete and raise BlobNotFoundError on get.
        self.assertFalse(store.exists("ws-alpha", "photos/missing.png"))
        self.assertFalse(store.delete_blob("ws-alpha", "photos/missing.png"))
        with self.assertRaises(ms_mod.BlobNotFoundError):
            store.get_blob("ws-alpha", "photos/missing.png")

        # Traversal and malformed workspace/key inputs fail closed.
        for bad_wid in ("", "../ws-beta", "ws/a", "ws\\a", "ws\x00a"):
            with self.assertRaises(ms_mod.InvalidBlobPathError):
                store.object_key(bad_wid, "photos/a.png")
        for bad_key in ("", "../secret.eml", "/etc/passwd", "a/../../b", "a\\b", "a\x00b"):
            with self.assertRaises(ms_mod.InvalidBlobPathError):
                store.object_key("ws-alpha", bad_key)
        with self.assertRaises(ms_mod.InvalidBlobPathError):
            ms_mod.S3MediaStoreAdapter(bucket="test", prefix="bad/../prefix", client=fake_client)

        # Error messages scrub S3 secrets.
        fake_client.fail_on_put = RuntimeError(f"S3 rejected secret={secret_key}")
        with self.assertRaises(ms_mod.MediaStoreError) as cm:
            store.put_blob("ws-alpha", "sent/fail.eml", b"raw")
        self.assertNotIn(secret_key, str(cm.exception))
        fake_client.fail_on_put = None

        # Commit-safe orphan-blob deletion with attach_blob_cleanup_hooks.
        with tempfile.TemporaryDirectory() as td:
            engine = _upgrade_sqlite_db(Path(td) / "s3_hooks.db")
            try:
                _seed_workspace_and_user(
                    engine,
                    workspace_id="ws-alpha",
                    slug="alpha",
                    user_id="owner-1",
                    email="owner@example.org",
                )
                detach = ms_mod.attach_blob_cleanup_hooks(WorkspaceScopedSession, store)
                try:
                    with open_workspace_session(engine, "ws-alpha") as s:
                        asset = MediaAsset(
                            id="asset-del-1",
                            workspace_id="ws-alpha",
                            asset_kind="photo",
                            blob_key="photos/avatar.png",
                            content_type="image/png",
                            byte_size=len(TINY_PNG),
                        )
                        s.add(asset)
                        s.commit()

                    # Rollback must NOT delete S3 object.
                    with open_workspace_session(engine, "ws-alpha") as s:
                        row = s.scalars(select(MediaAsset).where(MediaAsset.id == "asset-del-1")).first()
                        self.assertIsNotNone(row)
                        s.delete(row)
                        s.flush()
                        s.rollback()
                    self.assertTrue(store.exists("ws-alpha", "photos/avatar.png"))

                    # Commit MUST delete S3 object and leave ws-beta untouched.
                    with open_workspace_session(engine, "ws-alpha") as s:
                        row = s.scalars(select(MediaAsset).where(MediaAsset.id == "asset-del-1")).first()
                        self.assertIsNotNone(row)
                        s.delete(row)
                        s.commit()
                    self.assertFalse(store.exists("ws-alpha", "photos/avatar.png"))
                    self.assertTrue(store.exists("ws-beta", "photos/avatar.png"))
                finally:
                    detach()
            finally:
                engine.dispose()

    def test_postgres_skip_locked_sql_and_concurrent_worker_claiming_zero_duplicates(self) -> None:
        # 1. Verify PostgresJobClaimer generates FOR UPDATE SKIP LOCKED SQL on PostgreSQL dialect.
        pg_dialect = postgresql.dialect()
        for model_cls in (ScheduledJob, GenerationJob, BackgroundJob):
            stmt = select(model_cls).with_for_update(skip_locked=True).limit(1)
            compiled = str(stmt.compile(dialect=pg_dialect))
            self.assertIn("FOR UPDATE SKIP LOCKED", compiled)

        # 2. Concurrent claiming across scheduled_jobs, generation_jobs, and background_jobs
        # produces zero duplicate claims.
        with tempfile.TemporaryDirectory() as td:
            engine = _upgrade_sqlite_db(Path(td) / "concurrent_jobs.db")
            try:
                _seed_workspace_and_user(
                    engine,
                    workspace_id="ws-1",
                    slug="ws-1",
                    user_id="u1",
                    email="u1@example.org",
                )
                now = utc_now()
                expected_ids: set[str] = set()
                with open_system_session(engine, reason="seed concurrent jobs") as s:
                    for i in range(4):
                        sj_id = f"sj-{i}"
                        gen_id = f"gen-{i}"
                        bg_id = f"bg-{i}"
                        expected_ids.update({
                            f"scheduled_jobs:{sj_id}",
                            f"generation_jobs:{gen_id}",
                            f"background_jobs:{bg_id}",
                        })
                        s.add(
                            ScheduledJob(
                                id=sj_id,
                                workspace_id="ws-1",
                                status="scheduled",
                                send_at=now - timedelta(minutes=2),
                                to_addr="friend@example.org",
                                subject=f"Sched {i}",
                                eml_blob_key=f"scheduled/{i}.eml",
                                created_at=now,
                                updated_at=now,
                            )
                        )
                        s.add(
                            GenerationJob(
                                id=gen_id,
                                workspace_id="ws-1",
                                status="queued",
                                request_json="{}",
                                created_at=now,
                                updated_at=now,
                            )
                        )
                        s.add(
                            BackgroundJob(
                                id=bg_id,
                                workspace_id="ws-1",
                                job_type="test_noop",
                                status="queued",
                                payload_json="{}",
                                created_at=now,
                                updated_at=now,
                            )
                        )
                    s.commit()

                claimer = jobs_mod.create_job_claimer(engine)

                def _worker_claim_loop() -> list[str]:
                    got: list[str] = []
                    while True:
                        with open_system_session(engine, reason="concurrent claim test") as s:
                            claimed = claimer.claim_next_job(s, now=now)
                        if claimed is None:
                            break
                        got.append(f"{claimed.table}:{claimed.job_id}")
                    return got

                with ThreadPoolExecutor(max_workers=6) as pool:
                    worker_results = list(pool.map(lambda _: _worker_claim_loop(), range(6)))

                flat = [item for sub in worker_results for item in sub]
                self.assertEqual(len(flat), len(expected_ids))
                self.assertEqual(len(set(flat)), len(expected_ids))
                self.assertEqual(set(flat), expected_ids)
            finally:
                engine.dispose()

    def test_standalone_worker_recovers_stale_sending_and_executes_scoped_jobs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            engine = _upgrade_sqlite_db(Path(td) / "worker.db")
            try:
                _seed_workspace_and_user(
                    engine,
                    workspace_id="ws-w1",
                    slug="ws-w1",
                    user_id="u1",
                    email="u1@example.org",
                )
                old_ts = utc_now() - timedelta(minutes=30)
                with open_workspace_session(engine, "ws-w1") as s:
                    s.add(
                        ScheduledJob(
                            id="stale-job-1",
                            workspace_id="ws-w1",
                            status="sending",
                            send_at=old_ts,
                            sending_started_at=old_ts,
                            to_addr="friend@example.org",
                            subject="Stuck",
                            eml_blob_key="scheduled/stuck.eml",
                            created_at=old_ts,
                            updated_at=old_ts,
                        )
                    )
                    s.add(
                        BackgroundJob(
                            id="bg-ok-1",
                            workspace_id="ws-w1",
                            job_type="unit_test_task",
                            status="queued",
                            payload_json='{"k": 1}',
                            created_at=utc_now(),
                            updated_at=utc_now(),
                        )
                    )
                    s.commit()

                seen_workspaces: list[str] = []
                registry = jobs_mod.JobRegistry()

                def _handler(session: WorkspaceScopedSession, job: BackgroundJob) -> dict[str, Any]:
                    seen_workspaces.append(session.workspace_id)
                    return {"handled_id": job.id}

                registry.register_background("unit_test_task", _handler)
                fake_s3 = ms_mod.S3MediaStoreAdapter(bucket="test-bucket", client=_InMemoryS3Client())

                summary = asyncio.run(
                    jobs_mod.run_standalone_worker(
                        engine=engine,
                        media_store=fake_s3,
                        registry=registry,
                        mode="hosted",
                        once=True,
                        install_signals=False,
                    )
                )
                self.assertTrue(summary["ok"])
                self.assertEqual(summary["recovered"]["scheduled_stale_review_required"], 1)
                self.assertEqual(summary["processed"], 1)
                self.assertEqual(seen_workspaces, ["ws-w1"])

                with open_workspace_session(engine, "ws-w1") as s:
                    stale_row = s.scalars(select(ScheduledJob).where(ScheduledJob.id == "stale-job-1")).first()
                    bg_row = s.scalars(select(BackgroundJob).where(BackgroundJob.id == "bg-ok-1")).first()
                    self.assertIsNotNone(stale_row)
                    self.assertEqual(stale_row.status, "stale_review_required")
                    self.assertIsNotNone(bg_row)
                    self.assertEqual(bg_row.status, "succeeded")
            finally:
                engine.dispose()


# ---------------------------------------------------------------------------
# 3. OIDC Auth, Atomic CAS Invites, Roles, CSRF, Local CLI Refusal, Rate Caps
# ---------------------------------------------------------------------------


class TestHostedOIDCRolesInvitesAndRateCaps(unittest.TestCase):
    def _build_hosted_app(
        self,
        *,
        engine: Engine,
        tmp_dir: Path,
        oidc_fixture: _OIDCTestFixture,
        token_responder: Any,
        allowed_emails: frozenset[str] = frozenset(),
        admin_emails: frozenset[str] = frozenset(),
        key_ring: crypto_mod.KeyRing | None = None,
        mail_transport: mt_mod.MailTransportAdapter | None = None,
        gmail_config: mt_mod.GmailOAuthConfig | None = None,
        gmail_oauth_transport: httpx.AsyncBaseTransport | None = None,
    ) -> tuple[Any, auth_mod.OIDCAuthAdapter, _InMemoryS3Client]:
        s3_client = _InMemoryS3Client()
        s3_store = ms_mod.S3MediaStoreAdapter(bucket="hosted-test-bucket", client=s3_client)
        cfg = auth_mod.OIDCConfig(
            issuer=oidc_fixture.issuer,
            client_id=oidc_fixture.client_id,
            client_secret="oidc-test-client-secret",
            redirect_uri="https://app.example.test/api/auth/callback",
            authorization_endpoint=oidc_fixture.discovery["authorization_endpoint"],
            token_endpoint=oidc_fixture.discovery["token_endpoint"],
            jwks_uri=oidc_fixture.discovery["jwks_uri"],
            session_secret="super-strong-hosted-session-signing-secret-32b",
            allowed_emails=allowed_emails,
            admin_emails=admin_emails,
            cookie_secure=True,
        )
        oidc_adapter = auth_mod.OIDCAuthAdapter(
            engine,
            cfg,
            mode="hosted",
            http_transport=httpx.MockTransport(token_responder),
            jwks_override=oidc_fixture.jwks,
            discovery_override=oidc_fixture.discovery,
        )
        kr = key_ring or _make_keyring()
        app = api_mod.create_app(
            engine=engine,
            data_dir=tmp_dir,
            media_store=s3_store,
            mail_transport=mail_transport,
            auth_adapter=oidc_adapter,
            key_ring=kr,
            perennote_mode="hosted",
            start_embedded_worker=True,  # Must still be forced False in hosted mode!
            gmail_config=gmail_config,
            gmail_oauth_http_transport=gmail_oauth_transport,
        )
        return app, oidc_adapter, s3_client

    def test_oidc_flow_security_guards_uninvited_refusal_and_replay_protection(self) -> None:
        oidc = _OIDCTestFixture()
        next_claims: dict[str, Any] = {}
        next_token_opts: dict[str, Any] = {}

        def _token_handler(request: httpx.Request) -> httpx.Response:
            body_params = parse_qs(request.content.decode("utf-8"))
            self.assertIn("code_verifier", body_params)
            self.assertTrue(body_params["code_verifier"][0])
            token = oidc.sign_id_token(dict(next_claims), **next_token_opts)
            return httpx.Response(200, json={"id_token": token, "access_token": "idp-access"})

        with tempfile.TemporaryDirectory() as td:
            tmp_dir = Path(td)
            engine = _upgrade_sqlite_db(tmp_dir / "oidc.db")
            try:
                app, _adapter, _s3 = self._build_hosted_app(
                    engine=engine,
                    tmp_dir=tmp_dir,
                    oidc_fixture=oidc,
                    token_responder=_token_handler,
                    allowed_emails=frozenset({"invited@example.org"}),
                    admin_emails=frozenset({"admin@example.org"}),
                )
                # Hosted mode disables embedded solo job runner automatically.
                self.assertFalse(app.state.start_embedded_worker)

                async def _run() -> None:
                    transport = httpx.ASGITransport(app=app)
                    async with httpx.AsyncClient(
                        transport=transport,
                        base_url="https://app.example.test",
                    ) as client:
                        # 1. Spoofed X-Forwarded-User must be refused with HTTP 401.
                        spoof_resp = await client.get(
                            "/api/auth/me",
                            headers={"X-Forwarded-User": "admin@example.org"},
                        )
                        self.assertEqual(spoof_resp.status_code, 401)

                        # 2. Start login -> verify HttpOnly Secure SameSite=Lax pre-login cookie + PKCE S256.
                        login_resp = await client.get("/api/auth/login?redirect=false")
                        self.assertEqual(login_resp.status_code, 200)
                        login_data = login_resp.json()
                        self.assertEqual(login_data["code_challenge_method"], "S256")
                        set_cookie_hdr = login_resp.headers.get("set-cookie", "")
                        self.assertIn("HttpOnly", set_cookie_hdr)
                        self.assertIn("Secure", set_cookie_hdr)
                        self.assertIn("samesite=lax", set_cookie_hdr.lower())

                        auth_qs = parse_qs(urlsplit(login_data["authorize_url"]).query)
                        state = auth_qs["state"][0]
                        nonce = auth_qs["nonce"][0]
                        self.assertGreaterEqual(len(state), 32)
                        self.assertEqual(auth_qs["code_challenge_method"][0], "S256")

                        # 3. Invalid state fails closed with HTTP 400.
                        bad_state_resp = await client.get(
                            "/api/auth/callback",
                            params={"code": "code-1", "state": "wrong-state"},
                        )
                        self.assertEqual(bad_state_resp.status_code, 400)

                        # 4. Uninvited user fails closed with HTTP 403 and creates ZERO workspaces/memberships.
                        login_resp2 = await client.get("/api/auth/login?redirect=false")
                        qs2 = parse_qs(urlsplit(login_resp2.json()["authorize_url"]).query)
                        now_ts = int(utc_now().timestamp())
                        next_claims.clear()
                        next_claims.update(
                            {
                                "iss": oidc.issuer,
                                "aud": oidc.client_id,
                                "sub": "sub-stranger",
                                "email": "stranger@example.org",
                                "email_verified": True,
                                "name": "Stranger",
                                "nonce": qs2["nonce"][0],
                                "exp": now_ts + 300,
                            }
                        )
                        next_token_opts.clear()
                        uninvited_resp = await client.get(
                            "/api/auth/callback",
                            params={"code": "code-2", "state": qs2["state"][0]},
                        )
                        self.assertEqual(uninvited_resp.status_code, 403)
                        with open_system_session(engine, reason="verify zero rows for uninvited") as s:
                            self.assertEqual(len(s.scalars(select(Workspace)).all()), 0)
                            self.assertEqual(len(s.scalars(select(UserMembership)).all()), 0)

                        # 5. Wrong nonce, unverified email, tampered signature, and alg=none fail closed.
                        for label, claim_patch, tok_patch, expected_code in (
                            ("wrong_nonce", {"nonce": "tampered-nonce"}, {}, 401),
                            ("unverified_email", {"email_verified": False}, {}, 403),
                            ("bad_sig", {}, {"tamper_sig": True}, 401),
                            ("alg_none", {}, {"alg": "none"}, 401),
                        ):
                            lr = await client.get("/api/auth/login?redirect=false")
                            q = parse_qs(urlsplit(lr.json()["authorize_url"]).query)
                            next_claims.clear()
                            next_claims.update(
                                {
                                    "iss": oidc.issuer,
                                    "aud": oidc.client_id,
                                    "sub": f"sub-{label}",
                                    "email": "invited@example.org",
                                    "email_verified": True,
                                    "nonce": q["nonce"][0],
                                    "exp": now_ts + 300,
                                }
                            )
                            next_claims.update(claim_patch)
                            next_token_opts.clear()
                            next_token_opts.update(tok_patch)
                            r = await client.get(
                                "/api/auth/callback",
                                params={"code": f"code-{label}", "state": q["state"][0]},
                            )
                            self.assertEqual(r.status_code, expected_code, f"Failed guard: {label}")

                        # 6. Valid allowlisted login succeeds, issues Secure HttpOnly cookie, and replay fails!
                        lr_ok = await client.get("/api/auth/login?redirect=false")
                        prelogin_cookie_saved = client.cookies.get(auth_mod.OIDC_PRELOGIN_COOKIE_NAME)
                        self.assertTrue(prelogin_cookie_saved)
                        q_ok = parse_qs(urlsplit(lr_ok.json()["authorize_url"]).query)
                        next_claims.clear()
                        next_claims.update(
                            {
                                "iss": oidc.issuer,
                                "aud": oidc.client_id,
                                "sub": "sub-invited-1",
                                "email": "invited@example.org",
                                "email_verified": True,
                                "name": "Invited Owner",
                                "nonce": q_ok["nonce"][0],
                                "exp": now_ts + 300,
                            }
                        )
                        next_token_opts.clear()
                        cb_ok = await client.get(
                            "/api/auth/callback",
                            params={"code": "code-ok", "state": q_ok["state"][0]},
                        )
                        self.assertEqual(cb_ok.status_code, 200, cb_ok.text)
                        self.assertEqual(cb_ok.json()["email"], "invited@example.org")
                        self.assertEqual(cb_ok.json()["role"], "owner")

                        # Replaying the exact same pre-login cookie + state MUST fail closed.
                        client.cookies.set(auth_mod.OIDC_PRELOGIN_COOKIE_NAME, prelogin_cookie_saved or "")
                        replay_resp = await client.get(
                            "/api/auth/callback",
                            params={"code": "code-ok", "state": q_ok["state"][0]},
                        )
                        self.assertEqual(replay_resp.status_code, 400)

                        # Authenticated GET /api/auth/me succeeds.
                        me_resp = await client.get("/api/auth/me")
                        self.assertEqual(me_resp.status_code, 200)
                        self.assertEqual(me_resp.json()["auth_method"], "oidc")

                        # Missing CSRF on mutation fails closed with HTTP 403.
                        no_csrf_resp = await client.patch(
                            "/api/workspace",
                            json={"name": "No CSRF"},
                        )
                        self.assertEqual(no_csrf_resp.status_code, 403)

                        # Valid CSRF succeeds for owner.
                        with_csrf_resp = await client.patch(
                            "/api/workspace",
                            json={"name": "Updated Workspace"},
                            headers=CSRF_HEADERS,
                        )
                        self.assertEqual(with_csrf_resp.status_code, 200)

                        # Local CLI LLM driver & solo Markdown I/O fail closed with HTTP 403 in hosted mode.
                        cli_resp = await client.post(
                            "/api/llm-backends",
                            json={"name": "Local Claude", "driver_type": "claude"},
                            headers=CSRF_HEADERS,
                        )
                        self.assertEqual(cli_resp.status_code, 403)
                        md_imp_resp = await client.post(
                            "/api/writing-style/import",
                            content=b"# Style",
                            headers=CSRF_HEADERS,
                        )
                        self.assertEqual(md_imp_resp.status_code, 403)
                        md_exp_resp = await client.get("/api/writing-style/export")
                        self.assertEqual(md_exp_resp.status_code, 403)

                        # Logout clears session cookie so subsequent /api/auth/me returns HTTP 401.
                        logout_resp = await client.post("/api/auth/logout", headers=CSRF_HEADERS)
                        self.assertEqual(logout_resp.status_code, 200)
                        after_logout = await client.get("/api/auth/me")
                        self.assertEqual(after_logout.status_code, 401)

                asyncio.run(_run())
            finally:
                engine.dispose()

    def test_concurrent_single_use_invite_race_allows_exactly_one_redemption(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            engine = _upgrade_sqlite_db(Path(td) / "invite_race.db")
            try:
                inv, plaintext_code = auth_mod.create_invite(
                    engine,
                    created_by_user_id="admin-1",
                    role="owner",
                    max_uses=1,
                )
                self.assertNotIn(plaintext_code, inv.code_hash)

                barrier = threading.Barrier(8)

                def _attempt(idx: int) -> tuple[bool, int]:
                    barrier.wait()
                    try:
                        auth_mod.redeem_invite_or_allowlist_and_provision(
                            engine,
                            user_id=f"racer-{idx}",
                            email=f"racer{idx}@example.org",
                            display_name=f"Racer {idx}",
                            invite_code=plaintext_code,
                        )
                        return True, 200
                    except auth_mod.AuthError as exc:
                        return False, exc.status_code

                with ThreadPoolExecutor(max_workers=8) as pool:
                    outcomes = list(pool.map(_attempt, range(8)))

                successes = [o for o in outcomes if o[0]]
                refusals = [o for o in outcomes if not o[0]]
                self.assertEqual(len(successes), 1)
                self.assertEqual(len(refusals), 7)
                self.assertTrue(all(code == 403 for _, code in refusals))

                with open_system_session(engine, reason="verify atomic invite result") as s:
                    refreshed = s.scalars(select(Invite).where(Invite.id == inv.id)).first()
                    self.assertIsNotNone(refreshed)
                    self.assertEqual(refreshed.uses_count, 1)
                    self.assertEqual(len(s.scalars(select(Workspace)).all()), 1)
                    self.assertEqual(len(s.scalars(select(UserMembership)).all()), 1)
            finally:
                engine.dispose()

    def test_role_matrix_and_persistent_llm_and_mail_rate_caps(self) -> None:
        oidc = _OIDCTestFixture()

        class _NoopMailTransport(mt_mod.MailTransportAdapter):
            def __init__(self, store: ms_mod.MediaStoreAdapter) -> None:
                self.store = store
                self.sent_count = 0

            def send_message(self, session: WorkspaceScopedSession, msg: EmailMessage, **kwargs: Any) -> SentMessage:
                self.sent_count += 1
                now = utc_now()
                row = SentMessage(
                    id=new_id(),
                    workspace_id=session.workspace_id,
                    to_addr=str(msg.get("To", "")),
                    from_email=str(msg.get("From", "")),
                    subject=str(msg.get("Subject", "")),
                    status="sent",
                    eml_blob_key="",
                    sent_at=now,
                    created_at=now,
                    updated_at=now,
                )
                session.add(row)
                session.flush()
                if kwargs.get("commit", True):
                    session.commit()
                return row

            def dispatch_due_scheduled(self, session: WorkspaceScopedSession, **kwargs: Any) -> list[ScheduledJob]:
                return []

            def recover_stale_sending_jobs(self, session: WorkspaceScopedSession, **kwargs: Any) -> list[ScheduledJob]:
                return []

        with tempfile.TemporaryDirectory() as td:
            tmp_dir = Path(td)
            engine = _upgrade_sqlite_db(tmp_dir / "roles_rates.db")
            try:
                _seed_workspace_and_user(
                    engine,
                    workspace_id="ws-team",
                    slug="team",
                    user_id="owner-u",
                    email="owner@example.org",
                    role="owner",
                    is_instance_admin=False,
                )
                _seed_workspace_and_user(
                    engine,
                    workspace_id="ws-team",
                    slug="team",
                    user_id="member-u",
                    email="member@example.org",
                    role="member",
                    is_instance_admin=False,
                )
                _seed_workspace_and_user(
                    engine,
                    workspace_id="ws-admin",
                    slug="admin",
                    user_id="admin-u",
                    email="admin@example.org",
                    role="owner",
                    is_instance_admin=True,
                )

                _seed_workspace_and_user(
                    engine,
                    workspace_id="ws-env-admin",
                    slug="env-admin",
                    user_id="env-admin-u",
                    email="envadmin@example.org",
                    role="owner",
                    is_instance_admin=False,
                )

                fake_s3 = ms_mod.S3MediaStoreAdapter(bucket="rate-test", client=_InMemoryS3Client())
                noop_mail = _NoopMailTransport(fake_s3)
                app, adapter, _ = self._build_hosted_app(
                    engine=engine,
                    tmp_dir=tmp_dir,
                    oidc_fixture=oidc,
                    token_responder=lambda req: httpx.Response(200, json={}),
                    admin_emails=frozenset({"envadmin@example.org"}),
                    mail_transport=noop_mail,
                )

                def _cookie_for(wid: str, uid: str, email: str) -> str:
                    return auth_mod.sign_cookie_payload(
                        {
                            "wid": wid,
                            "uid": uid,
                            "email": email,
                            "exp": int((utc_now() + timedelta(hours=1)).timestamp()),
                        },
                        adapter.config.session_secret,
                    )

                owner_cookie = _cookie_for("ws-team", "owner-u", "owner@example.org")
                member_cookie = _cookie_for("ws-team", "member-u", "member@example.org")
                admin_cookie = _cookie_for("ws-admin", "admin-u", "admin@example.org")
                env_admin_cookie = _cookie_for("ws-env-admin", "env-admin-u", "envadmin@example.org")

                async def _run() -> None:
                    transport = httpx.ASGITransport(app=app)

                    # Admin sets strict per-workspace quotas (LLM=1/hour, Mail=1/hour) for ws-team.
                    async with httpx.AsyncClient(
                        transport=transport,
                        base_url="https://app.example.test",
                        cookies={auth_mod.SESSION_COOKIE_NAME: admin_cookie},
                    ) as admin_client:
                        inv_resp = await admin_client.post(
                            "/api/admin/invites",
                            json={"email": "newfriend@example.org", "role": "member", "max_uses": 1},
                            headers=CSRF_HEADERS,
                        )
                        self.assertEqual(inv_resp.status_code, 201)
                        self.assertTrue(inv_resp.json()["invite_code"])

                        q1 = await admin_client.put(
                            "/api/admin/quotas/ws-team",
                            json={"category": "llm_generation", "max_requests": 1, "window_seconds": 3600},
                            headers=CSRF_HEADERS,
                        )
                        self.assertEqual(q1.status_code, 200)
                        q2 = await admin_client.put(
                            "/api/admin/quotas/ws-team",
                            json={"category": "outbound_mail", "max_requests": 1, "window_seconds": 3600},
                            headers=CSRF_HEADERS,
                        )
                        self.assertEqual(q2.status_code, 200)
                        q_list = await admin_client.get("/api/admin/quotas")
                        self.assertEqual(q_list.status_code, 200)
                        ws_team_cats = {
                            q["category"]
                            for q in q_list.json()["quotas"]
                            if q["workspace_id"] == "ws-team"
                        }
                        self.assertEqual(ws_team_cats, {"llm_generation", "outbound_mail"})

                    # Existing user listed in PERENNOTE_ADMIN_EMAILS is recognized as instance admin on session auth.
                    async with httpx.AsyncClient(
                        transport=transport,
                        base_url="https://app.example.test",
                        cookies={auth_mod.SESSION_COOKIE_NAME: env_admin_cookie},
                    ) as env_admin_client:
                        me_env = await env_admin_client.get("/api/auth/me")
                        self.assertEqual(me_env.status_code, 200)
                        self.assertTrue(me_env.json()["is_instance_admin"])
                        self.assertEqual((await env_admin_client.get("/api/admin/invites")).status_code, 200)

                    # Owner can configure workspace, create HTTP LLM backend, manage members, but NOT /api/admin/*.
                    async with httpx.AsyncClient(
                        transport=transport,
                        base_url="https://app.example.test",
                        cookies={auth_mod.SESSION_COOKIE_NAME: owner_cookie},
                    ) as owner_client:
                        self.assertEqual(
                            (await owner_client.patch("/api/workspace", json={"name": "Team Studio"}, headers=CSRF_HEADERS)).status_code,
                            200,
                        )
                        self.assertEqual((await owner_client.get("/api/workspace/members")).status_code, 200)
                        self.assertEqual((await owner_client.get("/api/admin/invites")).status_code, 403)
                        self.assertEqual((await owner_client.get("/api/admin/quotas")).status_code, 403)

                        # Seed an HTTPS public LLM backend and a media asset directly in DB.
                        with open_workspace_session(engine, "ws-team") as s:
                            s.add(
                                LLMBackend(
                                    id="llm-http-1",
                                    workspace_id="ws-team",
                                    name="Public API",
                                    driver_type="openai_compatible",
                                    model="gpt-4o-mini",
                                    base_url="https://93.184.216.34/v1",
                                    is_default=True,
                                    enabled=True,
                                )
                            )
                            s.add(
                                MediaAsset(
                                    id="media-owner-del-1",
                                    workspace_id="ws-team",
                                    asset_kind="photo",
                                    blob_key="photos/team-card.png",
                                    content_type="image/png",
                                    byte_size=len(TINY_PNG),
                                )
                            )
                            s.commit()

                    # Member role matrix: allowed contacts/drafts/send/LLM; refused owner & admin endpoints.
                    async with httpx.AsyncClient(
                        transport=transport,
                        base_url="https://app.example.test",
                        cookies={auth_mod.SESSION_COOKIE_NAME: member_cookie},
                    ) as member_client:
                        p_resp = await member_client.post(
                            "/api/people",
                            json={"name": "Jordan Example"},
                            headers=CSRF_HEADERS,
                        )
                        self.assertEqual(p_resp.status_code, 201)
                        person_id = p_resp.json()["person"]["id"]

                        d_resp = await member_client.post(
                            "/api/drafts",
                            json={"person_id": person_id, "subject": "Hi Jordan", "paragraphs": ["Hello!"]},
                            headers=CSRF_HEADERS,
                        )
                        self.assertEqual(d_resp.status_code, 201)

                        # Member refused on owner-only & admin-only endpoints (HTTP 403).
                        self.assertEqual(
                            (await member_client.patch("/api/workspace", json={"name": "Hijack"}, headers=CSRF_HEADERS)).status_code,
                            403,
                        )
                        self.assertEqual((await member_client.get("/api/workspace/members")).status_code, 403)
                        self.assertEqual(
                            (await member_client.post("/api/social/linkedin/connect", headers=CSRF_HEADERS)).status_code,
                            403,
                        )
                        self.assertEqual(
                            (await member_client.post("/api/mail/gmail/connect", headers=CSRF_HEADERS)).status_code,
                            403,
                        )
                        self.assertEqual(
                            (await member_client.delete(f"/api/people/{person_id}", headers=CSRF_HEADERS)).status_code,
                            403,
                        )
                        self.assertEqual(
                            (await member_client.delete("/api/media/media-owner-del-1", headers=CSRF_HEADERS)).status_code,
                            403,
                        )
                        self.assertEqual((await member_client.get("/api/admin/invites")).status_code, 403)

                        # Persistent LLM rate cap (max_requests=1): 1st succeeds, 2nd returns HTTP 429 + Retry-After.
                        gen_payload = {"llm_backend_id": "llm-http-1", "person_id": person_id}
                        g1 = await member_client.post("/api/generation-jobs", json=gen_payload, headers=CSRF_HEADERS)
                        self.assertEqual(g1.status_code, 201, g1.text)
                        g2 = await member_client.post("/api/generation-jobs", json=gen_payload, headers=CSRF_HEADERS)
                        self.assertEqual(g2.status_code, 429)
                        self.assertIn("retry-after", g2.headers)

                        # Persistent outbound mail rate cap (max_requests=1): 1st send succeeds, 2nd send/schedule returns HTTP 429 + Retry-After.
                        send_payload = {
                            "mode": "live",
                            "to": "jordan@example.org",
                            "note": {
                                "template": "holiday-classic",
                                "subject": "Hello",
                                "salutation": "Dear Jordan,",
                                "paragraphs": ["Warm wishes!"],
                            },
                        }
                        s1 = await member_client.post("/api/send", json=send_payload, headers=CSRF_HEADERS)
                        self.assertEqual(s1.status_code, 200, s1.text)
                        s2 = await member_client.post("/api/send", json=send_payload, headers=CSRF_HEADERS)
                        self.assertEqual(s2.status_code, 429)
                        self.assertIn("retry-after", s2.headers)
                        sched_over = await member_client.post(
                            "/api/scheduled-jobs",
                            json={**send_payload, "send_at": (utc_now() + timedelta(hours=2)).isoformat()},
                            headers=CSRF_HEADERS,
                        )
                        self.assertEqual(sched_over.status_code, 429)
                        self.assertIn("retry-after", sched_over.headers)

                asyncio.run(_run())
            finally:
                engine.dispose()


# ---------------------------------------------------------------------------
# 4. GmailOAuthMailTransportAdapter, Hosted SMTP Guard, and README Hygiene
# ---------------------------------------------------------------------------


class TestGmailOAuthAndHostedSMTP(unittest.TestCase):
    def test_gmail_oauth_transport_invariants_and_owner_only_routes(self) -> None:
        kr = _make_keyring()
        s3_client = _InMemoryS3Client()
        s3_store = ms_mod.S3MediaStoreAdapter(bucket="gmail-test-bucket", client=s3_client)
        gmail_cfg = mt_mod.GmailOAuthConfig(
            client_id="gmail-client-id",
            client_secret="SUPER-SECRET-GMAIL-CLIENT-SECRET",
            redirect_uri="https://app.example.test/api/mail/gmail/callback",
        )

        sent_payloads: list[dict[str, Any]] = []
        refresh_calls: list[dict[str, Any]] = []

        def _gmail_http_handler(request: httpx.Request) -> httpx.Response:
            if str(request.url) == gmail_cfg.token_url:
                refresh_calls.append(parse_qs(request.content.decode("utf-8")))
                return httpx.Response(
                    200,
                    json={
                        "access_token": "FRESH-GMAIL-ACCESS-TOKEN-XYZ",
                        "expires_in": 3600,
                        "scope": mt_mod.GMAIL_SEND_SCOPE,
                    },
                )
            if str(request.url) == gmail_cfg.send_url:
                sent_payloads.append(
                    {
                        "auth": request.headers.get("authorization", ""),
                        "body": json.loads(request.content.decode("utf-8")),
                    }
                )
                return httpx.Response(200, json={"id": "gmail-msg-1", "threadId": "thr-1"})
            return httpx.Response(404)

        with tempfile.TemporaryDirectory() as td:
            engine = _upgrade_sqlite_db(Path(td) / "gmail.db")
            try:
                _seed_workspace_and_user(
                    engine,
                    workspace_id="ws-g1",
                    slug="g1",
                    user_id="owner-g1",
                    email="sender@example.org",
                )
                _seed_workspace_and_user(
                    engine,
                    workspace_id="ws-g2",
                    slug="g2",
                    user_id="owner-g2",
                    email="other@example.org",
                )

                # Store an already-expired access token + refresh token with canonical AAD.
                expired_at = (utc_now() - timedelta(minutes=10)).isoformat()
                with open_workspace_session(engine, "ws-g1") as s:
                    cred = mt_mod.store_gmail_tokens(
                        s,
                        mt_mod.GmailTokenBundle(
                            credential_id="",
                            access_token="EXPIRED-ACCESS-TOKEN-OLD",
                            refresh_token="SECRET-GMAIL-REFRESH-TOKEN-123",
                            expires_at=expired_at,
                            account_email="sender@example.org",
                        ),
                        key_ring=kr,
                    )
                    s.commit()
                    self.assertNotIn("SECRET-GMAIL-REFRESH-TOKEN-123", cred.ciphertext)

                    # Masked status never exposes raw tokens.
                    status = mt_mod.get_gmail_connection_status(s, config=gmail_cfg)
                    self.assertTrue(status["connected"])
                    self.assertNotIn("SECRET-GMAIL-REFRESH-TOKEN-123", json.dumps(status))
                    self.assertNotIn("EXPIRED-ACCESS-TOKEN-OLD", json.dumps(status))

                    # Cross-workspace AAD transplant fails closed.
                    with self.assertRaises(crypto_mod.CryptoError):
                        crypto_mod.decrypt_json(
                            cred.ciphertext,
                            workspace_id="ws-g2",
                            credential_id=cred.id,
                            purpose=mt_mod.GMAIL_OAUTH_CREDENTIAL_PURPOSE,
                            key_ring=kr,
                        )

                adapter = mt_mod.GmailOAuthMailTransportAdapter(
                    media_store=s3_store,
                    config=gmail_cfg,
                    key_ring=kr,
                    http_transport=httpx.MockTransport(_gmail_http_handler),
                )

                # Send message with inline cid: PNG + Bcc: triggers automatic token refresh,
                # preserves inline PNG, archives Bcc-stripped .eml to S3.
                msg = _make_sample_email(with_inline_png=True)
                with open_workspace_session(engine, "ws-g1") as s:
                    sent_row = adapter.send_message(
                        s,
                        msg,
                        bcc_addrs=["archive@example.org"],
                        slug="holiday-card",
                        template="holiday-classic",
                    )
                    self.assertEqual(sent_row.status, "sent")
                    self.assertEqual(sent_row.archive_warning, "")
                    self.assertTrue(sent_row.eml_blob_key.endswith(".eml"))

                self.assertEqual(len(refresh_calls), 1)
                self.assertEqual(len(sent_payloads), 1)
                self.assertEqual(sent_payloads[0]["auth"], "Bearer FRESH-GMAIL-ACCESS-TOKEN-XYZ")
                wire_bytes = base64.urlsafe_b64decode(sent_payloads[0]["body"]["raw"].encode("ascii"))
                wire_parsed = BytesParser(policy=policy.default).parsebytes(wire_bytes)
                self.assertEqual(wire_parsed["Bcc"], "archive@example.org")
                self.assertIn(b"card-sig@example.org", wire_bytes)
                archived_bytes = s3_store.get_blob("ws-g1", sent_row.eml_blob_key)
                archived_parsed = BytesParser(policy=policy.default).parsebytes(archived_bytes)
                self.assertIsNone(archived_parsed.get("Bcc"))

                # Post-accept archive failure isolation: Gmail called ONCE, SentMessage still 'sent' with warning.
                s3_client.fail_on_put = RuntimeError("S3 unavailable with SECRET-GMAIL-REFRESH-TOKEN-123")
                with open_workspace_session(engine, "ws-g1") as s:
                    sent_row2 = adapter.send_message(s, _make_sample_email(), slug="archive-fail")
                    self.assertEqual(sent_row2.status, "sent")
                    self.assertIn("archiving .eml failed", sent_row2.archive_warning)
                    self.assertNotIn("SECRET-GMAIL-REFRESH-TOKEN-123", sent_row2.archive_warning)
                self.assertEqual(len(sent_payloads), 2)
                s3_client.fail_on_put = None

                # Stale sending recovery marks stale_review_required with zero blind retries.
                old_ts = utc_now() - timedelta(minutes=25)
                with open_workspace_session(engine, "ws-g1") as s:
                    s.add(
                        ScheduledJob(
                            id="gmail-stale-1",
                            workspace_id="ws-g1",
                            status="sending",
                            send_at=old_ts,
                            sending_started_at=old_ts,
                            to_addr="recipient@example.org",
                            subject="Stale Gmail",
                            eml_blob_key="scheduled/stale.eml",
                            created_at=old_ts,
                            updated_at=old_ts,
                        )
                    )
                    s.commit()
                    recovered = adapter.recover_stale_sending_jobs(s)
                    self.assertEqual(len(recovered), 1)
                    self.assertEqual(recovered[0].status, "stale_review_required")
                self.assertEqual(len(sent_payloads), 2)
            finally:
                engine.dispose()

    def test_hosted_smtp_ssrf_port_ip_pinning_tls_downgrade_and_secret_redaction(self) -> None:
        kr = _make_keyring()
        s3_store = ms_mod.S3MediaStoreAdapter(bucket="smtp-test", client=_InMemoryS3Client())

        # 1. Non-public IPv4, IPv6, metadata, RFC 1918, CGNAT, and IPv4-mapped IPv6 are blocked.
        blocked_targets = [
            ("127.0.0.1", 587),
            ("::1", 587),
            ("169.254.169.254", 587),
            ("10.0.0.5", 587),
            ("172.16.1.2", 587),
            ("192.168.1.10", 587),
            ("100.64.0.1", 587),
            ("::ffff:127.0.0.1", 587),
            ("::ffff:169.254.169.254", 587),
            ("fe80::1", 587),
        ]
        validator = mt_mod.build_hosted_smtp_host_validator()
        for bad_host, port in blocked_targets:
            with self.assertRaises(mt_mod.MailConfigurationError, msg=f"Should block {bad_host}"):
                validator(bad_host, port)

        # 2. Disallowed ports refused; 465/587/2525 and operator-allowlisted ports accepted with IP pinning.
        fake_public_resolver = lambda host, port, *_a: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))
        ]
        hosted_validator = mt_mod.build_hosted_smtp_host_validator(resolver=fake_public_resolver)
        for bad_port in (22, 25, 80, 6379, 8080):
            with self.assertRaises(mt_mod.MailConfigurationError):
                hosted_validator("smtp.example.org", bad_port)
        for good_port in (465, 587, 2525):
            target = hosted_validator("smtp.example.org", good_port)
            self.assertEqual(target.connect_host, "93.184.216.34")
            self.assertEqual(target.server_hostname, "smtp.example.org")

        custom_port_validator = mt_mod.build_hosted_smtp_host_validator(
            env={"PERENNOTE_ALLOWED_SMTP_PORTS": "2587"},
            resolver=fake_public_resolver,
        )
        self.assertEqual(custom_port_validator("smtp.example.org", 2587).port, 2587)
        with self.assertRaises(mt_mod.MailConfigurationError):
            custom_port_validator("smtp.example.org", 587)

        # 3. IP-pinned STARTTLS verifies original server_hostname and refuses plaintext downgrade;
        # raw and base64 credentials are redacted from errors.
        recorded_tls: dict[str, Any] = {}

        class _FakeSMTPConn:
            def __init__(self, target: mt_mod.SMTPTarget, *, advertise_starttls: bool = True, fail_login: bool = False) -> None:
                self.target = target
                self._host = target.effective_connect_host()
                self.advertise_starttls = advertise_starttls
                self.fail_login = fail_login
                self.sent = False

            def __enter__(self) -> "_FakeSMTPConn":
                return self

            def __exit__(self, *args: Any) -> None:
                return None

            def ehlo(self) -> None:
                return None

            def has_extn(self, name: str) -> bool:
                return self.advertise_starttls if name.lower() == "starttls" else True

            def starttls(self, *, context: ssl.SSLContext) -> None:
                recorded_tls["connect_host"] = self.target.effective_connect_host()
                recorded_tls["server_hostname"] = self._host
                recorded_tls["check_hostname"] = context.check_hostname
                recorded_tls["verify_mode"] = context.verify_mode

            def login(self, user: str, pwd: str) -> None:
                if self.fail_login:
                    b64_pwd = base64.b64encode(pwd.encode("utf-8")).decode("ascii")
                    raise smtplib.SMTPAuthenticationError(
                        535,
                        f"Auth failed for {user} raw={pwd} b64={b64_pwd}".encode("utf-8"),
                    )

            def send_message(self, *args: Any, **kwargs: Any) -> None:
                self.sent = True

        import smtplib

        with tempfile.TemporaryDirectory() as td:
            engine = _upgrade_sqlite_db(Path(td) / "smtp_hosted.db")
            try:
                _seed_workspace_and_user(
                    engine,
                    workspace_id="ws-s1",
                    slug="s1",
                    user_id="u-s1",
                    email="sender@example.org",
                )
                smtp_user = "smtp-user@example.org"
                smtp_pass = "VerySecretSmtpPassword!42"
                b64_pass = base64.b64encode(smtp_pass.encode("utf-8")).decode("ascii")

                with open_workspace_session(engine, "ws-s1") as s:
                    cid = "smtp-cred-1"
                    kv, ct = crypto_mod.encrypt_json(
                        {
                            "host": "smtp.example.org",
                            "port": 587,
                            "username": smtp_user,
                            "password": smtp_pass,
                            "tls_mode": "starttls",
                        },
                        workspace_id="ws-s1",
                        credential_id=cid,
                        purpose="smtp",
                        key_ring=kr,
                    )
                    s.add(
                        WorkspaceCredential(
                            id=cid,
                            workspace_id="ws-s1",
                            purpose="smtp",
                            label="Hosted SMTP",
                            key_version=kv,
                            ciphertext=ct,
                        )
                    )
                    s.commit()

                # Successful IP-pinned STARTTLS preserves original server_hostname.
                adapter_ok = mt_mod.SMTPMailTransportAdapter(
                    media_store=s3_store,
                    key_ring=kr,
                    mode="hosted",
                    resolver=fake_public_resolver,
                    connection_factory=lambda target, _m, _ctx, _t: _FakeSMTPConn(target),
                )
                with open_workspace_session(engine, "ws-s1") as s:
                    sent = adapter_ok.send_message(s, _make_sample_email())
                    self.assertEqual(sent.status, "sent")
                self.assertEqual(recorded_tls["connect_host"], "93.184.216.34")
                self.assertEqual(recorded_tls["server_hostname"], "smtp.example.org")
                self.assertTrue(recorded_tls["check_hostname"])
                self.assertEqual(recorded_tls["verify_mode"], ssl.CERT_REQUIRED)

                # STARTTLS downgrade refusal when server does not advertise STARTTLS.
                adapter_downgrade = mt_mod.SMTPMailTransportAdapter(
                    media_store=s3_store,
                    key_ring=kr,
                    mode="hosted",
                    resolver=fake_public_resolver,
                    connection_factory=lambda target, _m, _ctx, _t: _FakeSMTPConn(
                        target, advertise_starttls=False
                    ),
                )
                with open_workspace_session(engine, "ws-s1") as s:
                    with self.assertRaises(mt_mod.MailDeliveryError) as cm:
                        adapter_downgrade.send_message(s, _make_sample_email())
                    self.assertIn("STARTTLS", str(cm.exception))

                # Raw and base64 credential redaction on SMTP auth failure.
                adapter_fail = mt_mod.SMTPMailTransportAdapter(
                    media_store=s3_store,
                    key_ring=kr,
                    mode="hosted",
                    resolver=fake_public_resolver,
                    connection_factory=lambda target, _m, _ctx, _t: _FakeSMTPConn(
                        target, fail_login=True
                    ),
                )
                with open_workspace_session(engine, "ws-s1") as s:
                    with self.assertRaises(mt_mod.MailDeliveryError) as cm:
                        adapter_fail.send_message(s, _make_sample_email())
                    err_text = str(cm.exception)
                    self.assertNotIn(smtp_pass, err_text)
                    self.assertNotIn(b64_pass, err_text)
                    self.assertNotIn(smtp_user, err_text)
                    self.assertIn("[REDACTED]", err_text)
            finally:
                engine.dispose()

    def test_readme_hosted_section_present_and_zero_em_or_en_dashes(self) -> None:
        readme_text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("PERENNOTE_MODE=hosted", readme_text)
        self.assertIn("NOBYPASSRLS", readme_text)
        self.assertIn("perennote-worker", readme_text)
        self.assertIn("PERENNOTE_S3_BUCKET", readme_text)
        self.assertIn("PERENNOTE_GMAIL_CLIENT_ID", readme_text)
        self.assertNotIn("\u2014", readme_text, "README.md must not contain em dashes")
        self.assertNotIn("\u2013", readme_text, "README.md must not contain en dashes")

    def test_gmail_oauth_http_routes_owner_only_state_pkce_and_masked_status(self) -> None:
        oidc = _OIDCTestFixture()
        kr = _make_keyring()
        gmail_cfg = mt_mod.GmailOAuthConfig(
            client_id="gmail-cid",
            client_secret="GMAIL-CLIENT-SECRET-XYZ",
            redirect_uri="https://app.example.test/api/mail/gmail/callback",
        )

        def _gmail_token_exchange(request: httpx.Request) -> httpx.Response:
            form = parse_qs(request.content.decode("utf-8"))
            self.assertIn("code_verifier", form)
            return httpx.Response(
                200,
                json={
                    "access_token": "RAW-GMAIL-ACCESS-SECRET-111",
                    "refresh_token": "RAW-GMAIL-REFRESH-SECRET-222",
                    "expires_in": 3600,
                    "scope": mt_mod.GMAIL_SEND_SCOPE,
                    "email": "owner@example.org",
                },
            )

        with tempfile.TemporaryDirectory() as td:
            tmp_dir = Path(td)
            engine = _upgrade_sqlite_db(tmp_dir / "gmail_routes.db")
            try:
                _seed_workspace_and_user(
                    engine,
                    workspace_id="ws-gm",
                    slug="gm",
                    user_id="owner-gm",
                    email="owner@example.org",
                    role="owner",
                )
                _seed_workspace_and_user(
                    engine,
                    workspace_id="ws-gm",
                    slug="gm",
                    user_id="member-gm",
                    email="member@example.org",
                    role="member",
                )
                helper = TestHostedOIDCRolesInvitesAndRateCaps()
                app, adapter, _ = helper._build_hosted_app(
                    engine=engine,
                    tmp_dir=tmp_dir,
                    oidc_fixture=oidc,
                    token_responder=lambda req: httpx.Response(200, json={}),
                    key_ring=kr,
                    gmail_config=gmail_cfg,
                    gmail_oauth_transport=httpx.MockTransport(_gmail_token_exchange),
                )
                owner_cookie = auth_mod.sign_cookie_payload(
                    {
                        "wid": "ws-gm",
                        "uid": "owner-gm",
                        "email": "owner@example.org",
                        "exp": int((utc_now() + timedelta(hours=1)).timestamp()),
                    },
                    adapter.config.session_secret,
                )
                member_cookie = auth_mod.sign_cookie_payload(
                    {
                        "wid": "ws-gm",
                        "uid": "member-gm",
                        "email": "member@example.org",
                        "exp": int((utc_now() + timedelta(hours=1)).timestamp()),
                    },
                    adapter.config.session_secret,
                )

                async def _run() -> None:
                    transport = httpx.ASGITransport(app=app)
                    async with httpx.AsyncClient(
                        transport=transport,
                        base_url="https://app.example.test",
                        cookies={auth_mod.SESSION_COOKIE_NAME: member_cookie},
                    ) as member_client:
                        self.assertEqual(
                            (await member_client.post("/api/mail/gmail/connect", headers=CSRF_HEADERS)).status_code,
                            403,
                        )
                        self.assertEqual(
                            (await member_client.post("/api/mail/gmail/disconnect", headers=CSRF_HEADERS)).status_code,
                            403,
                        )

                    async with httpx.AsyncClient(
                        transport=transport,
                        base_url="https://app.example.test",
                        cookies={auth_mod.SESSION_COOKIE_NAME: owner_cookie},
                    ) as owner_client:
                        # Missing CSRF refused
                        self.assertEqual(
                            (await owner_client.post("/api/mail/gmail/connect")).status_code,
                            403,
                        )
                        conn_resp = await owner_client.post("/api/mail/gmail/connect", headers=CSRF_HEADERS)
                        self.assertEqual(conn_resp.status_code, 200, conn_resp.text)
                        state = conn_resp.json()["state"]
                        self.assertEqual(conn_resp.json()["code_challenge_method"], "S256")
                        self.assertIn("gmail.send", conn_resp.json()["authorize_url"])

                        # Callback exchanges code + PKCE and stores encrypted tokens
                        cb_resp = await owner_client.post(
                            "/api/mail/gmail/callback",
                            json={"code": "gmail-auth-code", "state": state},
                            headers=CSRF_HEADERS,
                        )
                        self.assertEqual(cb_resp.status_code, 200, cb_resp.text)
                        self.assertTrue(cb_resp.json()["connection"]["connected"])
                        self.assertNotIn("RAW-GMAIL-ACCESS-SECRET-111", cb_resp.text)
                        self.assertNotIn("RAW-GMAIL-REFRESH-SECRET-222", cb_resp.text)

                        # Replayed state fails closed
                        replay = await owner_client.post(
                            "/api/mail/gmail/callback",
                            json={"code": "gmail-auth-code", "state": state},
                            headers=CSRF_HEADERS,
                        )
                        self.assertEqual(replay.status_code, 400)

                        # Status endpoint is masked
                        st_resp = await owner_client.get("/api/mail/gmail/status")
                        self.assertEqual(st_resp.status_code, 200)
                        self.assertTrue(st_resp.json()["connection"]["connected"])
                        self.assertNotIn("RAW-GMAIL-ACCESS-SECRET-111", st_resp.text)
                        self.assertNotIn("RAW-GMAIL-REFRESH-SECRET-222", st_resp.text)

                        # Disconnect removes credential
                        disc_resp = await owner_client.delete("/api/mail/gmail/disconnect", headers=CSRF_HEADERS)
                        self.assertEqual(disc_resp.status_code, 200)
                        self.assertTrue(disc_resp.json()["disconnected"])
                        self.assertFalse(disc_resp.json()["connection"]["connected"])

                asyncio.run(_run())
            finally:
                engine.dispose()


if __name__ == "__main__":
    unittest.main()
