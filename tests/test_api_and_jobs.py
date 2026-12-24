"""Unit and ASGI integration tests for Perennote v1.0.0 FastAPI backend, auth, jobs, SSE, and Apache ProxyPass."""

from __future__ import annotations

import asyncio
import configparser
import io
import json
import os
import re
import socket
import subprocess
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
from sqlalchemy import Engine, event, select
from sqlalchemy.pool import QueuePool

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
from perennote.models import (
    BackgroundJob,
    GenerationJob,
    ScheduledJob,
    SentMessage,
    Workspace,
    WorkspaceCredential,
    utc_now,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
CSRF_HEADERS = {"X-Requested-With": auth_mod.CSRF_REQUESTED_WITH_VALUE}


def _upgrade_sqlite_db(db_path: Path) -> Engine:
    db_url = f"sqlite:///{db_path}"
    cfg = AlembicConfig(str(REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO_ROOT / "perennote" / "migrations"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    alembic_command.upgrade(cfg, "head")
    return create_db_engine(db_url)


def _seed_workspace(engine: Engine, *, workspace_id: str, slug: str, name: str) -> str:
    now = utc_now()
    with open_system_session(engine, reason="test seed workspace") as session:
        session.add(
            Workspace(
                id=workspace_id,
                name=name,
                slug=slug,
                from_name=f"{name} Sender",
                from_email=f"{slug}@example.com",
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
    cred_id = f"cred-{workspace_id}"
    key_ver, env_json = crypto_mod.encrypt_json(
        {
            "host": "smtp.example.com",
            "port": 587,
            "username": f"{workspace_id}@example.com",
            "password": "super-secret-smtp-password",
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


class _RecordingSMTPServer:
    """Fake smtplib.SMTP context manager recording sent messages and optional blocking delay."""

    def __init__(
        self,
        records: list[dict[str, Any]],
        *,
        delay_seconds: float = 0.0,
        started_event: threading.Event | None = None,
        release_event: threading.Event | None = None,
    ) -> None:
        self._records = records
        self._delay_seconds = delay_seconds
        self._started_event = started_event
        self._release_event = release_event

    def __enter__(self) -> "_RecordingSMTPServer":
        return self

    def __exit__(self, *_args: Any) -> None:
        return None

    def ehlo(self) -> tuple[int, bytes]:
        return (250, b"OK")

    def starttls(self, context: Any = None) -> tuple[int, bytes]:
        return (220, b"Ready")

    def login(self, user: str, password: str) -> tuple[int, bytes]:
        return (235, b"OK")

    def send_message(
        self,
        msg: EmailMessage,
        from_addr: str | None = None,
        to_addrs: list[str] | None = None,
    ) -> dict[str, Any]:
        if self._started_event is not None:
            self._started_event.set()
        if self._release_event is not None:
            self._release_event.wait(timeout=5.0)
        elif self._delay_seconds > 0:
            time.sleep(self._delay_seconds)
        self._records.append(
            {
                "from_addr": from_addr,
                "to_addrs": list(to_addrs or []),
                "to_header": str(msg.get("To", "")),
                "subject": str(msg.get("Subject", "")),
            }
        )
        return {}


class _StaticWorkspaceAuthAdapter(auth_mod.AuthAdapter):
    """Test helper routing requests by explicit header to exercise cross-workspace isolation."""

    def __init__(self, default_workspace_id: str) -> None:
        self.default_workspace_id = default_workspace_id

    def authenticate(self, request: Any) -> auth_mod.AuthContext:
        wid = (request.headers.get("x-test-workspace") or self.default_workspace_id).strip()
        return auth_mod.AuthContext(
            workspace_id=wid,
            user_id=f"user-{wid}",
            email=f"user-{wid}@example.com",
            role="owner",
            is_instance_admin=True,
            auth_method="test",
        )


class TestAuthAdapterAndCSRF(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.base = Path(self._td.name)
        self.engine = _upgrade_sqlite_db(self.base / "auth.db")
        _seed_workspace(self.engine, workspace_id="ws-solo", slug="solo", name="Solo")

    def tearDown(self) -> None:
        self.engine.dispose()
        self._td.cleanup()

    async def test_reverse_proxy_uds_permissions_and_non_solo_fail_closed(self) -> None:
        strict_dir = self.base / "uds_strict"
        strict_dir.mkdir(mode=0o700)
        os.chmod(strict_dir, 0o700)
        uds_strict = strict_dir / "perennote.sock"

        group_dir = self.base / "uds_group"
        group_dir.mkdir(mode=0o750)
        os.chmod(group_dir, 0o750)
        uds_group = group_dir / "perennote.sock"

        loose_dir = self.base / "uds_loose"
        loose_dir.mkdir(mode=0o755)
        os.chmod(loose_dir, 0o755)
        uds_loose = loose_dir / "perennote.sock"

        # 0700 UDS succeeds over Unix transport
        app_strict = api_mod.create_app(
            engine=self.engine,
            data_dir=self.base / "data1",
            auth_adapter=auth_mod.ReverseProxyAuthAdapter(
                self.engine, mode="solo", uds_path=uds_strict
            ),
            start_embedded_worker=False,
        )
        transport = httpx.ASGITransport(app=app_strict, client=("unix", 0))
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
            resp = await client.get("/api/auth/me", headers={"X-Forwarded-User": "alice@example.com"})
            self.assertEqual(resp.status_code, 200)
            body = resp.json()
            self.assertEqual(body["workspace_id"], "ws-solo")
            self.assertEqual(body["user_id"], "alice@example.com")
            self.assertEqual(body["email"], "alice@example.com")
            self.assertEqual(body["role"], "owner")
            self.assertTrue(body["is_instance_admin"])

        # Non-UDS TCP client rejected when only UDS is configured
        tcp_transport = httpx.ASGITransport(app=app_strict, client=("127.0.0.1", 55555))
        async with httpx.AsyncClient(transport=tcp_transport, base_url="http://localhost") as client:
            resp = await client.get("/api/auth/me", headers={"X-Forwarded-User": "alice@example.com"})
            self.assertEqual(resp.status_code, 403)

        # 0750 UDS (mode & 0o007 == 0) succeeds
        app_group = api_mod.create_app(
            engine=self.engine,
            data_dir=self.base / "data2",
            auth_adapter=auth_mod.ReverseProxyAuthAdapter(
                self.engine, mode="solo", uds_path=uds_group
            ),
            start_embedded_worker=False,
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app_group, client=("", 0)),
            base_url="http://localhost",
        ) as client:
            resp = await client.get("/api/auth/me", headers={"X-Forwarded-User": "alice@example.com"})
            self.assertEqual(resp.status_code, 200)

        # 0755 UDS (world accessible) fails closed with 403
        app_loose = api_mod.create_app(
            engine=self.engine,
            data_dir=self.base / "data3",
            auth_adapter=auth_mod.ReverseProxyAuthAdapter(
                self.engine, mode="solo", uds_path=uds_loose
            ),
            start_embedded_worker=False,
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app_loose, client=("unix", 0)),
            base_url="http://localhost",
        ) as client:
            resp = await client.get("/api/auth/me", headers={"X-Forwarded-User": "alice@example.com"})
            self.assertEqual(resp.status_code, 403)

        # Non-solo modes (hosted, empty, invalid) fail closed even on restricted UDS
        for bad_mode in ("hosted", "", "unknown"):
            app_bad = api_mod.create_app(
                engine=self.engine,
                data_dir=self.base / f"data-bad-{bad_mode or 'empty'}",
                auth_adapter=auth_mod.ReverseProxyAuthAdapter(
                    self.engine, mode=bad_mode, uds_path=uds_strict
                ),
                start_embedded_worker=False,
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app_bad, client=("unix", 0)),
                base_url="http://localhost",
            ) as client:
                resp = await client.get("/api/auth/me", headers={"X-Forwarded-User": "alice@example.com"})
                self.assertEqual(resp.status_code, 403, f"Expected 403 for mode={bad_mode!r}")

    async def test_reverse_proxy_shared_secret_loopback_and_header_validation(self) -> None:
        secret = "proxy-shared-secret-value-9876"
        app = api_mod.create_app(
            engine=self.engine,
            data_dir=self.base / "data-secret",
            auth_adapter=auth_mod.ReverseProxyAuthAdapter(
                self.engine, mode="solo", proxy_secret=secret
            ),
            start_embedded_worker=False,
        )

        # Valid loopback + secret + user succeeds
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 43210)),
            base_url="http://localhost",
        ) as client:
            ok = await client.get(
                "/api/auth/me",
                headers={
                    "X-Perennote-Proxy-Secret": secret,
                    "X-Forwarded-User": "owner@example.com",
                },
            )
            self.assertEqual(ok.status_code, 200)
            self.assertEqual(ok.json()["user_id"], "owner@example.com")

            # Missing or wrong secret rejected 403
            r_no_secret = await client.get(
                "/api/auth/me", headers={"X-Forwarded-User": "owner@example.com"}
            )
            self.assertEqual(r_no_secret.status_code, 403)

            r_bad_secret = await client.get(
                "/api/auth/me",
                headers={
                    "X-Perennote-Proxy-Secret": "wrong-secret",
                    "X-Forwarded-User": "owner@example.com",
                },
            )
            self.assertEqual(r_bad_secret.status_code, 403)

            # Missing, empty, whitespace, and literal "(null)" X-Forwarded-User rejected 401
            for bad_headers in (
                {"X-Perennote-Proxy-Secret": secret},
                {"X-Perennote-Proxy-Secret": secret, "X-Forwarded-User": ""},
                {"X-Perennote-Proxy-Secret": secret, "X-Forwarded-User": "   "},
                {"X-Perennote-Proxy-Secret": secret, "X-Forwarded-User": "(null)"},
                {"X-Perennote-Proxy-Secret": secret, "X-Forwarded-User": "(NULL)"},
            ):
                r_bad_user = await client.get("/api/auth/me", headers=bad_headers)
                self.assertEqual(r_bad_user.status_code, 401, f"Failed for {bad_headers!r}")

        # Non-loopback peer rejected 403 even with valid secret
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("198.51.100.25", 43210)),
            base_url="http://localhost",
        ) as client:
            r_remote = await client.get(
                "/api/auth/me",
                headers={
                    "X-Perennote-Proxy-Secret": secret,
                    "X-Forwarded-User": "owner@example.com",
                },
            )
            self.assertEqual(r_remote.status_code, 403)

    async def test_local_dev_adapter_ignores_x_forwarded_user_and_enforces_loopback(self) -> None:
        app = api_mod.create_app(
            engine=self.engine,
            data_dir=self.base / "data-dev",
            auth_adapter=auth_mod.LocalDevAuthAdapter(
                self.engine, mode="solo", user_id="dev-owner", email="dev@localhost"
            ),
            start_embedded_worker=False,
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 12345)),
            base_url="http://localhost",
        ) as client:
            resp = await client.get(
                "/api/auth/me",
                headers={"X-Forwarded-User": "spoofed-attacker@evil.example"},
            )
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.json()["user_id"], "dev-owner")
            self.assertEqual(resp.json()["auth_method"], "local_dev")

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("203.0.113.5", 12345)),
            base_url="http://localhost",
        ) as client:
            resp = await client.get("/api/auth/me")
            self.assertEqual(resp.status_code, 403)

    async def test_csrf_enforced_across_post_put_patch_delete(self) -> None:
        app = api_mod.create_app(
            engine=self.engine,
            data_dir=self.base / "data-csrf",
            auth_adapter=auth_mod.LocalDevAuthAdapter(self.engine, mode="solo"),
            start_embedded_worker=False,
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 12345)),
            base_url="http://localhost:8855",
        ) as client:
            # Missing CSRF header/token refused on POST
            r_no_csrf = await client.post(
                "/api/people",
                json={"name": "No CSRF"},
                headers={"Origin": "http://localhost:8855"},
            )
            self.assertEqual(r_no_csrf.status_code, 403)

            # Cross-origin Origin refused even with X-Requested-With
            r_bad_origin = await client.post(
                "/api/people",
                json={"name": "Evil Origin"},
                headers={
                    "Origin": "https://evil.example",
                    "X-Requested-With": "perennote-app",
                },
            )
            self.assertEqual(r_bad_origin.status_code, 403)

            # Origin: null refused
            r_null_origin = await client.post(
                "/api/people",
                json={"name": "Null Origin"},
                headers={"Origin": "null", "X-Requested-With": "perennote-app"},
            )
            self.assertEqual(r_null_origin.status_code, 403)

            # Cross-origin Referer refused
            r_bad_referer = await client.post(
                "/api/people",
                json={"name": "Evil Referer"},
                headers={
                    "Referer": "https://evil.example/form",
                    "X-Requested-With": "perennote-app",
                },
            )
            self.assertEqual(r_bad_referer.status_code, 403)

            # Obtain SameSite CSRF cookie from /api/auth/me and test double-submit token
            me = await client.get("/api/auth/me")
            self.assertEqual(me.status_code, 200)
            csrf_token = me.json()["csrf_token"]
            self.assertTrue(csrf_token)

            # Wrong X-CSRF-Token rejected 403
            r_wrong_tok = await client.post(
                "/api/people",
                json={"name": "Wrong Token"},
                headers={
                    "Origin": "http://localhost:8855",
                    "X-CSRF-Token": "wrong-token",
                },
            )
            self.assertEqual(r_wrong_tok.status_code, 403)

            # Matching X-CSRF-Token + cookie + same-origin Origin succeeds
            created = await client.post(
                "/api/people",
                json={"name": "Valid CSRF Person"},
                headers={
                    "Origin": "http://localhost:8855",
                    "X-CSRF-Token": csrf_token,
                },
            )
            self.assertEqual(created.status_code, 201)
            pid = created.json()["person"]["id"]

            # PUT, PATCH, DELETE also refuse missing CSRF header
            self.assertEqual(
                (await client.put(f"/api/people/{pid}", json={"circle": "Friends"})).status_code,
                403,
            )
            self.assertEqual(
                (await client.patch(f"/api/people/{pid}", json={"circle": "Friends"})).status_code,
                403,
            )
            self.assertEqual((await client.delete(f"/api/people/{pid}")).status_code, 403)

            # With valid CSRF header they succeed
            self.assertEqual(
                (
                    await client.patch(
                        f"/api/people/{pid}",
                        json={"circle": "Friends"},
                        headers={"Origin": "http://localhost:8855", "X-CSRF-Token": csrf_token},
                    )
                ).status_code,
                200,
            )
            self.assertEqual(
                (
                    await client.delete(
                        f"/api/people/{pid}",
                        headers={"Origin": "http://localhost:8855", "X-CSRF-Token": csrf_token},
                    )
                ).status_code,
                200,
            )

        # ReverseProxyAuthAdapter: appended X-Forwarded-Host uses rightmost trusted host and rejects userinfo
        proxy_secret = "csrf-proxy-secret"
        proxy_app = api_mod.create_app(
            engine=self.engine,
            data_dir=self.base / "data-csrf-proxy",
            auth_adapter=auth_mod.ReverseProxyAuthAdapter(
                self.engine, mode="solo", proxy_secret=proxy_secret
            ),
            start_embedded_worker=False,
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=proxy_app, client=("127.0.0.1", 12345)),
            base_url="http://localhost",
        ) as pclient:
            # Spoofed leftmost X-Forwarded-Host must NOT allow evil.example Origin
            r_spoof_xfh = await pclient.post(
                "/api/people",
                json={"name": "Spoofed XFH"},
                headers={
                    "X-Perennote-Proxy-Secret": proxy_secret,
                    "X-Forwarded-User": "owner@example.com",
                    "X-Forwarded-Host": "evil.example, app.example.com",
                    "Origin": "https://evil.example",
                    "X-Requested-With": "perennote-app",
                },
            )
            self.assertEqual(r_spoof_xfh.status_code, 403)

            # Userinfo injection in X-Forwarded-Host fails closed
            r_userinfo_xfh = await pclient.post(
                "/api/people",
                json={"name": "Userinfo XFH"},
                headers={
                    "X-Perennote-Proxy-Secret": proxy_secret,
                    "X-Forwarded-User": "owner@example.com",
                    "X-Forwarded-Host": "app.example.com@evil.example",
                    "Origin": "https://evil.example",
                    "X-Requested-With": "perennote-app",
                },
            )
            self.assertEqual(r_userinfo_xfh.status_code, 403)

            # Rightmost trusted host in X-Forwarded-Host succeeds for matching Origin
            r_valid_xfh = await pclient.post(
                "/api/people",
                json={"name": "Trusted XFH"},
                headers={
                    "X-Perennote-Proxy-Secret": proxy_secret,
                    "X-Forwarded-User": "owner@example.com",
                    "X-Forwarded-Host": "evil.example, app.example.com",
                    "Origin": "https://app.example.com",
                    "X-Requested-With": "perennote-app",
                },
            )
            self.assertEqual(r_valid_xfh.status_code, 201)


class TestAsyncJobRunnerAndRecovery(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.base = Path(self._td.name)
        self.engine = _upgrade_sqlite_db(self.base / "jobs.db")
        self.media_store = ms_mod.LocalMediaStoreAdapter(self.base / "media")
        self.ws_id = _seed_workspace(self.engine, workspace_id="ws-jobs", slug="jobs", name="Jobs")
        self.key_ring = crypto_mod.KeyRing(keys={"v1": b"k" * 32}, active_version="v1")
        _seed_smtp_credential(self.engine, self.ws_id, self.key_ring)

    def tearDown(self) -> None:
        self.engine.dispose()
        self._td.cleanup()

    async def test_single_loop_lock_refuses_second_runner_and_multi_worker_env(self) -> None:
        lock_file = self.base / "worker.lock"
        runner1 = jobs_mod.AsyncJobRunner(
            engine=self.engine,
            media_store=self.media_store,
            lock_path=lock_file,
            poll_interval_seconds=0.05,
        )
        runner2 = jobs_mod.AsyncJobRunner(
            engine=self.engine,
            media_store=self.media_store,
            lock_path=lock_file,
            poll_interval_seconds=0.05,
        )

        await runner1.start()
        try:
            with self.assertRaises(jobs_mod.SingleLoopLockError):
                await runner2.start()
        finally:
            await runner1.stop()

        # After clean stop and lock release, runner2 starts and stops cleanly
        await runner2.start()
        self.assertTrue(runner2.is_running)
        await runner2.stop()
        self.assertFalse(runner2.is_running)

        # Multi-worker solo env configuration is refused
        with self.assertRaises(jobs_mod.SingleLoopLockError):
            jobs_mod.validate_solo_worker_count(
                {"PERENNOTE_MODE": "solo", "WEB_CONCURRENCY": "4"}
            )

    async def test_startup_recovery_transitions_stale_sending_without_blind_smtp_retry(self) -> None:
        sent_records: list[dict[str, Any]] = []
        transport = mt_mod.SMTPMailTransportAdapter(
            media_store=self.media_store,
            key_ring=self.key_ring,
            connection_factory=lambda *_a, **_kw: _RecordingSMTPServer(sent_records),
        )
        stale_started = utc_now() - timedelta(minutes=30)
        with open_workspace_session(self.engine, self.ws_id) as session:
            session.add(
                ScheduledJob(
                    id="job-stale-1",
                    workspace_id=self.ws_id,
                    status="sending",
                    send_at=stale_started,
                    sending_started_at=stale_started,
                    to_addr="friend@example.com",
                    subject="Holiday Note",
                    eml_blob_key="scheduled/job-stale-1.eml",
                    created_at=stale_started,
                    updated_at=stale_started,
                )
            )
            session.commit()

        runner = jobs_mod.AsyncJobRunner(
            engine=self.engine,
            media_store=self.media_store,
            mail_transport=transport,
            lock_path=self.base / "recovery.lock",
            poll_interval_seconds=0.05,
        )
        await runner.start()
        await runner.stop()

        with open_workspace_session(self.engine, self.ws_id) as session:
            row = session.scalars(select(ScheduledJob).where(ScheduledJob.id == "job-stale-1")).first()
            self.assertIsNotNone(row)
            assert row is not None
            self.assertEqual(row.status, "stale_review_required")
            self.assertIn("Automatic retry is disabled", row.error)
        self.assertEqual(len(sent_records), 0)

        # Fallback recovery when mail_transport is None still honors stale_sending_timeout
        with open_workspace_session(self.engine, self.ws_id) as session:
            session.add(
                ScheduledJob(
                    id="job-stale-no-transport",
                    workspace_id=self.ws_id,
                    status="sending",
                    send_at=stale_started,
                    sending_started_at=stale_started,
                    to_addr="friend2@example.com",
                    subject="Holiday Note 2",
                    eml_blob_key="scheduled/job-stale-2.eml",
                    created_at=stale_started,
                    updated_at=stale_started,
                )
            )
            session.commit()
        runner_no_mt = jobs_mod.AsyncJobRunner(
            engine=self.engine,
            media_store=self.media_store,
            mail_transport=None,
            stale_sending_timeout=timedelta(minutes=5),
            lock_path=self.base / "recovery-nomt.lock",
            poll_interval_seconds=0.05,
        )
        counts = await runner_no_mt.recover_stale_jobs()
        self.assertEqual(counts["scheduled_stale_review_required"], 1)
        with open_workspace_session(self.engine, self.ws_id) as session:
            row2 = session.scalars(
                select(ScheduledJob).where(ScheduledJob.id == "job-stale-no-transport")
            ).first()
            assert row2 is not None
            self.assertEqual(row2.status, "stale_review_required")

    async def test_timeout_transitions_to_timed_out_and_redacts_secrets_in_errors(self) -> None:
        registry = jobs_mod.JobRegistry()

        async def slow_handler(_session: WorkspaceScopedSession, _job: BackgroundJob) -> dict[str, Any]:
            await asyncio.sleep(5.0)
            return {"never": True}

        synthetic_bearer = "eyJhbGci" + "OiJIUzI1NiJ9.syntheticpayload"
        synthetic_ant_key = "sk-ant-" + "syntheticredaction1234567890"
        synthetic_proj_key = "sk-proj-" + "syntheticredaction1234567890"
        synthetic_gh_tok = "ghp_" + "1234567890" + "abcdef"

        def failing_handler(_session: WorkspaceScopedSession, _job: BackgroundJob) -> dict[str, Any]:
            raise RuntimeError(
                f"Upstream failed: Authorization: Bearer {synthetic_bearer} "
                f"api_key={synthetic_ant_key} https://alice:hunter2@smtp.example.com"
            )

        def failing_gen_handler(_session: WorkspaceScopedSession, _job: GenerationJob) -> list[dict[str, Any]]:
            raise RuntimeError(f"x-api-key: {synthetic_proj_key} token={synthetic_gh_tok}")

        registry.register_background("slow_task", slow_handler)
        registry.register_background("fail_task", failing_handler)
        registry.register_generation(failing_gen_handler)

        now = utc_now()
        with open_workspace_session(self.engine, self.ws_id) as session:
            session.add(
                BackgroundJob(
                    id="bg-timeout",
                    workspace_id=self.ws_id,
                    job_type="slow_task",
                    status="queued",
                    timeout_seconds=1,
                    created_at=now,
                    updated_at=now,
                )
            )
            session.add(
                BackgroundJob(
                    id="bg-redact",
                    workspace_id=self.ws_id,
                    job_type="fail_task",
                    status="queued",
                    timeout_seconds=5,
                    created_at=now + timedelta(seconds=1),
                    updated_at=now + timedelta(seconds=1),
                )
            )
            session.add(
                GenerationJob(
                    id="gen-redact",
                    workspace_id=self.ws_id,
                    status="queued",
                    timeout_seconds=5,
                    created_at=now,
                    updated_at=now,
                )
            )
            session.commit()

        runner = jobs_mod.AsyncJobRunner(
            engine=self.engine,
            media_store=self.media_store,
            registry=registry,
            poll_interval_seconds=0.05,
        )
        # Process all three queued jobs deterministically
        for _ in range(3):
            claimed = await runner.run_once()
            self.assertIsNotNone(claimed)

        with open_workspace_session(self.engine, self.ws_id) as session:
            bg_to = session.scalars(select(BackgroundJob).where(BackgroundJob.id == "bg-timeout")).first()
            bg_red = session.scalars(select(BackgroundJob).where(BackgroundJob.id == "bg-redact")).first()
            gen_red = session.scalars(select(GenerationJob).where(GenerationJob.id == "gen-redact")).first()
            assert bg_to is not None and bg_red is not None and gen_red is not None

            self.assertEqual(bg_to.status, "timed_out")
            self.assertIsNotNone(bg_to.finished_at)

            self.assertEqual(bg_red.status, "failed")
            self.assertNotIn("syntheticpayload", bg_red.error)
            self.assertNotIn(synthetic_ant_key, bg_red.error)
            self.assertNotIn("hunter2", bg_red.error)
            self.assertIn("[REDACTED]", bg_red.error)

            self.assertEqual(gen_red.status, "failed")
            self.assertNotIn(synthetic_proj_key, gen_red.error)
            self.assertNotIn(synthetic_gh_tok, gen_red.error)
            self.assertIn("[REDACTED]", gen_red.error)

    async def test_blocking_smtp_dispatch_does_not_stall_concurrent_http_requests(self) -> None:
        sent_records: list[dict[str, Any]] = []
        smtp_started = threading.Event()
        smtp_release = threading.Event()

        transport = mt_mod.SMTPMailTransportAdapter(
            media_store=self.media_store,
            key_ring=self.key_ring,
            connection_factory=lambda *_a, **_kw: _RecordingSMTPServer(
                sent_records,
                started_event=smtp_started,
                release_event=smtp_release,
            ),
        )
        runner = jobs_mod.AsyncJobRunner(
            engine=self.engine,
            media_store=self.media_store,
            mail_transport=transport,
            lock_path=self.base / "nonblock.lock",
            poll_interval_seconds=0.05,
        )
        app = api_mod.create_app(
            engine=self.engine,
            data_dir=self.base / "nonblock-data",
            media_store=self.media_store,
            mail_transport=transport,
            auth_adapter=_StaticWorkspaceAuthAdapter(self.ws_id),
            job_runner=runner,
            start_embedded_worker=True,
        )

        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 12345)),
                base_url="http://localhost",
            ) as client:
                # Create person and schedule an immediately due email
                p_resp = await client.post(
                    "/api/people",
                    json={
                        "name": "Sam Example",
                        "channels": [
                            {"channel_type": "email", "value": "sam@example.com", "is_primary": True}
                        ],
                    },
                    headers=CSRF_HEADERS,
                )
                self.assertEqual(p_resp.status_code, 201)
                pid = p_resp.json()["person"]["id"]

                due_iso = (utc_now() - timedelta(seconds=5)).isoformat()
                sched_resp = await client.post(
                    "/api/scheduled-jobs",
                    json={
                        "person_id": pid,
                        "mode": "live",
                        "send_at": due_iso,
                        "to": "sam@example.com",
                        "note": {
                            "template": "holiday-classic",
                            "subject": "Warm wishes",
                            "salutation": "Dear Sam,",
                            "paragraphs": ["Thinking of you!"],
                            "closing": "Warmly,",
                        },
                    },
                    headers=CSRF_HEADERS,
                )
                self.assertEqual(sched_resp.status_code, 201)
                job_id = sched_resp.json()["job"]["id"]

                # Wait until the blocking SMTP call is actively executing on a worker thread
                for _ in range(100):
                    if smtp_started.is_set():
                        break
                    await asyncio.sleep(0.02)
                self.assertTrue(smtp_started.is_set(), "Scheduled SMTP dispatch did not start.")

                # While SMTP is blocked waiting on smtp_release, HTTP requests must stay fast
                t0 = time.monotonic()
                h_resp = await client.get("/api/health")
                p_list = await client.get("/api/people")
                elapsed = time.monotonic() - t0
                self.assertEqual(h_resp.status_code, 200)
                self.assertEqual(p_list.status_code, 200)
                self.assertLess(elapsed, 0.5)

                # Release SMTP and verify job transitions to sent and records interaction
                smtp_release.set()
                final_status = ""
                for _ in range(100):
                    j_resp = await client.get(f"/api/scheduled-jobs/{job_id}")
                    final_status = j_resp.json()["job"]["status"]
                    if final_status == "sent":
                        break
                    await asyncio.sleep(0.02)
                self.assertEqual(final_status, "sent")
                self.assertEqual(len(sent_records), 1)

                inter_resp = await client.get(f"/api/interactions?person_id={pid}")
                self.assertEqual(inter_resp.status_code, 200)
                self.assertEqual(len(inter_resp.json()["interactions"]), 1)


class TestPRMAPIAndDatabasePolledSSE(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.base = Path(self._td.name)
        self.db_path = self.base / "prm.db"
        self.engine = _upgrade_sqlite_db(self.db_path)
        self.media_store = ms_mod.LocalMediaStoreAdapter(self.base / "media")
        self.ws_a = _seed_workspace(self.engine, workspace_id="ws-a", slug="alpha", name="Alpha")
        self.ws_b = _seed_workspace(self.engine, workspace_id="ws-b", slug="beta", name="Beta")
        self.key_ring = crypto_mod.KeyRing(keys={"v1": b"m" * 32}, active_version="v1")
        _seed_smtp_credential(self.engine, self.ws_a, self.key_ring)
        self.sent_records: list[dict[str, Any]] = []
        self.mail_transport = mt_mod.SMTPMailTransportAdapter(
            media_store=self.media_store,
            key_ring=self.key_ring,
            connection_factory=lambda *_a, **_kw: _RecordingSMTPServer(self.sent_records),
        )
        self.app = api_mod.create_app(
            engine=self.engine,
            data_dir=self.base / "data",
            media_store=self.media_store,
            mail_transport=self.mail_transport,
            auth_adapter=_StaticWorkspaceAuthAdapter(self.ws_a),
            start_embedded_worker=False,
            sse_poll_interval=0.03,
        )

    def tearDown(self) -> None:
        self.engine.dispose()
        self._td.cleanup()

    async def test_people_channels_directory_promote_households_and_security_headers(self) -> None:
        async with self.app.router.lifespan_context(self.app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self.app, client=("127.0.0.1", 12345)),
                base_url="http://localhost",
            ) as client:
                # Security headers check
                health = await client.get("/api/health")
                self.assertEqual(health.status_code, 200)
                self.assertEqual(health.headers.get("x-content-type-options"), "nosniff")
                self.assertEqual(health.headers.get("referrer-policy"), "no-referrer")
                self.assertEqual(health.headers.get("cache-control"), "no-store")

                # Create person + channels
                p_create = await client.post(
                    "/api/people",
                    json={
                        "name": "Elena Vance",
                        "salutation_name": "Elena",
                        "circle": "Mentors",
                        "affiliation": "Civic Lab",
                        "channels": [
                            {
                                "channel_type": "email",
                                "label": "personal",
                                "value": "elena@example.com",
                                "is_primary": True,
                                "verified": True,
                            }
                        ],
                    },
                    headers=CSRF_HEADERS,
                )
                self.assertEqual(p_create.status_code, 201)
                pid = p_create.json()["person"]["id"]

                # Add secondary email channel and promote it to primary
                ch_add = await client.post(
                    f"/api/people/{pid}/channels",
                    json={
                        "channel_type": "email",
                        "label": "work",
                        "value": "elena@civic.example",
                        "is_primary": True,
                    },
                    headers=CSRF_HEADERS,
                )
                self.assertEqual(ch_add.status_code, 201)
                ch_list = (await client.get(f"/api/people/{pid}/channels")).json()["channels"]
                primaries = [c["value"] for c in ch_list if c["is_primary"]]
                self.assertEqual(primaries, ["elena@civic.example"])

                # Cross-workspace isolation: workspace B cannot read workspace A's person
                cross_get = await client.get(
                    f"/api/people/{pid}", headers={"X-Test-Workspace": self.ws_b}
                )
                self.assertEqual(cross_get.status_code, 404)

                # Directory search and promote does not pollute people until promoted
                d_create = await client.post(
                    "/api/directory",
                    json={
                        "name": "Marcus Chen",
                        "organization": "Harbor Robotics",
                        "role_at_export": "Director",
                        "export_email": "marcus@harbor.example",
                        "linkedin_url": "https://www.linkedin.com/in/marcus-chen",
                    },
                    headers=CSRF_HEADERS,
                )
                self.assertEqual(d_create.status_code, 201)
                did = d_create.json()["entry"]["id"]

                people_before = (await client.get("/api/people")).json()["people"]
                self.assertEqual(len(people_before), 1)

                dir_search = (await client.get("/api/directory?q=Harbor")).json()["entries"]
                self.assertEqual(len(dir_search), 1)
                self.assertEqual(dir_search[0]["id"], did)

                promoted = await client.post(
                    f"/api/directory/{did}/promote",
                    json={"circle": "Colleagues"},
                    headers=CSRF_HEADERS,
                )
                self.assertEqual(promoted.status_code, 200)
                self.assertFalse(promoted.json()["already_promoted"])
                promoted_pid = promoted.json()["person"]["id"]
                self.assertEqual(promoted.json()["entry"]["promoted_person_id"], promoted_pid)
                self.assertEqual(len(promoted.json()["person"]["channels"]), 2)

                # Repeat promote is idempotent
                promoted_again = await client.post(
                    f"/api/directory/{did}/promote",
                    json={},
                    headers=CSRF_HEADERS,
                )
                self.assertEqual(promoted_again.status_code, 200)
                self.assertTrue(promoted_again.json()["already_promoted"])
                self.assertEqual(promoted_again.json()["person"]["id"], promoted_pid)

                # Household creation with members
                hh_resp = await client.post(
                    "/api/households",
                    json={
                        "name": "Vance-Chen Household",
                        "salutation_name": "Elena and Marcus",
                        "member_ids": [pid, promoted_pid],
                    },
                    headers=CSRF_HEADERS,
                )
                self.assertEqual(hh_resp.status_code, 201)
                self.assertEqual(len(hh_resp.json()["household"]["member_ids"]), 2)

    async def test_today_upcoming_year_boundary_rollover_and_cadence_exclusion(self) -> None:
        async with self.app.router.lifespan_context(self.app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self.app, client=("127.0.0.1", 12345)),
                base_url="http://localhost",
            ) as client:
                # Person 1: Jan 5 birthday (year-boundary rollover from Dec 20) + overdue cadence
                p1 = (
                    await client.post(
                        "/api/people",
                        json={
                            "name": "Avery Rollover",
                            "keep_in_touch_days": 30,
                            "last_contacted_at": "2026-10-01T12:00:00Z",
                            "occasions": [
                                {
                                    "occasion_type": "birthday",
                                    "label": "Birthday",
                                    "month": 1,
                                    "day": 5,
                                    "recurrence": "annual",
                                }
                            ],
                        },
                        headers=CSRF_HEADERS,
                    )
                ).json()["person"]["id"]

                # Person 2: Dec 20 birthday (today) + recently contacted within 30d cadence (must be excluded)
                p2 = (
                    await client.post(
                        "/api/people",
                        json={
                            "name": "Jordan Today",
                            "keep_in_touch_days": 30,
                            "last_contacted_at": "2026-12-10T12:00:00Z",
                            "occasions": [
                                {
                                    "occasion_type": "birthday",
                                    "label": "Birthday",
                                    "month": 12,
                                    "day": 20,
                                    "recurrence": "annual",
                                }
                            ],
                        },
                        headers=CSRF_HEADERS,
                    )
                ).json()["person"]["id"]

                # Person 3: Feb 15 anniversary (outside 30d, inside 60d) + never contacted (overdue)
                p3 = (
                    await client.post(
                        "/api/people",
                        json={
                            "name": "Casey Later",
                            "keep_in_touch_days": 14,
                            "occasions": [
                                {
                                    "occasion_type": "anniversary",
                                    "label": "Anniversary",
                                    "month": 2,
                                    "day": 15,
                                    "recurrence": "annual",
                                }
                            ],
                        },
                        headers=CSRF_HEADERS,
                    )
                ).json()["person"]["id"]

                resp_30 = await client.get("/api/today-upcoming?as_of=2026-12-20&days=30")
                self.assertEqual(resp_30.status_code, 200)
                data_30 = resp_30.json()

                self.assertEqual([t["person_id"] for t in data_30["today"]], [p2])
                upcoming_by_person = {u["person_id"]: u for u in data_30["upcoming_occasions"]}
                self.assertEqual(set(upcoming_by_person.keys()), {p1, p2})
                self.assertEqual(upcoming_by_person[p1]["next_date"], "2027-01-05")
                self.assertEqual(upcoming_by_person[p1]["days_until"], 16)
                self.assertNotIn(p3, upcoming_by_person)

                overdue_ids = {c["person_id"] for c in data_30["overdue_contacts"]}
                self.assertEqual(overdue_ids, {p1, p3})
                self.assertNotIn(p2, overdue_ids)

                # Expanding lookahead window to 60 days brings Feb 15 into view
                resp_60 = await client.get("/api/today-upcoming?as_of=2026-12-20&days=60")
                self.assertEqual(resp_60.status_code, 200)
                upcoming_60_ids = {u["person_id"] for u in resp_60.json()["upcoming_occasions"]}
                self.assertIn(p3, upcoming_60_ids)

                # Updating occasion raw_date re-parses month/day/year
                occs = (await client.get(f"/api/people/{p3}/occasion-dates")).json()["occasion_dates"]
                self.assertEqual(len(occs), 1)
                patched_occ = await client.patch(
                    f"/api/occasion-dates/{occs[0]['id']}",
                    json={"raw_date": "1995-12-25"},
                    headers=CSRF_HEADERS,
                )
                self.assertEqual(patched_occ.status_code, 200)
                occ_body = patched_occ.json()["occasion_date"]
                self.assertEqual((occ_body["year"], occ_body["month"], occ_body["day"]), (1995, 12, 25))

    async def test_campaigns_ad_hoc_drafts_xor_target_mismatch_and_snapshotted_to_addrs(self) -> None:
        async with self.app.router.lifespan_context(self.app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self.app, client=("127.0.0.1", 12345)),
                base_url="http://localhost",
            ) as client:
                p1 = (
                    await client.post(
                        "/api/people",
                        json={
                            "name": "Alice Home",
                            "channels": [
                                {"channel_type": "email", "value": "alice-primary@example.com", "is_primary": True},
                                {"channel_type": "email", "value": "alice-alt@example.com", "is_primary": False},
                            ],
                        },
                        headers=CSRF_HEADERS,
                    )
                ).json()["person"]["id"]
                p2 = (
                    await client.post(
                        "/api/people",
                        json={
                            "name": "Bob Home",
                            "channels": [
                                {"channel_type": "email", "value": "bob-primary@example.com", "is_primary": True},
                            ],
                        },
                        headers=CSRF_HEADERS,
                    )
                ).json()["person"]["id"]
                hh = (
                    await client.post(
                        "/api/households",
                        json={"name": "Home Family", "member_ids": [p1, p2]},
                        headers=CSRF_HEADERS,
                    )
                ).json()["household"]["id"]

                # Ad-hoc household draft (campaign_item_id = NULL) snapshots primary emails
                ad_hoc = await client.post(
                    "/api/drafts",
                    json={
                        "household_id": hh,
                        "occasion_type": "thanks",
                        "subject": "Thank you!",
                        "paragraphs": ["So grateful for dinner."],
                    },
                    headers=CSRF_HEADERS,
                )
                self.assertEqual(ad_hoc.status_code, 201)
                draft_obj = ad_hoc.json()["draft"]
                self.assertIsNone(draft_obj["campaign_item_id"])
                self.assertEqual(
                    draft_obj["to_addrs"],
                    ["alice-primary@example.com", "bob-primary@example.com"],
                )

                # Snapshotted to_addrs is editable
                edited = await client.patch(
                    f"/api/drafts/{draft_obj['id']}",
                    json={"to_addrs": ["alice-alt@example.com"]},
                    headers=CSRF_HEADERS,
                )
                self.assertEqual(edited.status_code, 200)
                self.assertEqual(edited.json()["draft"]["to_addrs"], ["alice-alt@example.com"])

                # XOR refusal on drafts (both set, or neither set) -> 422
                self.assertEqual(
                    (
                        await client.post(
                            "/api/drafts",
                            json={"person_id": p1, "household_id": hh},
                            headers=CSRF_HEADERS,
                        )
                    ).status_code,
                    422,
                )
                self.assertEqual(
                    (
                        await client.post("/api/drafts", json={}, headers=CSRF_HEADERS)
                    ).status_code,
                    422,
                )

                # Campaign and campaign item XOR + target mismatch checks
                camp = (
                    await client.post(
                        "/api/campaigns",
                        json={"name": "2026 Holidays", "occasion_type": "holiday"},
                        headers=CSRF_HEADERS,
                    )
                ).json()["campaign"]["id"]

                self.assertEqual(
                    (
                        await client.post(
                            f"/api/campaigns/{camp}/items",
                            json={"person_id": p1, "household_id": hh},
                            headers=CSRF_HEADERS,
                        )
                    ).status_code,
                    422,
                )
                self.assertEqual(
                    (
                        await client.post(
                            f"/api/campaigns/{camp}/items",
                            json={},
                            headers=CSRF_HEADERS,
                        )
                    ).status_code,
                    422,
                )

                ci = (
                    await client.post(
                        f"/api/campaigns/{camp}/items",
                        json={"person_id": p1, "decision": "Draft"},
                        headers=CSRF_HEADERS,
                    )
                ).json()["item"]["id"]

                # Draft with mismatched target vs campaign_item -> 422
                bad_link = await client.post(
                    "/api/drafts",
                    json={"campaign_item_id": ci, "person_id": p2},
                    headers=CSRF_HEADERS,
                )
                self.assertEqual(bad_link.status_code, 422)

                # Matching target succeeds
                good_link = await client.post(
                    "/api/drafts",
                    json={"campaign_item_id": ci, "person_id": p1, "subject": "Seasons Greetings"},
                    headers=CSRF_HEADERS,
                )
                self.assertEqual(good_link.status_code, 201)

                # Bidirectional guard: mutating campaign_item target away from linked draft -> 422
                bad_ci_update = await client.patch(
                    f"/api/campaign-items/{ci}",
                    json={"person_id": p2},
                    headers=CSRF_HEADERS,
                )
                self.assertEqual(bad_ci_update.status_code, 422)

    async def test_interaction_participants_retained_after_household_change_and_blob_cleanup(self) -> None:
        async with self.app.router.lifespan_context(self.app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self.app, client=("127.0.0.1", 12345)),
                base_url="http://localhost",
            ) as client:
                p1 = (
                    await client.post(
                        "/api/people",
                        json={
                            "name": "Maya One",
                            "channels": [
                                {"channel_type": "email", "value": "maya@example.com", "is_primary": True}
                            ],
                        },
                        headers=CSRF_HEADERS,
                    )
                ).json()["person"]["id"]
                p2 = (
                    await client.post(
                        "/api/people",
                        json={
                            "name": "Noah Two",
                            "channels": [
                                {"channel_type": "email", "value": "noah@example.com", "is_primary": True}
                            ],
                        },
                        headers=CSRF_HEADERS,
                    )
                ).json()["person"]["id"]
                hh = (
                    await client.post(
                        "/api/households",
                        json={"name": "Maya & Noah", "member_ids": [p1, p2]},
                        headers=CSRF_HEADERS,
                    )
                ).json()["household"]["id"]
                draft = (
                    await client.post(
                        "/api/drafts",
                        json={
                            "household_id": hh,
                            "subject": "Happy Holidays!",
                            "salutation": "Dear Maya and Noah,",
                            "paragraphs": ["Wishing you both a wonderful year ahead."],
                            "closing": "Warmly,",
                        },
                        headers=CSRF_HEADERS,
                    )
                ).json()["draft"]

                # Send live email to the household
                send_resp = await client.post(
                    "/api/send",
                    json={"draft_id": draft["id"], "mode": "live"},
                    headers=CSRF_HEADERS,
                )
                self.assertEqual(send_resp.status_code, 200)
                send_body = send_resp.json()
                self.assertTrue(send_body["ok"])
                self.assertEqual(len(self.sent_records), 1)
                self.assertEqual(
                    set(self.sent_records[0]["to_addrs"]),
                    {"maya@example.com", "noah@example.com"},
                )

                # One interaction linked to BOTH participants; both last_contacted_at updated
                inter = send_body["interaction"]
                self.assertEqual(len(inter["participants"]), 2)
                self.assertIsNotNone(
                    (await client.get(f"/api/people/{p1}")).json()["person"]["last_contacted_at"]
                )
                self.assertIsNotNone(
                    (await client.get(f"/api/people/{p2}")).json()["person"]["last_contacted_at"]
                )

                # Noah leaves the household later
                leave_resp = await client.patch(
                    f"/api/people/{p2}",
                    json={"household_id": None},
                    headers=CSRF_HEADERS,
                )
                self.assertEqual(leave_resp.status_code, 200)
                self.assertIsNone(leave_resp.json()["person"]["household_id"])

                # Noah's timeline STILL preserves the historical household interaction
                p2_timeline = (await client.get(f"/api/interactions?person_id={p2}")).json()[
                    "interactions"
                ]
                self.assertEqual(len(p2_timeline), 1)
                self.assertEqual(p2_timeline[0]["id"], inter["id"])

                # Manual touchpoint logging
                manual = await client.post(
                    "/api/interactions",
                    json={
                        "interaction_type": "coffee",
                        "direction": "inbound",
                        "subject": "Morning coffee",
                        "summary": "Caught up near the park.",
                        "person_id": p1,
                    },
                    headers=CSRF_HEADERS,
                )
                self.assertEqual(manual.status_code, 201)
                p1_timeline = (await client.get(f"/api/interactions?person_id={p1}")).json()[
                    "interactions"
                ]
                self.assertEqual(len(p1_timeline), 2)

                # Send a test message (no interaction FK) and delete it -> lifespan cleanup hook removes blob
                test_send = await client.post(
                    "/api/send",
                    json={"draft_id": draft["id"], "mode": "test"},
                    headers=CSRF_HEADERS,
                )
                self.assertEqual(test_send.status_code, 200)
                sm = test_send.json()["sent_message"]
                self.assertTrue(self.media_store.exists(self.ws_a, sm["eml_blob_key"]))

                del_sm = await client.delete(f"/api/sent-messages/{sm['id']}", headers=CSRF_HEADERS)
                self.assertEqual(del_sm.status_code, 200)
                self.assertFalse(self.media_store.exists(self.ws_a, sm["eml_blob_key"]))

                # Schedule a future email and cancel it; second cancel returns 409
                future_iso = (utc_now() + timedelta(days=2)).isoformat()
                sched = await client.post(
                    "/api/scheduled-jobs",
                    json={"draft_id": draft["id"], "mode": "live", "send_at": future_iso},
                    headers=CSRF_HEADERS,
                )
                self.assertEqual(sched.status_code, 201)
                sj_id = sched.json()["job"]["id"]
                cancel1 = await client.post(f"/api/scheduled-jobs/{sj_id}/cancel", headers=CSRF_HEADERS)
                self.assertEqual(cancel1.status_code, 200)
                self.assertEqual(cancel1.json()["job"]["status"], "cancelled")
                cancel2 = await client.post(f"/api/scheduled-jobs/{sj_id}/cancel", headers=CSRF_HEADERS)
                self.assertEqual(cancel2.status_code, 409)

                # Invalid target on /api/send must fail BEFORE transmitting SMTP
                sent_before = len(self.sent_records)
                r_bad_xor = await client.post(
                    "/api/send",
                    json={
                        "person_id": p1,
                        "household_id": hh,
                        "mode": "live",
                        "to": "maya@example.com",
                        "note": {"subject": "Bad", "paragraphs": ["Hi"]},
                    },
                    headers=CSRF_HEADERS,
                )
                self.assertEqual(r_bad_xor.status_code, 422)
                r_missing_person = await client.post(
                    "/api/send",
                    json={
                        "person_id": "nonexistent-person-id",
                        "mode": "live",
                        "to": "maya@example.com",
                        "note": {"subject": "Bad", "paragraphs": ["Hi"]},
                    },
                    headers=CSRF_HEADERS,
                )
                self.assertEqual(r_missing_person.status_code, 404)
                self.assertEqual(len(self.sent_records), sent_before)

    async def test_templates_preview_and_xlsx_import_export_roundtrip(self) -> None:
        async with self.app.router.lifespan_context(self.app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self.app, client=("127.0.0.1", 12345)),
                base_url="http://localhost",
            ) as client:
                t_resp = await client.get("/api/templates")
                self.assertEqual(t_resp.status_code, 200)
                self.assertGreater(len(t_resp.json()["templates"]), 0)

                prev_resp = await client.post(
                    "/api/preview",
                    json={
                        "template": "holiday-classic",
                        "subject": "Preview Subject",
                        "salutation": "Dear Friend,",
                        "paragraphs": ["Hello from FastAPI!"],
                        "closing": "Warmly,",
                    },
                    headers=CSRF_HEADERS,
                )
                self.assertEqual(prev_resp.status_code, 200)
                self.assertIn("Hello from FastAPI!", prev_resp.json()["html"])
                self.assertIn("Dear Friend,", prev_resp.json()["text"])

                # Seed person (with hyperlink & comment) + directory in workspace A, export .xlsx,
                # and re-import into a fresh workspace database through FastAPI endpoints.
                await client.post(
                    "/api/people",
                    json={
                        "name": "Export Person",
                        "address_source": "Personal notes",
                        "address_source_url": "https://example.org/source",
                        "extra_comments": {"contact": "Met at summer conference"},
                        "channels": [
                            {"channel_type": "email", "value": "export@example.com", "is_primary": True}
                        ],
                    },
                    headers=CSRF_HEADERS,
                )
                await client.post(
                    "/api/directory",
                    json={"name": "Export Dir", "organization": "Acme"},
                    headers=CSRF_HEADERS,
                )

                exp = await client.get("/api/xlsx/export")
                self.assertEqual(exp.status_code, 200)
                self.assertIn("spreadsheetml", exp.headers["content-type"])
                xlsx_bytes = exp.content
                self.assertTrue(xlsx_bytes.startswith(b"PK\x03\x04"))

            fresh_engine = _upgrade_sqlite_db(self.base / "fresh_import.db")
            try:
                fresh_ws = _seed_workspace(
                    fresh_engine, workspace_id="ws-fresh", slug="fresh", name="Fresh"
                )
                fresh_app = api_mod.create_app(
                    engine=fresh_engine,
                    data_dir=self.base / "fresh-data",
                    media_store=ms_mod.LocalMediaStoreAdapter(self.base / "fresh-media"),
                    auth_adapter=_StaticWorkspaceAuthAdapter(fresh_ws),
                    start_embedded_worker=False,
                )
                async with fresh_app.router.lifespan_context(fresh_app):
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=fresh_app, client=("127.0.0.1", 12345)),
                        base_url="http://localhost",
                    ) as fresh_client:
                        imp = await fresh_client.post(
                            "/api/xlsx/import",
                            files={
                                "file": (
                                    "contacts.xlsx",
                                    io.BytesIO(xlsx_bytes),
                                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                                )
                            },
                            headers=CSRF_HEADERS,
                        )
                        self.assertEqual(imp.status_code, 200, imp.text)
                        stats = imp.json()["stats"]
                        self.assertEqual(stats["people_imported"], 1)
                        self.assertEqual(stats["directory_imported"], 1)

                        imported_people = (await fresh_client.get("/api/people")).json()["people"]
                        self.assertEqual([p["name"] for p in imported_people], ["Export Person"])
                        self.assertEqual(
                            imported_people[0]["address_source_url"], "https://example.org/source"
                        )
                        self.assertEqual(
                            imported_people[0]["extra_comments"].get("contact"),
                            "Met at summer conference",
                        )
                        imported_dir = (await fresh_client.get("/api/directory")).json()["entries"]
                        self.assertEqual([d["name"] for d in imported_dir], ["Export Dir"])
            finally:
                fresh_engine.dispose()

    async def test_sse_cross_tenant_404_redaction_session_release_and_terminal_close(self) -> None:
        # Use a strict single-connection QueuePool (pool_size=1, max_overflow=0) so if the SSE
        # stream held a DB connection across sleep ticks, any concurrent API request would timeout!
        sse_db = self.base / "sse_pool.db"
        sse_engine = _upgrade_sqlite_db(sse_db)
        sse_engine.dispose()
        pooled_engine = create_db_engine(
            f"sqlite:///{sse_db}",
            poolclass=QueuePool,
            pool_size=1,
            max_overflow=0,
            pool_timeout=1.5,
            connect_args={"check_same_thread": False},
        )
        try:
            _seed_workspace(pooled_engine, workspace_id="ws-sse-a", slug="ssea", name="SSE A")
            _seed_workspace(pooled_engine, workspace_id="ws-sse-b", slug="sseb", name="SSE B")

            session_lock = threading.Lock()

            # Track active pooled DB connections on pooled_engine via pool checkout/checkin
            checked_out = 0

            def _on_checkout(_dbapi_conn: Any, _conn_rec: Any, _conn_proxy: Any) -> None:
                nonlocal checked_out
                with session_lock:
                    checked_out += 1

            def _on_checkin(_dbapi_conn: Any, _conn_rec: Any) -> None:
                nonlocal checked_out
                with session_lock:
                    checked_out -= 1

            event.listen(pooled_engine, "checkout", _on_checkout)
            event.listen(pooled_engine, "checkin", _on_checkin)

            now = utc_now()
            with open_workspace_session(pooled_engine, "ws-sse-a") as session:
                session.add(
                    BackgroundJob(
                        id="sse-job-1",
                        workspace_id="ws-sse-a",
                        job_type="render_card_png",
                        status="queued",
                        created_at=now,
                        updated_at=now,
                    )
                )
                session.commit()

            app = api_mod.create_app(
                engine=pooled_engine,
                data_dir=self.base / "sse-data",
                media_store=self.media_store,
                auth_adapter=_StaticWorkspaceAuthAdapter("ws-sse-a"),
                start_embedded_worker=False,
                sse_poll_interval=0.05,
            )

            # Bind an ephemeral localhost socket and run real uvicorn so httpx streams live chunks
            # rather than buffering the entire ASGI response body in-memory.
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("127.0.0.1", 0))
            sock.listen(16)
            port = sock.getsockname()[1]

            config = uvicorn.Config(
                app,
                host="127.0.0.1",
                port=port,
                log_level="error",
                access_log=False,
            )
            server = uvicorn.Server(config)
            server_task = asyncio.create_task(server.serve(sockets=[sock]))
            try:
                for _ in range(100):
                    if server.started:
                        break
                    await asyncio.sleep(0.02)
                self.assertTrue(server.started, "Uvicorn test server failed to start.")

                async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=5.0) as client:
                    # Unknown job ID -> 404
                    r_unknown = await client.get("/api/jobs/no-such-job/events")
                    self.assertEqual(r_unknown.status_code, 404)

                    # Cross-workspace job ID -> 404
                    r_cross = await client.get(
                        "/api/jobs/sse-job-1/events",
                        headers={"X-Test-Workspace": "ws-sse-b"},
                    )
                    self.assertEqual(r_cross.status_code, 404)

                    # Stream live transitions while verifying 0 connections held during sleep
                    events: list[dict[str, Any]] = []
                    concurrent_ok: list[int] = []
                    idle_checked_out_samples: list[int] = []

                    async def _consume_sse() -> None:
                        async with client.stream("GET", "/api/jobs/sse-job-1/events") as resp:
                            self.assertEqual(resp.status_code, 200)
                            self.assertIn("text/event-stream", resp.headers["content-type"])
                            self.assertEqual(resp.headers.get("cache-control"), "no-cache")
                            self.assertEqual(resp.headers.get("x-accel-buffering"), "no")
                            async for line in resp.aiter_lines():
                                if line.startswith("data: "):
                                    events.append(json.loads(line[len("data: ") :]))

                    stream_task = asyncio.create_task(_consume_sse())

                    # Wait for first event ("queued")
                    for _ in range(100):
                        if len(events) >= 1:
                            break
                        await asyncio.sleep(0.01)
                    self.assertEqual(len(events), 1)
                    self.assertEqual(events[0]["status"], "queued")

                    # Between poll ticks: pool connection must be released (0 checked out) AND
                    # a concurrent request using the 1-connection pool must succeed without blocking!
                    await asyncio.sleep(0.01)
                    with session_lock:
                        idle_checked_out_samples.append(checked_out)
                    r_concurrent = await client.get("/api/people")
                    concurrent_ok.append(r_concurrent.status_code)

                    # Transition job to running, then terminal failed with a secret in error
                    def _update_status(new_status: str, err: str = "") -> None:
                        with open_workspace_session(pooled_engine, "ws-sse-a") as s:
                            row = s.scalars(
                                select(BackgroundJob).where(BackgroundJob.id == "sse-job-1")
                            ).first()
                            assert row is not None
                            row.status = new_status
                            row.error = err
                            row.updated_at = utc_now()
                            if new_status == "failed":
                                row.finished_at = utc_now()
                            s.commit()

                    await asyncio.to_thread(_update_status, "running", "")
                    await asyncio.sleep(0.1)
                    await asyncio.to_thread(
                        _update_status,
                        "failed",
                        "Failed with Authorization: Bearer super-secret-sse-token-999",
                    )

                    await asyncio.wait_for(stream_task, timeout=3.0)

                    self.assertEqual(concurrent_ok, [200])
                    self.assertEqual(idle_checked_out_samples, [0])
                    statuses = [e["status"] for e in events]
                    self.assertEqual(statuses[0], "queued")
                    self.assertEqual(statuses[-1], "failed")
                    self.assertTrue(events[-1]["terminal"])
                    self.assertNotIn("super-secret-sse-token-999", events[-1]["error"])
                    self.assertIn("[REDACTED]", events[-1]["error"])
            finally:
                server.should_exit = True
                await asyncio.wait_for(server_task, timeout=5.0)
                sock.close()
        finally:
            pooled_engine.dispose()

    async def test_static_dist_mount_does_not_shadow_api_404(self) -> None:
        dist_dir = self.base / "dist"
        (dist_dir / "assets").mkdir(parents=True)
        (dist_dir / "index.html").write_text("<html><body>Perennote Studio</body></html>", encoding="utf-8")
        (dist_dir / "assets" / "app.js").write_text("console.log('ok');", encoding="utf-8")

        app = api_mod.create_app(
            engine=self.engine,
            data_dir=self.base / "static-data",
            media_store=self.media_store,
            auth_adapter=_StaticWorkspaceAuthAdapter(self.ws_a),
            start_embedded_worker=False,
            static_dist_dir=dist_dir,
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 12345)),
            base_url="http://localhost",
        ) as client:
            root = await client.get("/")
            self.assertEqual(root.status_code, 200)
            self.assertIn("Perennote Studio", root.text)

            asset = await client.get("/assets/app.js")
            self.assertEqual(asset.status_code, 200)
            self.assertIn("console.log", asset.text)

            spa = await client.get("/contacts/42")
            self.assertEqual(spa.status_code, 200)
            self.assertIn("Perennote Studio", spa.text)

            api_404 = await client.get("/api/nonexistent-endpoint")
            self.assertEqual(api_404.status_code, 404)
            self.assertEqual(api_404.json()["detail"], "Not Found")

            # Non-GET requests to unknown /api/* endpoints must also return 404 (not 405 from static catch-all)
            for method in ("POST", "PUT", "PATCH", "DELETE"):
                resp = await client.request(method, "/api/nonexistent-endpoint", headers=CSRF_HEADERS)
                self.assertEqual(resp.status_code, 404, f"Expected 404 for {method} /api/nonexistent-endpoint")

            # Existing /api/* endpoints still return 405 for unsupported HTTP methods
            health_post = await client.post("/api/health", headers=CSRF_HEADERS)
            self.assertEqual(health_post.status_code, 405)


class TestApacheProxyPassDeployment(unittest.TestCase):
    def test_bash_syntax_and_synthetic_vhost_upgrade_and_idempotency(self) -> None:
        script_path = REPO_ROOT / "deploy" / "setup_apache_perennote.sh"
        syntax = subprocess.run(
            ["bash", "-n", str(script_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(syntax.returncode, 0, syntax.stderr)

        legacy_vhost = """<VirtualHost *:443>
    ServerName example.org

    # --- Perennote web app (mod_wsgi) ---
    RedirectMatch 301 ^/internal/perennote$ /internal/perennote/
    WSGIDaemonProcess perennote user=alice group=alice processes=1 threads=4 python-path=/srv/perennote
    WSGIScriptAlias /internal/perennote /srv/perennote/wsgi.py process-group=perennote application-group=%{GLOBAL}
    <Directory /srv/perennote>
        <Files wsgi.py>
            Require all granted
        </Files>
    </Directory>
    <Location /internal/perennote/>
        SetEnv PERENNOTE_DATA_DIR /srv/perennote-data
        <LimitExcept GET POST DELETE>
            Require all denied
        </LimitExcept>
        Header always set X-Content-Type-Options "nosniff"
        Header always set Referrer-Policy "no-referrer"
        LimitRequestBody 2097152
    </Location>

    # --- OpenID Connect / Google OAuth 2.0 Gatekeeper ---
    <Location /internal/perennote/>
        AuthType openid-connect
        Require valid-user
    </Location>
</VirtualHost>
"""
        with tempfile.TemporaryDirectory() as td:
            vhost_file = Path(td) / "example.conf"
            vhost_file.write_text(legacy_vhost, encoding="utf-8")

            res1 = subprocess.run(
                [
                    "bash",
                    str(script_path),
                    "--vhost",
                    str(vhost_file),
                    "--socket",
                    "/run/perennote/perennote.sock",
                    "--mount",
                    "/internal/perennote",
                    "--render-only",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res1.returncode, 0, res1.stderr)
            rendered = res1.stdout

            # Legacy mod_wsgi directives removed completely
            self.assertNotIn("mod_wsgi", rendered)
            self.assertNotIn("WSGIDaemonProcess", rendered)
            self.assertNotIn("WSGIScriptAlias", rendered)
            self.assertNotIn("LimitRequestBody 2097152", rendered)

            # ProxyPass with Unix socket and flushpackets=on
            self.assertIn(
                "ProxyPass /internal/perennote/ unix:/run/perennote/perennote.sock|http://localhost/ flushpackets=on",
                rendered,
            )

            # RequestHeader unset X-Forwarded-User precedes conditional set gated on non-empty REMOTE_USER
            unset_idx = rendered.find("RequestHeader unset X-Forwarded-User")
            set_idx = rendered.find('RequestHeader set X-Forwarded-User "%{PERENNOTE_AUTH_USER}e" env=PERENNOTE_AUTH_USER')
            self.assertGreater(unset_idx, -1)
            self.assertGreater(set_idx, unset_idx)
            self.assertIn("RewriteCond %{LA-U:REMOTE_USER} .+", rendered)

            # LimitRequestBody >= 20971520 (20 MB)
            m_body = re.search(r"LimitRequestBody\s+(\d+)", rendered)
            self.assertIsNotNone(m_body)
            assert m_body is not None
            self.assertGreaterEqual(int(m_body.group(1)), 20971520)

            # PUT and PATCH allowed in LimitExcept
            m_limit = re.search(r"<LimitExcept\s+([^>]+)>", rendered)
            self.assertIsNotNone(m_limit)
            assert m_limit is not None
            allowed_methods = set(m_limit.group(1).split())
            self.assertTrue({"GET", "POST", "PUT", "PATCH", "DELETE"}.issubset(allowed_methods))

            # OIDC gatekeeper block preserved intact
            self.assertIn("AuthType openid-connect", rendered)

            # Idempotent re-render on already upgraded vhost
            vhost_file.write_text(rendered, encoding="utf-8")
            res2 = subprocess.run(
                [
                    "bash",
                    str(script_path),
                    "--vhost",
                    str(vhost_file),
                    "--socket",
                    "/run/perennote/perennote.sock",
                    "--mount",
                    "/internal/perennote",
                    "--render-only",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res2.returncode, 0, res2.stderr)
            self.assertEqual(res2.stdout, rendered)
            self.assertEqual(res2.stdout.count("# --- Perennote web app (ProxyPass) ---"), 1)

            # Loopback mode with shared secret
            res_loop = subprocess.run(
                [
                    "bash",
                    str(script_path),
                    "--vhost",
                    str(vhost_file),
                    "--loopback",
                    "http://127.0.0.1:8855",
                    "--proxy-secret",
                    "test-shared-secret",
                    "--mount",
                    "/internal/perennote",
                    "--render-only",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_loop.returncode, 0, res_loop.stderr)
            self.assertIn("ProxyPass /internal/perennote/ http://127.0.0.1:8855/ flushpackets=on", res_loop.stdout)
            self.assertIn('RequestHeader set X-Perennote-Proxy-Secret "test-shared-secret"', res_loop.stdout)

    def test_systemd_web_service_unit_configuration(self) -> None:
        unit_path = REPO_ROOT / "deploy" / "perennote-web.service"
        self.assertTrue(unit_path.is_file())
        parser = configparser.ConfigParser(strict=False, interpolation=None)
        parser.read(unit_path, encoding="utf-8")
        self.assertIn("Service", parser)
        exec_start = parser["Service"]["ExecStart"]
        self.assertIn("uvicorn", exec_start)
        self.assertIn("--workers 1", exec_start)
        self.assertIn("--uds", exec_start)
        rt_mode = parser["Service"]["RuntimeDirectoryMode"].strip()
        self.assertEqual(int(rt_mode, 8) & 0o007, 0)
        # Collect all Environment= assignments from the unit's [Service] section
        env_pairs: dict[str, str] = {}
        in_service = False
        for raw_line in unit_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if line.startswith("[") and line.endswith("]"):
                in_service = line == "[Service]"
            elif in_service and line.startswith("Environment="):
                kv = line.split("=", 1)[1].strip()
                if "=" in kv:
                    k, v = kv.split("=", 1)
                    env_pairs[k.strip()] = v.strip()
        self.assertEqual(env_pairs.get("PERENNOTE_MODE"), "solo")
        self.assertTrue(env_pairs.get("PERENNOTE_UDS_PATH"))


if __name__ == "__main__":
    unittest.main()
