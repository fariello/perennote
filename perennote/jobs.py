"""Shared database-backed async job runner, single-loop lock, and error redaction.

Runs over ``background_jobs``, ``generation_jobs``, and ``scheduled_jobs`` with
an extensible handler registry and a dialect-abstracted claiming seam
(``SQLiteJobClaimer`` using ``BEGIN IMMEDIATE`` here; PostgreSQL
``FOR UPDATE SKIP LOCKED`` plugs in cleanly for hosted mode).

Uses ``open_system_session`` strictly for job claiming and startup discovery,
and executes every claimed job inside a ``WorkspaceScopedSession`` bound to
that job's ``workspace_id``. Blocking SMTP work runs via ``asyncio.to_thread``
so the FastAPI event loop stays responsive.
"""

from __future__ import annotations

import asyncio
import fcntl
import inspect
import json
import os
import re
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email import policy
from email.parser import BytesParser
from email.utils import formatdate
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, select, update

from . import crypto as crypto_mod
from .db_session import (
    SystemSession,
    WorkspaceScopedSession,
    open_system_session,
    open_workspace_session,
)
from .mail_transport import (
    STALE_REVIEW_GUIDANCE,
    STALE_SENDING_TIMEOUT,
    MailTransportAdapter,
    redact_smtp_secrets,
)
from .media_store import MediaStoreAdapter
from .models import (
    BackgroundJob,
    CampaignItem,
    CardDraft,
    GenerationJob,
    Household,
    Interaction,
    InteractionParticipant,
    LLMBackend,
    MediaAsset,
    Person,
    ScheduledJob,
    SentMessage,
    Signer,
    SignerGroup,
    SignerGroupMember,
    SocialPost,
    Workspace,
    WorkspaceCredential,
    utc_now,
)

LLM_API_KEY_CREDENTIAL_PURPOSE = "llm_api_key"
CARD_PNG_RENDER_JOB_TYPE = "card_png_render"
LINKEDIN_PUBLISH_JOB_TYPE = "linkedin_publish"

MAX_ERROR_LENGTH = 2000

_REDACTION_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # Authorization headers (Bearer / Basic / Token)
    (
        re.compile(
            r"(?i)\b(authorization\s*[:=]\s*(?:bearer|basic|token)\s+)[^\s,;\"']+"
        ),
        r"\1[REDACTED]",
    ),
    (
        re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/=-]{8,}"),
        r"\1[REDACTED]",
    ),
    (
        re.compile(r"(?i)\b(basic\s+)[A-Za-z0-9+/=]{8,}"),
        r"\1[REDACTED]",
    ),
    # Embedded credentials in URLs: scheme://user:pass@host
    (
        re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^/\s:@]+):([^/\s@]+)@"),
        r"\1[REDACTED]:[REDACTED]@",
    ),
    # Header or JSON or query key/value secrets
    (
        re.compile(
            r"(?i)(['\"]?(?:x-api-key|api[_-]?key|password|passwd|secret|client[_-]?secret|"
            r"access[_-]?token|refresh[_-]?token|auth[_-]?token|id[_-]?token|token|"
            r"x-perennote-proxy-secret)['\"]?\s*[:=]\s*['\"]?)([^'\"\s,;\}]+)"
        ),
        r"\1[REDACTED]",
    ),
    # Common provider secret prefixes
    (
        re.compile(r"\b(?:sk-ant-[A-Za-z0-9_-]{8,}|sk-[A-Za-z0-9_-]{12,}|ghp_[A-Za-z0-9]{12,}|gho_[A-Za-z0-9]{12,}|glpat-[A-Za-z0-9_-]{12,}|AIza[0-9A-Za-z_-]{20,}|xox[baprs]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16})\b"),
        "[REDACTED]",
    ),
)

BackgroundJobHandler = Callable[
    [WorkspaceScopedSession, BackgroundJob],
    Awaitable[dict[str, Any]] | dict[str, Any],
]
GenerationJobHandler = Callable[
    [WorkspaceScopedSession, GenerationJob],
    Awaitable[list[dict[str, Any]]] | list[dict[str, Any]],
]
GenerationRateCapHook = Callable[
    [WorkspaceScopedSession, str, str | None, Mapping[str, Any]],
    None,
]


class SingleLoopLockError(RuntimeError):
    """Raised when a second embedded solo job runner attempts to acquire the active worker lock."""


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def redact_job_error(
    text: str,
    *,
    extra_secrets: Sequence[str] = (),
    max_length: int = MAX_ERROR_LENGTH,
) -> str:
    """Redact credentials, authorization headers, API keys, and tokens from persisted job errors."""
    if not text:
        return ""
    cleaned = redact_smtp_secrets(str(text), extra_secrets=extra_secrets)
    for pattern, replacement in _REDACTION_PATTERNS:
        cleaned = pattern.sub(replacement, cleaned)
    cleaned = cleaned.strip()
    if len(cleaned) > max_length:
        cleaned = cleaned[: max_length - 3] + "..."
    return cleaned


def validate_solo_worker_count(env: Mapping[str, str] | None = None) -> None:
    """Refuse multi-worker uvicorn configuration (``WEB_CONCURRENCY`` / ``UVICORN_WORKERS`` > 1) in solo mode."""
    environ = os.environ if env is None else env
    mode = (environ.get("PERENNOTE_MODE") or "").strip().lower()
    if mode != "solo":
        return
    for var_name in ("WEB_CONCURRENCY", "UVICORN_WORKERS"):
        raw = (environ.get(var_name) or "").strip()
        if not raw:
            continue
        try:
            count = int(raw)
        except ValueError as exc:
            raise SingleLoopLockError(f"Invalid {var_name}={raw!r} in solo mode.") from exc
        if count > 1:
            raise SingleLoopLockError(
                f"Solo mode requires a single worker process ({var_name}={count} refused; use --workers 1)."
            )


class SingleLoopLock:
    """Non-blocking exclusive ``fcntl.flock`` lock enforcing one active solo worker loop per data dir."""

    def __init__(self, lock_path: Path | str) -> None:
        self.lock_path = Path(lock_path).expanduser().resolve()
        self._fd: int | None = None

    @property
    def acquired(self) -> bool:
        return self._fd is not None

    def acquire(self) -> None:
        if self._fd is not None:
            return
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_CREAT | os.O_RDWR
        if hasattr(os, "O_CLOEXEC"):
            flags |= os.O_CLOEXEC
        fd = os.open(str(self.lock_path), flags, 0o600)
        try:
            if os.name == "posix":
                os.fchmod(fd, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.ftruncate(fd, 0)
            os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        except BlockingIOError as exc:
            os.close(fd)
            raise SingleLoopLockError(
                f"Another Perennote embedded job runner already holds lock {self.lock_path}."
            ) from exc
        except Exception:
            os.close(fd)
            raise
        self._fd = fd

    def release(self) -> None:
        if self._fd is None:
            return
        fd = self._fd
        self._fd = None
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            try:
                os.close(fd)
            except OSError:
                pass


@dataclass(frozen=True)
class ClaimedJob:
    """Metadata identifying a single job row atomically claimed for execution."""

    table: str
    job_id: str
    workspace_id: str
    job_type: str
    timeout_seconds: int


class JobClaimer(ABC):
    """Dialect-abstracted job claiming contract (SQLite ``BEGIN IMMEDIATE`` vs. PG ``SKIP LOCKED``)."""

    @abstractmethod
    def claim_next_scheduled_job(self, session: SystemSession, *, now: datetime) -> ClaimedJob | None:
        """Atomically claim the next due ``scheduled_jobs`` row into ``sending``."""

    @abstractmethod
    def claim_next_generation_job(self, session: SystemSession, *, now: datetime) -> ClaimedJob | None:
        """Atomically claim the next queued ``generation_jobs`` row into ``running``."""

    @abstractmethod
    def claim_next_background_job(self, session: SystemSession, *, now: datetime) -> ClaimedJob | None:
        """Atomically claim the next queued ``background_jobs`` row into ``running``."""

    def claim_next_job(self, session: SystemSession, *, now: datetime) -> ClaimedJob | None:
        """Claim the next runnable job across scheduled, generation, and background queues."""
        for fn in (
            self.claim_next_scheduled_job,
            self.claim_next_generation_job,
            self.claim_next_background_job,
        ):
            claimed = fn(session, now=now)
            if claimed is not None:
                return claimed
        return None


class SQLiteJobClaimer(JobClaimer):
    """SQLite job claimer acquiring a write lock via ``BEGIN IMMEDIATE`` before claiming."""

    def _begin_immediate(self, session: SystemSession) -> None:
        conn = session.connection()
        if conn.dialect.name != "sqlite":
            return
        dbapi_conn = conn.connection.dbapi_connection
        if dbapi_conn is not None and not getattr(dbapi_conn, "in_transaction", False):
            conn.exec_driver_sql("BEGIN IMMEDIATE")

    def claim_next_scheduled_job(self, session: SystemSession, *, now: datetime) -> ClaimedJob | None:
        ref_now = _as_utc(now)
        self._begin_immediate(session)
        row = session.scalars(
            select(ScheduledJob)
            .where(
                ScheduledJob.status == "scheduled",
                ScheduledJob.send_at <= ref_now,
            )
            .order_by(ScheduledJob.send_at.asc(), ScheduledJob.id.asc())
            .limit(1)
        ).first()
        if row is None:
            session.rollback()
            return None
        res = session.execute(
            update(ScheduledJob)
            .where(
                ScheduledJob.id == row.id,
                ScheduledJob.workspace_id == row.workspace_id,
                ScheduledJob.status == "scheduled",
            )
            .values(
                status="sending",
                sending_started_at=ref_now,
                updated_at=ref_now,
            )
        )
        if res.rowcount != 1:
            session.rollback()
            return None
        claimed = ClaimedJob(
            table=ScheduledJob.__tablename__,
            job_id=row.id,
            workspace_id=row.workspace_id,
            job_type="scheduled_email",
            timeout_seconds=60,
        )
        session.commit()
        return claimed

    def claim_next_generation_job(self, session: SystemSession, *, now: datetime) -> ClaimedJob | None:
        ref_now = _as_utc(now)
        self._begin_immediate(session)
        row = session.scalars(
            select(GenerationJob)
            .where(GenerationJob.status == "queued")
            .order_by(GenerationJob.created_at.asc(), GenerationJob.id.asc())
            .limit(1)
        ).first()
        if row is None:
            session.rollback()
            return None
        res = session.execute(
            update(GenerationJob)
            .where(
                GenerationJob.id == row.id,
                GenerationJob.workspace_id == row.workspace_id,
                GenerationJob.status == "queued",
            )
            .values(
                status="running",
                started_at=ref_now,
                updated_at=ref_now,
            )
        )
        if res.rowcount != 1:
            session.rollback()
            return None
        claimed = ClaimedJob(
            table=GenerationJob.__tablename__,
            job_id=row.id,
            workspace_id=row.workspace_id,
            job_type="generation",
            timeout_seconds=max(1, int(row.timeout_seconds or 60)),
        )
        session.commit()
        return claimed

    def claim_next_background_job(self, session: SystemSession, *, now: datetime) -> ClaimedJob | None:
        ref_now = _as_utc(now)
        self._begin_immediate(session)
        row = session.scalars(
            select(BackgroundJob)
            .where(BackgroundJob.status == "queued")
            .order_by(BackgroundJob.created_at.asc(), BackgroundJob.id.asc())
            .limit(1)
        ).first()
        if row is None:
            session.rollback()
            return None
        res = session.execute(
            update(BackgroundJob)
            .where(
                BackgroundJob.id == row.id,
                BackgroundJob.workspace_id == row.workspace_id,
                BackgroundJob.status == "queued",
            )
            .values(
                status="running",
                started_at=ref_now,
                updated_at=ref_now,
            )
        )
        if res.rowcount != 1:
            session.rollback()
            return None
        claimed = ClaimedJob(
            table=BackgroundJob.__tablename__,
            job_id=row.id,
            workspace_id=row.workspace_id,
            job_type=row.job_type,
            timeout_seconds=max(1, int(row.timeout_seconds or 60)),
        )
        session.commit()
        return claimed


class PostgresJobClaimer(JobClaimer):
    """PostgreSQL job claimer using ``FOR UPDATE SKIP LOCKED`` inside a single lock transaction.

    Transitions the claimed row into ``sending`` or ``running`` before committing so
    multiple concurrent ``perennote-worker`` processes never double-claim or double-send.
    """

    def claim_next_scheduled_job(self, session: SystemSession, *, now: datetime) -> ClaimedJob | None:
        ref_now = _as_utc(now)
        row = session.scalars(
            select(ScheduledJob)
            .where(
                ScheduledJob.status == "scheduled",
                ScheduledJob.send_at <= ref_now,
            )
            .order_by(ScheduledJob.send_at.asc(), ScheduledJob.id.asc())
            .with_for_update(skip_locked=True)
            .limit(1)
        ).first()
        if row is None:
            session.rollback()
            return None
        row.status = "sending"
        row.sending_started_at = ref_now
        row.updated_at = ref_now
        claimed = ClaimedJob(
            table=ScheduledJob.__tablename__,
            job_id=row.id,
            workspace_id=row.workspace_id,
            job_type="scheduled_email",
            timeout_seconds=60,
        )
        session.commit()
        return claimed

    def claim_next_generation_job(self, session: SystemSession, *, now: datetime) -> ClaimedJob | None:
        ref_now = _as_utc(now)
        row = session.scalars(
            select(GenerationJob)
            .where(GenerationJob.status == "queued")
            .order_by(GenerationJob.created_at.asc(), GenerationJob.id.asc())
            .with_for_update(skip_locked=True)
            .limit(1)
        ).first()
        if row is None:
            session.rollback()
            return None
        row.status = "running"
        row.started_at = ref_now
        row.updated_at = ref_now
        claimed = ClaimedJob(
            table=GenerationJob.__tablename__,
            job_id=row.id,
            workspace_id=row.workspace_id,
            job_type="generation",
            timeout_seconds=max(1, int(row.timeout_seconds or 60)),
        )
        session.commit()
        return claimed

    def claim_next_background_job(self, session: SystemSession, *, now: datetime) -> ClaimedJob | None:
        ref_now = _as_utc(now)
        row = session.scalars(
            select(BackgroundJob)
            .where(BackgroundJob.status == "queued")
            .order_by(BackgroundJob.created_at.asc(), BackgroundJob.id.asc())
            .with_for_update(skip_locked=True)
            .limit(1)
        ).first()
        if row is None:
            session.rollback()
            return None
        row.status = "running"
        row.started_at = ref_now
        row.updated_at = ref_now
        claimed = ClaimedJob(
            table=BackgroundJob.__tablename__,
            job_id=row.id,
            workspace_id=row.workspace_id,
            job_type=row.job_type,
            timeout_seconds=max(1, int(row.timeout_seconds or 60)),
        )
        session.commit()
        return claimed


_DIALECT_CLAIMERS: dict[str, Callable[[], JobClaimer]] = {
    "sqlite": SQLiteJobClaimer,
    "postgresql": PostgresJobClaimer,
}


def register_dialect_claimer(dialect_name: str, factory: Callable[[], JobClaimer]) -> None:
    """Register a dialect-specific ``JobClaimer`` factory (e.g. PostgreSQL ``SKIP LOCKED``)."""
    _DIALECT_CLAIMERS[dialect_name.strip().lower()] = factory


def create_job_claimer(engine: Engine) -> JobClaimer:
    """Instantiate the registered ``JobClaimer`` for ``engine.dialect.name``."""
    dialect = engine.dialect.name.strip().lower()
    factory = _DIALECT_CLAIMERS.get(dialect)
    if factory is None:
        raise NotImplementedError(
            f"No JobClaimer registered for SQLAlchemy dialect {dialect!r}."
        )
    return factory()


class JobRegistry:
    """Extensible registry mapping background job types and generation jobs to handlers."""

    def __init__(self) -> None:
        self._background_handlers: dict[str, BackgroundJobHandler] = {}
        self._generation_handler: GenerationJobHandler | None = None

    def register_background(self, job_type: str, handler: BackgroundJobHandler) -> None:
        key = str(job_type or "").strip()
        if not key:
            raise ValueError("job_type must be a non-empty string.")
        self._background_handlers[key] = handler

    def get_background(self, job_type: str) -> BackgroundJobHandler | None:
        return self._background_handlers.get(job_type)

    def register_generation(self, handler: GenerationJobHandler) -> None:
        self._generation_handler = handler

    def get_generation(self) -> GenerationJobHandler | None:
        return self._generation_handler


def resolve_target_person_ids(
    session: WorkspaceScopedSession,
    *,
    person_id: str | None = None,
    household_id: str | None = None,
) -> list[str]:
    """Return all workspace person IDs targeted by a person or household reference."""
    if person_id:
        person = session.scalars(select(Person).where(Person.id == person_id)).first()
        return [person.id] if person is not None else []
    if household_id:
        members = list(
            session.scalars(
                select(Person)
                .where(Person.household_id == household_id)
                .order_by(Person.sort_order.asc(), Person.name.asc(), Person.id.asc())
            ).all()
        )
        return [m.id for m in members]
    return []


def record_sent_email_interaction(
    session: WorkspaceScopedSession,
    sent_msg: SentMessage,
    *,
    scheduled_job_id: str | None = None,
    summary: str = "",
) -> Interaction | None:
    """Record one ``Interaction`` linked via ``InteractionParticipant`` to every targeted person."""
    if sent_msg.is_test:
        return None
    participant_ids = resolve_target_person_ids(
        session,
        person_id=sent_msg.person_id,
        household_id=sent_msg.household_id,
    )
    if not participant_ids:
        return None

    occurred_at = _as_utc(sent_msg.sent_at or utc_now())
    interaction = Interaction(
        workspace_id=session.workspace_id,
        interaction_type="email",
        direction="outbound",
        subject=sent_msg.subject,
        summary=summary or f"Sent email to {sent_msg.to_addr}",
        occurred_at=occurred_at,
        sent_message_id=sent_msg.id,
        scheduled_job_id=scheduled_job_id or sent_msg.scheduled_job_id,
        created_at=occurred_at,
        updated_at=occurred_at,
    )
    session.add(interaction)
    session.flush()

    for pid in participant_ids:
        session.add(
            InteractionParticipant(
                workspace_id=session.workspace_id,
                interaction_id=interaction.id,
                person_id=pid,
                role="recipient",
                created_at=occurred_at,
            )
        )
        person = session.scalars(select(Person).where(Person.id == pid)).first()
        if person is not None and (
            person.last_contacted_at is None or occurred_at > _as_utc(person.last_contacted_at)
        ):
            person.last_contacted_at = occurred_at
            person.updated_at = utc_now()

    session.flush()
    return interaction


class AsyncJobRunner:
    """Single-loop embedded (or standalone) async job runner over the Perennote DB tables."""

    def __init__(
        self,
        *,
        engine: Engine,
        media_store: MediaStoreAdapter,
        mail_transport: MailTransportAdapter | None = None,
        registry: JobRegistry | None = None,
        claimer: JobClaimer | None = None,
        lock_path: Path | str | None = None,
        poll_interval_seconds: float = 0.25,
        default_timeout_seconds: int = 60,
        stale_sending_timeout: timedelta = STALE_SENDING_TIMEOUT,
        enforce_solo_single_worker: bool = True,
    ) -> None:
        self.engine = engine
        self.media_store = media_store
        self.mail_transport = mail_transport
        self.registry = registry or JobRegistry()
        self.claimer = claimer or create_job_claimer(engine)
        self.lock = SingleLoopLock(lock_path) if lock_path is not None else None
        self.poll_interval_seconds = max(0.02, float(poll_interval_seconds))
        self.default_timeout_seconds = max(1, int(default_timeout_seconds))
        self.stale_sending_timeout = stale_sending_timeout
        self.enforce_solo_single_worker = enforce_solo_single_worker

        self._task: asyncio.Task[None] | None = None
        self._stop_event: asyncio.Event | None = None
        self._running = False

    @property
    def is_running(self) -> bool:
        return self._running and self._task is not None and not self._task.done()

    async def start(self) -> None:
        if self.is_running:
            return
        if self.enforce_solo_single_worker:
            validate_solo_worker_count()
        if self.lock is not None:
            self.lock.acquire()
        try:
            await self.recover_stale_jobs()
            self._stop_event = asyncio.Event()
            self._running = True
            self._task = asyncio.create_task(self._run_loop(), name="perennote-async-job-runner")
        except Exception:
            self._running = False
            if self.lock is not None:
                self.lock.release()
            raise

    async def stop(self) -> None:
        self._running = False
        if self._stop_event is not None:
            self._stop_event.set()
        task = self._task
        self._task = None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        if self.lock is not None:
            self.lock.release()

    async def recover_stale_jobs(self, *, now: datetime | None = None) -> dict[str, int]:
        """Recover stale ``sending`` emails and stuck ``running`` async jobs on startup."""
        return await asyncio.to_thread(self._recover_stale_jobs_sync, now or utc_now())

    def _recover_stale_jobs_sync(self, ref_now: datetime) -> dict[str, int]:
        ref_utc = _as_utc(ref_now)
        counts = {
            "scheduled_stale_review_required": 0,
            "background_timed_out": 0,
            "generation_timed_out": 0,
        }
        with open_system_session(self.engine, reason="startup stale job discovery") as sys_session:
            sending_wids = sorted(
                set(
                    sys_session.scalars(
                        select(ScheduledJob.workspace_id).where(ScheduledJob.status == "sending")
                    ).all()
                )
            )
            running_bg_wids = sorted(
                set(
                    sys_session.scalars(
                        select(BackgroundJob.workspace_id).where(BackgroundJob.status == "running")
                    ).all()
                )
            )
            running_gen_wids = sorted(
                set(
                    sys_session.scalars(
                        select(GenerationJob.workspace_id).where(GenerationJob.status == "running")
                    ).all()
                )
            )

        if self.mail_transport is not None:
            for wid in sending_wids:
                with open_workspace_session(self.engine, wid) as ws_session:
                    recovered = self.mail_transport.recover_stale_sending_jobs(
                        ws_session,
                        now=ref_utc,
                        commit=True,
                    )
                    counts["scheduled_stale_review_required"] += len(recovered)
        else:
            for wid in sending_wids:
                with open_workspace_session(self.engine, wid) as ws_session:
                    rows = list(
                        ws_session.scalars(
                            select(ScheduledJob).where(ScheduledJob.status == "sending")
                        ).all()
                    )
                    changed = False
                    for job in rows:
                        started = _as_utc(job.sending_started_at or job.send_at)
                        if ref_utc - started >= self.stale_sending_timeout:
                            job.status = "stale_review_required"
                            job.error = STALE_REVIEW_GUIDANCE
                            job.updated_at = ref_utc
                            counts["scheduled_stale_review_required"] += 1
                            changed = True
                    if changed:
                        ws_session.commit()

        for wid in running_bg_wids:
            with open_workspace_session(self.engine, wid) as ws_session:
                rows = list(
                    ws_session.scalars(
                        select(BackgroundJob).where(BackgroundJob.status == "running")
                    ).all()
                )
                changed = False
                for row in rows:
                    started = _as_utc(row.started_at or row.created_at)
                    limit = timedelta(seconds=max(1, int(row.timeout_seconds or self.default_timeout_seconds)))
                    if ref_utc - started >= limit:
                        row.status = "timed_out"
                        row.error = redact_job_error(
                            f"Background job timed out before worker restart (limit {int(limit.total_seconds())}s)."
                        )
                        row.finished_at = ref_utc
                        row.updated_at = ref_utc
                        counts["background_timed_out"] += 1
                        changed = True
                if changed:
                    ws_session.commit()

        for wid in running_gen_wids:
            with open_workspace_session(self.engine, wid) as ws_session:
                rows = list(
                    ws_session.scalars(
                        select(GenerationJob).where(GenerationJob.status == "running")
                    ).all()
                )
                changed = False
                for row in rows:
                    started = _as_utc(row.started_at or row.created_at)
                    limit = timedelta(seconds=max(1, int(row.timeout_seconds or self.default_timeout_seconds)))
                    if ref_utc - started >= limit:
                        row.status = "timed_out"
                        row.error = redact_job_error(
                            f"Generation job timed out before worker restart (limit {int(limit.total_seconds())}s)."
                        )
                        row.finished_at = ref_utc
                        row.updated_at = ref_utc
                        counts["generation_timed_out"] += 1
                        changed = True
                if changed:
                    ws_session.commit()

        return counts

    def _claim_next_sync(self, ref_now: datetime) -> ClaimedJob | None:
        with open_system_session(self.engine, reason="async job runner claim") as sys_session:
            return self.claimer.claim_next_job(sys_session, now=ref_now)

    async def run_once(self, *, now: datetime | None = None) -> ClaimedJob | None:
        """Claim and execute at most one runnable job; return the claimed job or ``None``."""
        ref_now = _as_utc(now or utc_now())
        claimed = await asyncio.to_thread(self._claim_next_sync, ref_now)
        if claimed is None:
            return None
        if claimed.table == ScheduledJob.__tablename__:
            await asyncio.to_thread(self._execute_scheduled_job_sync, claimed, ref_now)
        elif claimed.table == BackgroundJob.__tablename__:
            await self._execute_background_job(claimed)
        elif claimed.table == GenerationJob.__tablename__:
            await self._execute_generation_job(claimed)
        return claimed

    def _execute_scheduled_job_sync(self, claimed: ClaimedJob, ref_now: datetime) -> None:
        with open_workspace_session(self.engine, claimed.workspace_id) as session:
            job = session.scalars(
                select(ScheduledJob).where(ScheduledJob.id == claimed.job_id)
            ).first()
            if job is None:
                return
            if self.mail_transport is None:
                job.status = "failed"
                job.error = "No mail transport adapter configured."
                job.updated_at = utc_now()
                session.commit()
                return
            if not job.eml_blob_key:
                job.status = "failed"
                job.error = "Scheduled .eml blob key is missing."
                job.updated_at = utc_now()
                session.commit()
                return
            try:
                raw_eml = self.media_store.get_blob(session.workspace_id, job.eml_blob_key)
                parsed_msg = BytesParser(policy=policy.default).parsebytes(raw_eml)
                while "Date" in parsed_msg:
                    del parsed_msg["Date"]
                parsed_msg["Date"] = formatdate(timeval=ref_now.timestamp(), localtime=True)
                try:
                    stored_bcc = json.loads(job.bcc_json or "[]")
                    if not isinstance(stored_bcc, list):
                        stored_bcc = []
                except json.JSONDecodeError:
                    stored_bcc = []

                sent_msg = self.mail_transport.send_message(
                    session,
                    parsed_msg,
                    bcc_addrs=stored_bcc,
                    card_draft_id=job.card_draft_id,
                    scheduled_job_id=job.id,
                    person_id=job.person_id,
                    household_id=job.household_id,
                    slug=job.slug,
                    template=job.template,
                    is_test=bool(job.is_test),
                    now=ref_now,
                    commit=False,
                )
            except Exception as exc:
                fail_ts = utc_now()
                redacted = redact_job_error(str(exc))
                job.status = "failed"
                job.error = redacted
                job.updated_at = fail_ts
                session.add(
                    SentMessage(
                        workspace_id=session.workspace_id,
                        card_draft_id=job.card_draft_id,
                        scheduled_job_id=job.id,
                        person_id=job.person_id,
                        household_id=job.household_id,
                        slug=job.slug,
                        template=job.template,
                        from_email=job.from_email,
                        to_addr=job.to_addr,
                        bcc_json=job.bcc_json,
                        subject=job.subject,
                        is_test=bool(job.is_test),
                        status="error",
                        eml_blob_key="",
                        archive_warning="",
                        error=redacted,
                        sent_at=fail_ts,
                        created_at=fail_ts,
                        updated_at=fail_ts,
                    )
                )
                session.commit()
                return

            sent_ts = _as_utc(sent_msg.sent_at or utc_now())
            job.status = "sent"
            job.sent_at = sent_ts
            job.sent_eml_blob_key = sent_msg.eml_blob_key
            job.error = redact_job_error(sent_msg.archive_warning)
            job.updated_at = sent_ts

            if not job.is_test:
                record_sent_email_interaction(session, sent_msg, scheduled_job_id=job.id)
                if job.card_draft_id:
                    draft = session.scalars(
                        select(CardDraft).where(CardDraft.id == job.card_draft_id)
                    ).first()
                    if draft is not None and draft.campaign_item_id:
                        ci = session.scalars(
                            select(CampaignItem).where(CampaignItem.id == draft.campaign_item_id)
                        ).first()
                        if ci is not None:
                            ci.decision = "Sent"
                            ci.sent_on = sent_ts.date().isoformat()
            session.commit()

    async def _execute_background_job(self, claimed: ClaimedJob) -> None:
        handler = self.registry.get_background(claimed.job_type)
        if handler is None:
            await asyncio.to_thread(
                self._finalize_background_job_sync,
                claimed,
                "failed",
                None,
                f"No registered handler for background job_type {claimed.job_type!r}.",
            )
            return

        async def _invoke() -> dict[str, Any]:
            if inspect.iscoroutinefunction(handler):
                with open_workspace_session(self.engine, claimed.workspace_id) as session:
                    row = session.scalars(
                        select(BackgroundJob).where(BackgroundJob.id == claimed.job_id)
                    ).first()
                    if row is None:
                        return {}
                    result = await handler(session, row)
                    if session.new or session.dirty or session.deleted:
                        session.commit()
                    return dict(result or {})
            return await asyncio.to_thread(self._invoke_sync_background_handler, claimed, handler)

        try:
            result = await asyncio.wait_for(_invoke(), timeout=claimed.timeout_seconds)
        except TimeoutError:
            await asyncio.to_thread(
                self._finalize_background_job_sync,
                claimed,
                "timed_out",
                None,
                f"Background job timed out after {claimed.timeout_seconds}s.",
            )
            return
        except Exception as exc:
            await asyncio.to_thread(
                self._finalize_background_job_sync,
                claimed,
                "failed",
                None,
                redact_job_error(str(exc)),
            )
            return

        await asyncio.to_thread(
            self._finalize_background_job_sync,
            claimed,
            "succeeded",
            result,
            "",
        )

    def _invoke_sync_background_handler(
        self,
        claimed: ClaimedJob,
        handler: BackgroundJobHandler,
    ) -> dict[str, Any]:
        with open_workspace_session(self.engine, claimed.workspace_id) as session:
            row = session.scalars(
                select(BackgroundJob).where(BackgroundJob.id == claimed.job_id)
            ).first()
            if row is None:
                return {}
            out = handler(session, row)
            if inspect.isawaitable(out):
                raise TypeError("Synchronous background job handler unexpectedly returned an awaitable.")
            if session.new or session.dirty or session.deleted:
                session.commit()
            return dict(out or {})

    def _finalize_background_job_sync(
        self,
        claimed: ClaimedJob,
        status: str,
        result: dict[str, Any] | None,
        error: str,
    ) -> None:
        now = utc_now()
        with open_workspace_session(self.engine, claimed.workspace_id) as session:
            row = session.scalars(
                select(BackgroundJob).where(BackgroundJob.id == claimed.job_id)
            ).first()
            if row is None:
                return
            row.status = status
            if result is not None:
                row.result_json = json.dumps(result, ensure_ascii=False)
            row.error = redact_job_error(error)
            row.finished_at = now
            row.updated_at = now
            session.commit()

    async def _execute_generation_job(self, claimed: ClaimedJob) -> None:
        handler = self.registry.get_generation()
        if handler is None:
            await asyncio.to_thread(
                self._finalize_generation_job_sync,
                claimed,
                "failed",
                None,
                "No registered handler for LLM generation jobs.",
            )
            return

        async def _invoke() -> list[dict[str, Any]]:
            if inspect.iscoroutinefunction(handler):
                with open_workspace_session(self.engine, claimed.workspace_id) as session:
                    row = session.scalars(
                        select(GenerationJob).where(GenerationJob.id == claimed.job_id)
                    ).first()
                    if row is None:
                        return []
                    variants = await handler(session, row)
                    if session.new or session.dirty or session.deleted:
                        session.commit()
                    return list(variants or [])
            return await asyncio.to_thread(self._invoke_sync_generation_handler, claimed, handler)

        try:
            variants = await asyncio.wait_for(_invoke(), timeout=claimed.timeout_seconds)
        except TimeoutError:
            await asyncio.to_thread(
                self._finalize_generation_job_sync,
                claimed,
                "timed_out",
                None,
                f"Generation job timed out after {claimed.timeout_seconds}s.",
            )
            return
        except Exception as exc:
            await asyncio.to_thread(
                self._finalize_generation_job_sync,
                claimed,
                "failed",
                None,
                redact_job_error(str(exc)),
            )
            return

        await asyncio.to_thread(
            self._finalize_generation_job_sync,
            claimed,
            "succeeded",
            variants,
            "",
        )

    def _invoke_sync_generation_handler(
        self,
        claimed: ClaimedJob,
        handler: GenerationJobHandler,
    ) -> list[dict[str, Any]]:
        with open_workspace_session(self.engine, claimed.workspace_id) as session:
            row = session.scalars(
                select(GenerationJob).where(GenerationJob.id == claimed.job_id)
            ).first()
            if row is None:
                return []
            out = handler(session, row)
            if inspect.isawaitable(out):
                raise TypeError("Synchronous generation job handler unexpectedly returned an awaitable.")
            if session.new or session.dirty or session.deleted:
                session.commit()
            return list(out or [])

    def _finalize_generation_job_sync(
        self,
        claimed: ClaimedJob,
        status: str,
        variants: list[dict[str, Any]] | None,
        error: str,
    ) -> None:
        now = utc_now()
        with open_workspace_session(self.engine, claimed.workspace_id) as session:
            row = session.scalars(
                select(GenerationJob).where(GenerationJob.id == claimed.job_id)
            ).first()
            if row is None:
                return
            row.status = status
            if variants is not None:
                row.variants_json = json.dumps(variants, ensure_ascii=False)
            row.error = redact_job_error(error)
            row.finished_at = now
            row.updated_at = now
            session.commit()

    async def _run_loop(self) -> None:
        assert self._stop_event is not None
        try:
            while self._running and not self._stop_event.is_set():
                try:
                    claimed = await self.run_once()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    claimed = None
                if claimed is None:
                    try:
                        await asyncio.wait_for(
                            self._stop_event.wait(),
                            timeout=self.poll_interval_seconds,
                        )
                    except TimeoutError:
                        pass
        except asyncio.CancelledError:
            raise


def build_generation_job_handler(
    *,
    key_ring: crypto_mod.KeyRing | None = None,
    key_ring_loader: Callable[[], crypto_mod.KeyRing] | None = None,
    mode: str | None = None,
    resolver: Callable[..., list[Any]] | None = None,
    transport: Any | None = None,
    executable_overrides: Mapping[str, str] | None = None,
) -> GenerationJobHandler:
    """Create the default async ``generation_jobs`` handler registered in ``JobRegistry``.

    Runs strictly inside ``WorkspaceScopedSession``, resolves workspace writing-style
    and signer-group overrides, decrypts API keys via canonical AAD when needed,
    executes the configured LLM provider asynchronously, and redacts all secrets and
    prompt content from any raised errors. Never invokes mail or social delivery.
    """
    from .llm_providers import (
        GenerationPromptContext,
        LLMConfigError,
        LLMExecutionError,
        LLMProviderError,
        LLMTimeoutError,
        build_llm_provider,
        redact_llm_text,
    )

    def _resolve_key_ring() -> crypto_mod.KeyRing:
        if key_ring is not None:
            return key_ring
        if key_ring_loader is not None:
            return key_ring_loader()
        return crypto_mod.load_master_keyring()

    async def _handle_generation_job(
        session: WorkspaceScopedSession,
        job: GenerationJob,
    ) -> list[dict[str, Any]]:
        try:
            req_data = json.loads(job.request_json or "{}")
            if not isinstance(req_data, dict):
                req_data = {}
        except json.JSONDecodeError:
            req_data = {}

        backend_id = job.llm_backend_id or req_data.get("llm_backend_id")
        backend: LLMBackend | None = None
        if backend_id:
            backend = session.scalars(
                select(LLMBackend).where(LLMBackend.id == str(backend_id))
            ).first()
        if backend is None:
            raise LLMConfigError("Configured LLM backend was not found in this workspace.")
        if not backend.enabled:
            raise LLMConfigError("Selected LLM backend is disabled.")

        api_key = ""
        if backend.credential_id:
            cred = session.scalars(
                select(WorkspaceCredential).where(
                    WorkspaceCredential.id == backend.credential_id,
                    WorkspaceCredential.purpose == LLM_API_KEY_CREDENTIAL_PURPOSE,
                )
            ).first()
            if cred is None:
                raise LLMConfigError("Encrypted API key credential for this LLM backend is missing.")
            kr = _resolve_key_ring()
            decrypted = crypto_mod.decrypt_json(
                cred.ciphertext,
                workspace_id=session.workspace_id,
                credential_id=cred.id,
                purpose=cred.purpose,
                key_ring=kr,
                expected_key_version=cred.key_version,
            )
            api_key = str(decrypted.get("api_key") or "")

        ws = session.scalars(
            select(Workspace).where(Workspace.id == session.workspace_id)
        ).first()
        workspace_style_md = ws.writing_style_md if ws is not None else ""

        draft: CardDraft | None = None
        if job.card_draft_id:
            draft = session.scalars(
                select(CardDraft).where(CardDraft.id == job.card_draft_id)
            ).first()

        person_id = str(req_data.get("person_id") or (draft.person_id if draft else "") or "").strip() or None
        household_id = str(req_data.get("household_id") or (draft.household_id if draft else "") or "").strip() or None
        signer_group_id = str(
            req_data.get("signer_group_id") or (draft.signer_group_id if draft else "") or ""
        ).strip() or None

        recipient_name = ""
        recipient_salutation = ""
        derived_private_parts: list[str] = []
        derived_approved_parts: list[str] = []

        if person_id:
            person = session.scalars(select(Person).where(Person.id == person_id)).first()
            if person is not None:
                recipient_name = person.name
                recipient_salutation = person.salutation_name or person.name.split()[0]
                if person.private_notes.strip():
                    derived_private_parts.append(person.private_notes.strip())
                if person.history.strip():
                    derived_private_parts.append(person.history.strip())
        elif household_id:
            hh = session.scalars(select(Household).where(Household.id == household_id)).first()
            if hh is not None:
                recipient_name = hh.name
                recipient_salutation = hh.salutation_name or hh.name
                if hh.notes.strip():
                    derived_private_parts.append(hh.notes.strip())

        if draft is not None and draft.campaign_item_id:
            ci = session.scalars(
                select(CampaignItem).where(CampaignItem.id == draft.campaign_item_id)
            ).first()
            if ci is not None and ci.approved_detail.strip():
                derived_approved_parts.append(ci.approved_detail.strip())

        # Prior correspondence summaries for targeted recipient person(s)
        target_person_ids = resolve_target_person_ids(
            session,
            person_id=person_id,
            household_id=household_id,
        )
        prior_summaries: list[str] = []
        if target_person_ids:
            recent_interactions = list(
                session.scalars(
                    select(Interaction)
                    .join(
                        InteractionParticipant,
                        InteractionParticipant.interaction_id == Interaction.id,
                    )
                    .where(InteractionParticipant.person_id.in_(target_person_ids))
                    .order_by(Interaction.occurred_at.desc(), Interaction.id.desc())
                    .limit(5)
                ).all()
            )
            seen_int_ids: set[str] = set()
            for item in recent_interactions:
                if item.id in seen_int_ids:
                    continue
                seen_int_ids.add(item.id)
                date_label = item.occurred_at.date().isoformat() if item.occurred_at else ""
                parts = [p for p in (date_label, item.interaction_type, item.subject, item.summary) if p]
                if parts:
                    prior_summaries.append(" | ".join(parts)[:300])

        # Signer group voice & style override
        signer_group: SignerGroup | None = None
        if signer_group_id:
            signer_group = session.scalars(
                select(SignerGroup).where(SignerGroup.id == signer_group_id)
            ).first()
        if signer_group is None:
            signer_group = session.scalars(
                select(SignerGroup)
                .where(SignerGroup.is_default.is_(True))
                .order_by(SignerGroup.created_at.asc())
                .limit(1)
            ).first()

        signer_group_name = ""
        signer_names: list[str] = []
        non_signing_names: list[str] = []
        closing_default = "Warmly,"
        style_notes_md = ""
        if signer_group is not None:
            signer_group_name = signer_group.name
            closing_default = signer_group.closing_default or "Warmly,"
            style_notes_md = signer_group.style_notes_md or ""
            try:
                raw_ns = json.loads(signer_group.non_signing_names_json or "[]")
                if isinstance(raw_ns, list):
                    non_signing_names = [str(n).strip() for n in raw_ns if str(n).strip()]
            except json.JSONDecodeError:
                non_signing_names = []
            member_rows = session.execute(
                select(SignerGroupMember, Signer)
                .join(Signer, Signer.id == SignerGroupMember.signer_id)
                .where(SignerGroupMember.signer_group_id == signer_group.id)
                .order_by(SignerGroupMember.position.asc(), SignerGroupMember.id.asc())
            ).all()
            for _m, signer in member_rows:
                name_val = (signer.signature_name or signer.display_name or "").strip()
                if name_val:
                    signer_names.append(name_val)

        req_approved = str(req_data.get("approved_context") or "").strip()
        if req_approved:
            approved_context = req_approved
        else:
            approved_context = "\n".join(derived_approved_parts)

        req_private = str(req_data.get("private_context") or "").strip()
        if req_private:
            private_context = req_private
        else:
            private_context = "\n".join(derived_private_parts)

        include_writing_style = bool(req_data.get("include_writing_style", True))
        user_guidance = str(req_data.get("user_guidance") or "").strip()
        occasion_type = str(
            req_data.get("occasion_type") or (draft.occasion_type if draft else "") or "personal"
        ).strip()
        timeout_seconds = max(1.0, float(job.timeout_seconds or 60))

        backend_driver = backend.driver_type
        backend_model = backend.model
        backend_base_url = backend.base_url

        # Release any read transaction snapshot before awaiting external CLI/HTTP work.
        session.rollback()

        prompt_ctx = GenerationPromptContext(
            recipient_name=recipient_name or str(req_data.get("recipient_name") or "Recipient"),
            recipient_salutation=recipient_salutation or str(req_data.get("recipient_salutation") or ""),
            occasion_type=occasion_type,
            approved_context=approved_context,
            private_context=private_context,
            prior_correspondence=tuple(prior_summaries),
            signer_group_name=signer_group_name,
            signer_names=tuple(signer_names),
            non_signing_names=tuple(non_signing_names),
            closing_default=closing_default,
            include_writing_style=include_writing_style,
            writing_style_md=workspace_style_md,
            style_notes_md=style_notes_md,
            user_guidance=user_guidance,
        )
        secrets_to_scrub = (api_key,) if api_key else ()
        prompt_snippets = prompt_ctx.prompt_redaction_snippets()

        try:
            provider = build_llm_provider(
                driver_type=backend_driver,
                model=backend_model,
                base_url=backend_base_url,
                api_key=api_key,
                mode=mode,
                resolver=resolver,
                transport=transport,
                executable_overrides=executable_overrides,
            )
            return await provider.generate_variants(
                prompt_ctx,
                timeout_seconds=timeout_seconds,
            )
        except LLMTimeoutError as exc:
            raise LLMTimeoutError(
                redact_llm_text(
                    str(exc),
                    secrets=secrets_to_scrub,
                    prompt_snippets=prompt_snippets,
                )
            ) from exc
        except LLMProviderError as exc:
            raise LLMExecutionError(
                redact_llm_text(
                    str(exc),
                    secrets=secrets_to_scrub,
                    prompt_snippets=prompt_snippets,
                )
            ) from exc
        except Exception as exc:
            raise LLMExecutionError(
                redact_llm_text(
                    f"Generation failed: {exc}",
                    secrets=secrets_to_scrub,
                    prompt_snippets=prompt_snippets,
                )
            ) from exc

    return _handle_generation_job


def register_generation_job_handler(
    registry: JobRegistry,
    *,
    key_ring: crypto_mod.KeyRing | None = None,
    key_ring_loader: Callable[[], crypto_mod.KeyRing] | None = None,
    mode: str | None = None,
    resolver: Callable[..., list[Any]] | None = None,
    transport: Any | None = None,
    executable_overrides: Mapping[str, str] | None = None,
) -> None:
    """Register the default async ``generation_jobs`` handler on ``registry``."""
    registry.register_generation(
        build_generation_job_handler(
            key_ring=key_ring,
            key_ring_loader=key_ring_loader,
            mode=mode,
            resolver=resolver,
            transport=transport,
            executable_overrides=executable_overrides,
        )
    )


def build_card_png_render_handler(
    *,
    media_store: MediaStoreAdapter,
    paths: Any,
    renderer: Any | None = None,
) -> BackgroundJobHandler:
    """Create the async ``card_png_render`` handler for ``background_jobs``."""
    from .png_renderer import DEFAULT_PNG_SIZE, IsolatedPngRenderer, PngRenderError

    effective_renderer = renderer if renderer is not None else IsolatedPngRenderer()

    async def _handle_card_png_render(
        session: WorkspaceScopedSession,
        job: BackgroundJob,
    ) -> dict[str, Any]:
        try:
            payload = json.loads(job.payload_json or "{}")
            if not isinstance(payload, dict):
                payload = {}
        except json.JSONDecodeError:
            payload = {}

        draft_id = str(job.card_draft_id or payload.get("card_draft_id") or "").strip()
        if not draft_id:
            raise PngRenderError("card_png_render job is missing card_draft_id.")

        draft = session.scalars(select(CardDraft).where(CardDraft.id == draft_id)).first()
        if draft is None:
            raise PngRenderError("Card draft was not found in this workspace.")

        size = str(payload.get("size") or DEFAULT_PNG_SIZE)
        omit_private_footer = bool(payload.get("omit_private_footer", True))
        raw_timeout = payload.get("timeout_seconds")
        timeout_override = (
            float(raw_timeout)
            if raw_timeout is not None
            else float(job.timeout_seconds or 20)
        )

        return await effective_renderer.render_card_draft_to_media_asset(
            session,
            draft,
            media_store=media_store,
            paths=paths,
            size=size,
            omit_private_footer=omit_private_footer,
            timeout_seconds=timeout_override,
        )

    return _handle_card_png_render


def register_card_png_render_handler(
    registry: JobRegistry,
    *,
    media_store: MediaStoreAdapter,
    paths: Any,
    renderer: Any | None = None,
) -> None:
    """Register the async ``card_png_render`` handler on ``registry``."""
    registry.register_background(
        CARD_PNG_RENDER_JOB_TYPE,
        build_card_png_render_handler(
            media_store=media_store,
            paths=paths,
            renderer=renderer,
        ),
    )


def build_linkedin_publish_handler(
    *,
    media_store: MediaStoreAdapter,
    social_registry: Any,
    key_ring: crypto_mod.KeyRing | None = None,
    key_ring_loader: Callable[[], crypto_mod.KeyRing] | None = None,
) -> BackgroundJobHandler:
    """Create the async ``linkedin_publish`` handler for ``background_jobs``.

    Decrypts the workspace's LinkedIn OAuth tokens via canonical AAD, reads the
    rendered PNG bytes from ``MediaStoreAdapter`` (when attached), publishes via
    ``SocialPublisherAdapter``, logs one ``Interaction`` + ``InteractionParticipant``
    rows on confirmed publish, and records redacted errors in ``social_posts``
    without crashing the worker or blind-retrying duplicate posts.
    """
    from .social import (
        LINKEDIN_PROVIDER_ID,
        SocialPublishError,
        load_linkedin_tokens,
        record_social_interaction,
        redact_social_error,
    )

    def _resolve_key_ring() -> crypto_mod.KeyRing:
        if key_ring is not None:
            return key_ring
        if key_ring_loader is not None:
            return key_ring_loader()
        return crypto_mod.load_master_keyring()

    async def _handle_linkedin_publish(
        session: WorkspaceScopedSession,
        job: BackgroundJob,
    ) -> dict[str, Any]:
        try:
            payload = json.loads(job.payload_json or "{}")
            if not isinstance(payload, dict):
                payload = {}
        except json.JSONDecodeError:
            payload = {}

        social_post_id = str(payload.get("social_post_id") or "").strip()
        if not social_post_id:
            raise SocialPublishError("linkedin_publish job is missing social_post_id.")

        post = session.scalars(select(SocialPost).where(SocialPost.id == social_post_id)).first()
        if post is None:
            raise SocialPublishError("Social post record was not found in this workspace.")

        provider_id = str(payload.get("provider_id") or post.platform or LINKEDIN_PROVIDER_ID).strip()
        adapter = social_registry.get(provider_id)
        if adapter is None:
            err_msg = f"No social publisher adapter registered for provider {provider_id!r}."
            post.status = "failed"
            post.error = redact_social_error(err_msg)
            post.updated_at = utc_now()
            session.commit()
            raise SocialPublishError(err_msg)

        secrets_to_scrub: list[str] = []
        try:
            kr = _resolve_key_ring()
            token = load_linkedin_tokens(session, key_ring=kr)
            if token is None or not token.access_token:
                raise SocialPublishError("LinkedIn account is not connected for this workspace.")
            secrets_to_scrub.extend([token.access_token, token.refresh_token])

            image_bytes: bytes | None = None
            alt_text = ""
            if post.media_asset_id:
                asset = session.scalars(
                    select(MediaAsset).where(MediaAsset.id == post.media_asset_id)
                ).first()
                if asset is None:
                    raise SocialPublishError("Attached PNG media asset was not found in this workspace.")
                image_bytes = media_store.get_blob(session.workspace_id, asset.blob_key)
                alt_text = asset.alt_text or asset.original_filename or "Perennote card"

            caption = post.caption
            visibility = post.visibility or "connections"
            draft_id = post.card_draft_id or job.card_draft_id
            raw_recipients = payload.get("recipient_person_ids")
            recipient_ids = (
                [str(pid).strip() for pid in raw_recipients if str(pid).strip()]
                if isinstance(raw_recipients, list)
                else []
            )

            # Release read snapshot before awaiting external HTTP calls.
            session.rollback()

            publish_result = await adapter.publish_post(
                token=token,
                caption=caption,
                image_bytes=image_bytes,
                visibility=visibility,
                alt_text=alt_text,
            )

            now = utc_now()
            post_row = session.scalars(
                select(SocialPost).where(SocialPost.id == social_post_id)
            ).first()
            if post_row is None:
                raise SocialPublishError("Social post disappeared during publish.")
            post_row.status = "published"
            post_row.external_post_id = publish_result.external_post_id
            post_row.external_url = publish_result.external_url
            post_row.error = ""
            post_row.published_at = now
            post_row.updated_at = now

            draft_row: CardDraft | None = None
            if draft_id:
                draft_row = session.scalars(
                    select(CardDraft).where(CardDraft.id == draft_id)
                ).first()

            interaction = record_social_interaction(
                session,
                platform=provider_id,
                caption=post_row.caption,
                social_post_id=post_row.id,
                card_draft=draft_row,
                recipient_person_ids=recipient_ids or None,
                occurred_at=now,
            )
            session.commit()

            return {
                "social_post_id": post_row.id,
                "provider_id": provider_id,
                "status": "published",
                "external_post_id": post_row.external_post_id,
                "external_url": post_row.external_url,
                "image_urn": publish_result.image_urn,
                "interaction_id": interaction.id if interaction is not None else None,
            }
        except asyncio.CancelledError:
            session.rollback()
            post_row = session.scalars(
                select(SocialPost).where(SocialPost.id == social_post_id)
            ).first()
            if post_row is not None and post_row.status == "queued":
                post_row.status = "failed"
                post_row.error = redact_social_error(
                    f"LinkedIn publish job timed out or was cancelled (limit {job.timeout_seconds}s).",
                    secrets_to_scrub=secrets_to_scrub,
                )
                post_row.updated_at = utc_now()
                session.commit()
            raise
        except Exception as exc:
            redacted = redact_social_error(str(exc), secrets_to_scrub=secrets_to_scrub)
            session.rollback()
            post_row = session.scalars(
                select(SocialPost).where(SocialPost.id == social_post_id)
            ).first()
            if post_row is not None:
                post_row.status = "failed"
                post_row.error = redacted
                post_row.updated_at = utc_now()
                session.commit()
            raise SocialPublishError(redacted) from None

    return _handle_linkedin_publish


def register_linkedin_publish_handler(
    registry: JobRegistry,
    *,
    media_store: MediaStoreAdapter,
    social_registry: Any,
    key_ring: crypto_mod.KeyRing | None = None,
    key_ring_loader: Callable[[], crypto_mod.KeyRing] | None = None,
) -> None:
    """Register the async ``linkedin_publish`` handler on ``registry``."""
    registry.register_background(
        LINKEDIN_PUBLISH_JOB_TYPE,
        build_linkedin_publish_handler(
            media_store=media_store,
            social_registry=social_registry,
            key_ring=key_ring,
            key_ring_loader=key_ring_loader,
        ),
    )


async def run_standalone_worker(
    *,
    engine: Engine | None = None,
    database_url: str | None = None,
    data_dir: Path | str | None = None,
    media_store: MediaStoreAdapter | None = None,
    mail_transport: MailTransportAdapter | None = None,
    registry: JobRegistry | None = None,
    claimer: JobClaimer | None = None,
    mode: str | None = None,
    poll_interval_seconds: float = 0.5,
    once: bool = False,
    install_signals: bool = True,
    stop_event: asyncio.Event | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Run the standalone hosted worker loop across ``scheduled_jobs``, ``generation_jobs``, and ``background_jobs``.

    Performs startup stale-sending recovery (``stale_review_required``, zero blind retries),
    claims jobs atomically via the dialect ``JobClaimer`` (PostgreSQL ``FOR UPDATE SKIP LOCKED``
    or SQLite ``BEGIN IMMEDIATE``), executes each claimed job inside ``WorkspaceScopedSession``
    bound to that job's ``workspace_id``, and handles ``SIGTERM``/``SIGINT`` cleanly by draining
    the in-flight job before exiting.
    """
    import signal

    from . import config as cfg_mod
    from . import png_renderer as png_renderer_mod
    from . import social as social_mod
    from .auth import resolve_perennote_mode
    from .db_session import create_db_engine, resolve_database_url
    from .mail_transport import build_mail_transport_from_env
    from .media_store import attach_blob_cleanup_hooks, build_media_store_from_env

    environ = os.environ if env is None else env
    effective_mode = resolve_perennote_mode(mode, env=environ) or "hosted"
    paths = cfg_mod.PerennotePaths.from_data_dir(data_dir)
    owns_engine = engine is None
    resolved_engine = engine or create_db_engine(
        resolve_database_url(database_url, data_dir=paths.data_dir)
    )
    resolved_media_store = media_store or build_media_store_from_env(
        data_dir=paths.data_dir,
        mode=effective_mode,
        env=environ,
    )
    resolved_mail_transport = mail_transport or build_mail_transport_from_env(
        media_store=resolved_media_store,
        mode=effective_mode,
        env=environ,
    )

    resolved_registry = registry or JobRegistry()
    if resolved_registry.get_generation() is None:
        register_generation_job_handler(
            resolved_registry,
            mode=effective_mode,
        )
    if resolved_registry.get_background(CARD_PNG_RENDER_JOB_TYPE) is None:
        register_card_png_render_handler(
            resolved_registry,
            media_store=resolved_media_store,
            paths=paths,
            renderer=png_renderer_mod.IsolatedPngRenderer(),
        )
    if resolved_registry.get_background(LINKEDIN_PUBLISH_JOB_TYPE) is None:
        social_reg = social_mod.SocialAdapterRegistry()
        social_reg.register(
            social_mod.LinkedInPublisher(social_mod.LinkedInOAuthConfig.from_env(environ))
        )
        register_linkedin_publish_handler(
            resolved_registry,
            media_store=resolved_media_store,
            social_registry=social_reg,
        )

    runner = AsyncJobRunner(
        engine=resolved_engine,
        media_store=resolved_media_store,
        mail_transport=resolved_mail_transport,
        registry=resolved_registry,
        claimer=claimer,
        lock_path=None,
        poll_interval_seconds=poll_interval_seconds,
        enforce_solo_single_worker=False,
    )

    detach_hooks = attach_blob_cleanup_hooks(WorkspaceScopedSession, resolved_media_store)
    shutdown_event = stop_event or asyncio.Event()
    installed_sigs: list[int] = []
    loop = asyncio.get_running_loop()

    def _request_shutdown() -> None:
        shutdown_event.set()

    if install_signals:
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, _request_shutdown)
                installed_sigs.append(sig)
            except (NotImplementedError, RuntimeError, ValueError):
                pass

    processed = 0
    recovered: dict[str, int] = {}
    try:
        recovered = await runner.recover_stale_jobs()
        if once:
            while not shutdown_event.is_set():
                claimed = await runner.run_once()
                if claimed is None:
                    break
                processed += 1
        else:
            while not shutdown_event.is_set():
                claimed = await runner.run_once()
                if claimed is not None:
                    processed += 1
                    continue
                try:
                    await asyncio.wait_for(
                        shutdown_event.wait(),
                        timeout=runner.poll_interval_seconds,
                    )
                except TimeoutError:
                    pass
    finally:
        for sig in installed_sigs:
            try:
                loop.remove_signal_handler(sig)
            except (NotImplementedError, RuntimeError, ValueError):
                pass
        detach_hooks()
        if owns_engine:
            resolved_engine.dispose()

    return {
        "ok": True,
        "mode": effective_mode,
        "recovered": recovered,
        "processed": processed,
    }
