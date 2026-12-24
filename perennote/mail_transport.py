"""Workspace-scoped mail transport adapters and encrypted SMTP delivery.

Defines the ``MailTransportAdapter`` abstract interface (``send_message``,
``dispatch_due_scheduled``, ``recover_stale_sending_jobs``) and
``SMTPMailTransportAdapter`` for TLS-enforced SMTP delivery backed by
AEAD-encrypted ``workspace_credentials`` and ``MediaStoreAdapter`` archives.
"""

from __future__ import annotations

import base64
import json
import os
import re
import secrets
import smtplib
import socket
import ssl
import sys
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import formatdate, parseaddr
from typing import Any
from urllib.parse import urlencode

import httpx
from sqlalchemy import select

from . import crypto as crypto_mod
from . import mailer
from . import net_guard
from .auth import resolve_perennote_mode
from .db_session import WorkspaceScopedSession
from .media_store import MediaStoreAdapter
from .models import (
    CampaignItem,
    CardDraft,
    Person,
    ScheduledJob,
    SentMessage,
    WorkspaceCredential,
    new_id,
    utc_now,
)

DEFAULT_SMTP_PURPOSE = "smtp"
GMAIL_OAUTH_CREDENTIAL_PURPOSE = "gmail_oauth"
GMAIL_SEND_SCOPE = "https://www.googleapis.com/auth/gmail.send"
GMAIL_AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GMAIL_TOKEN_URL = "https://oauth2.googleapis.com/token"
GMAIL_SEND_URL = "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"
DEFAULT_HOSTED_SMTP_PORTS: frozenset[int] = frozenset({465, 587, 2525})
STALE_SENDING_TIMEOUT = mailer.STALE_SENDING_TIMEOUT
STALE_REVIEW_GUIDANCE = (
    "Interrupted while sending; check your Sent folder or mail provider logs before "
    "deciding whether to resend. Automatic retry is disabled to prevent duplicate emails."
)

_TLS_STARTTLS_MODES = frozenset({"starttls", "tls"})
_TLS_IMPLICIT_MODES = frozenset({"smtps", "ssl", "implicit_tls", "implicit-tls"})
_HEADER_FIELDS_TO_CHECK = ("From", "To", "Cc", "Bcc", "Subject", "Reply-To")


class MailTransportError(RuntimeError):
    """Base error raised by mail transport adapters."""


class MailConfigurationError(MailTransportError):
    """Raised when workspace SMTP credentials or TLS settings are missing or invalid."""


class MailDeliveryError(MailTransportError):
    """Raised when SMTP transmission fails before message acceptance."""


@dataclass(frozen=True)
class SMTPTarget:
    """Resolved SMTP endpoint returned by an optional host-validation / IP-pinning hook."""

    host: str
    port: int
    connect_host: str | None = None
    server_hostname: str | None = None

    def effective_connect_host(self) -> str:
        return (self.connect_host or self.host).strip()

    def effective_server_hostname(self) -> str:
        return (self.server_hostname or self.host).strip()


@dataclass(frozen=True)
class SMTPCredentials:
    """Validated per-workspace SMTP credentials decrypted from ``workspace_credentials``."""

    credential_id: str
    host: str
    port: int
    username: str
    password: str
    tls_mode: str  # normalized to "starttls" or "smtps"

    def __repr__(self) -> str:
        return (
            f"SMTPCredentials(credential_id={self.credential_id!r}, host={self.host!r}, "
            f"port={self.port!r}, tls_mode={self.tls_mode!r}, username='[REDACTED]', "
            "password='[REDACTED]')"
        )


def _as_utc(dt: datetime) -> datetime:
    """Normalize a datetime to timezone-aware UTC, treating naive values as UTC."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _normalize_tls_mode(raw: Any) -> str:
    mode = str(raw if raw is not None else "starttls").strip().lower()
    if mode in _TLS_STARTTLS_MODES:
        return "starttls"
    if mode in _TLS_IMPLICIT_MODES:
        return "smtps"
    raise MailConfigurationError(
        f"Plaintext or unsupported SMTP TLS mode {raw!r} is refused; "
        "configure 'starttls' or 'smtps'."
    )


def redact_smtp_secrets(
    text: str,
    *,
    username: str = "",
    password: str = "",
    extra_secrets: Sequence[str] = (),
) -> str:
    """Redact raw and base64-encoded SMTP credentials from an error or warning string."""
    if not text:
        return text

    candidates: set[str] = set()

    def _add_variants(secret: str) -> None:
        if not secret:
            return
        candidates.add(secret)
        raw_bytes = secret.encode("utf-8")
        std_b64 = base64.b64encode(raw_bytes).decode("ascii")
        url_b64 = base64.urlsafe_b64encode(raw_bytes).decode("ascii")
        candidates.add(std_b64)
        candidates.add(url_b64)
        stripped_std = std_b64.rstrip("=")
        stripped_url = url_b64.rstrip("=")
        if len(stripped_std) >= 4:
            candidates.add(stripped_std)
        if len(stripped_url) >= 4:
            candidates.add(stripped_url)

    if password:
        _add_variants(password)
        compact_pw = password.replace(" ", "").strip()
        if compact_pw and compact_pw != password:
            _add_variants(compact_pw)
    if username:
        _add_variants(username)
    if username and password:
        _add_variants(f"{username}:{password}")
        _add_variants(f"\x00{username}\x00{password}")
        compact_pw = password.replace(" ", "").strip()
        if compact_pw and compact_pw != password:
            _add_variants(f"{username}:{compact_pw}")
            _add_variants(f"\x00{username}\x00{compact_pw}")
    for extra in extra_secrets:
        if extra:
            _add_variants(extra)

    redacted = text
    for token in sorted(candidates, key=len, reverse=True):
        if token and token in redacted:
            redacted = redacted.replace(token, "[REDACTED]")
    return redacted


def _build_strict_ssl_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    return ctx


class _PinnedSMTPSSL(smtplib.SMTP_SSL):
    """``smtplib.SMTP_SSL`` subclass connecting to a pinned IP while verifying ``server_hostname``."""

    def __init__(
        self,
        *,
        connect_host: str,
        port: int,
        server_hostname: str,
        timeout: float,
        context: ssl.SSLContext,
    ) -> None:
        self._connect_host = connect_host
        self._server_hostname = server_hostname
        super().__init__(host=connect_host, port=port, timeout=timeout, context=context)

    def _get_socket(self, host: str, port: int, timeout: float) -> ssl.SSLSocket:
        raw_sock = socket.create_connection((self._connect_host, port), timeout, self.source_address)
        try:
            return self.context.wrap_socket(raw_sock, server_hostname=self._server_hostname)
        except Exception:
            try:
                raw_sock.close()
            except OSError:
                pass
            raise


def _prepare_outbound_message(
    msg: EmailMessage,
    *,
    bcc_addrs: Sequence[str] | str | None = None,
    refresh_date: datetime | None = None,
) -> tuple[EmailMessage, str, list[str], list[str]]:
    """Validate headers, extract envelope recipients, strip ``Bcc``, and optionally refresh ``Date``.

    Returns ``(prepared_msg, envelope_from, envelope_recipients, normalized_bcc_list)``.
    """
    # Validate headers on the input EmailMessage before serialization so injected CR/LF fails closed.
    for header_name in _HEADER_FIELDS_TO_CHECK:
        for val in msg.get_all(header_name, []):
            mailer.sanitize_header(str(val), header_name.lower())

    raw_bytes = msg.as_bytes()
    prepared = BytesParser(policy=policy.default).parsebytes(raw_bytes)

    for header_name in _HEADER_FIELDS_TO_CHECK:
        for val in prepared.get_all(header_name, []):
            mailer.sanitize_header(str(val), header_name.lower())

    from_vals = prepared.get_all("From", [])
    if not from_vals:
        raise ValueError("Message is missing a valid From header.")
    envelope_from = mailer.validate_email_address(str(from_vals[0]), "from")

    envelope_recipients: list[str] = []
    seen: set[str] = set()
    for header_name in ("To", "Cc"):
        for val in prepared.get_all(header_name, []):
            for addr in mailer.parse_email_list(str(val), header_name.lower()):
                key = addr.lower()
                if key not in seen:
                    seen.add(key)
                    envelope_recipients.append(addr)

    normalized_bcc: list[str] = []
    seen_bcc: set[str] = set()
    for val in prepared.get_all("Bcc", []):
        for addr in mailer.parse_email_list(str(val), "bcc"):
            key = addr.lower()
            if key not in seen_bcc:
                seen_bcc.add(key)
                normalized_bcc.append(addr)
            if key not in seen:
                seen.add(key)
                envelope_recipients.append(addr)

    explicit_bcc_input: list[str] | str | None
    if isinstance(bcc_addrs, str) or bcc_addrs is None:
        explicit_bcc_input = bcc_addrs
    else:
        explicit_bcc_input = list(bcc_addrs)
    for addr in mailer.parse_email_list(explicit_bcc_input, "bcc"):
        key = addr.lower()
        if key not in seen_bcc:
            seen_bcc.add(key)
            normalized_bcc.append(addr)
        if key not in seen:
            seen.add(key)
            envelope_recipients.append(addr)

    if not envelope_recipients:
        raise ValueError("No valid recipient addresses to transmit to.")

    while "Bcc" in prepared:
        del prepared["Bcc"]

    if refresh_date is not None:
        ref_utc = _as_utc(refresh_date)
        while "Date" in prepared:
            del prepared["Date"]
        prepared["Date"] = formatdate(timeval=ref_utc.timestamp(), localtime=True)

    return prepared, envelope_from, envelope_recipients, normalized_bcc


def _build_archive_blob_key(*, slug: str, to_addr: str, is_test: bool, now: datetime) -> str:
    ts = _as_utc(now).strftime("%Y%m%d-%H%M%S")
    mode = "test" if is_test else "live"
    raw_label = slug.strip().lower() if slug.strip() else parseaddr(to_addr)[1].split("@", 1)[0].lower()
    label = re.sub(r"[^a-z0-9]+", "-", raw_label).strip("-")[:40] or "greeting"
    return f"sent/{ts}-{mode}-{label}-{secrets.token_hex(4)}.eml"


class MailTransportAdapter(ABC):
    """Abstract workspace-scoped outbound mail transport contract."""

    @abstractmethod
    def send_message(
        self,
        session: WorkspaceScopedSession,
        msg: EmailMessage,
        *,
        bcc_addrs: Sequence[str] | str | None = None,
        credential_id: str | None = None,
        card_draft_id: str | None = None,
        scheduled_job_id: str | None = None,
        person_id: str | None = None,
        household_id: str | None = None,
        slug: str = "",
        template: str = "",
        is_test: bool = False,
        archive_blob_key: str | None = None,
        now: datetime | None = None,
        commit: bool = True,
    ) -> SentMessage:
        """Send an email over the workspace's configured transport and archive the transmitted .eml."""

    @abstractmethod
    def dispatch_due_scheduled(
        self,
        session: WorkspaceScopedSession,
        *,
        now: datetime | None = None,
        dry_run: bool = False,
        credential_id: str | None = None,
    ) -> list[ScheduledJob]:
        """Recover stale sending jobs and dispatch all due scheduled jobs for the workspace."""

    @abstractmethod
    def recover_stale_sending_jobs(
        self,
        session: WorkspaceScopedSession,
        *,
        now: datetime | None = None,
        commit: bool = True,
    ) -> list[ScheduledJob]:
        """Transition stale ``sending`` jobs past the timeout to ``stale_review_required``."""


def resolve_allowed_smtp_ports(
    *,
    allowed_ports: Sequence[int] | None = None,
    env: Mapping[str, str] | None = None,
) -> frozenset[int]:
    """Resolve allowed hosted SMTP ports (defaults to ``{465, 587, 2525}`` unless allowlisted)."""
    if allowed_ports is not None:
        ports: set[int] = set()
        for raw_p in allowed_ports:
            if isinstance(raw_p, bool) or not isinstance(raw_p, int) or not (1 <= raw_p <= 65535):
                raise MailConfigurationError(f"Invalid allowlisted SMTP port: {raw_p!r}.")
            ports.add(raw_p)
        if not ports:
            raise MailConfigurationError("Allowed SMTP port set must not be empty.")
        return frozenset(ports)

    environ = os.environ if env is None else env
    raw_env = (environ.get("PERENNOTE_ALLOWED_SMTP_PORTS") or "").strip()
    if not raw_env:
        return DEFAULT_HOSTED_SMTP_PORTS

    parsed: set[int] = set()
    for token in raw_env.split(","):
        part = token.strip()
        if not part:
            continue
        try:
            port_val = int(part)
        except ValueError as exc:
            raise MailConfigurationError(
                f"Invalid port {part!r} in PERENNOTE_ALLOWED_SMTP_PORTS."
            ) from exc
        if not (1 <= port_val <= 65535):
            raise MailConfigurationError(
                f"Port {port_val} in PERENNOTE_ALLOWED_SMTP_PORTS is outside 1..65535."
            )
        parsed.add(port_val)
    if not parsed:
        return DEFAULT_HOSTED_SMTP_PORTS
    return frozenset(parsed)


def build_hosted_smtp_host_validator(
    *,
    allowed_ports: Sequence[int] | None = None,
    env: Mapping[str, str] | None = None,
    resolver: Callable[..., list[Any]] | None = None,
) -> Callable[[str, int], SMTPTarget]:
    """Build a hosted SMTP host validator enforcing port allowlists, SSRF blocking, and IP pinning."""
    effective_ports = resolve_allowed_smtp_ports(allowed_ports=allowed_ports, env=env)

    def _validate(host: str, port: int) -> SMTPTarget:
        if port not in effective_ports:
            allowed_list = ", ".join(str(p) for p in sorted(effective_ports))
            raise MailConfigurationError(
                f"SMTP port {port} is refused in hosted mode; allowed ports: {allowed_list}."
            )
        try:
            resolved = net_guard.resolve_and_validate_host(
                host,
                port,
                mode="hosted",
                require_public=True,
                resolver=resolver,
            )
        except net_guard.NetGuardError as exc:
            raise MailConfigurationError(
                f"Hosted SMTP target rejected by SSRF guard: {exc}"
            ) from None
        return SMTPTarget(
            host=resolved.host,
            port=resolved.port,
            connect_host=resolved.pinned_ip,
            server_hostname=resolved.host,
        )

    return _validate


class SMTPMailTransportAdapter(MailTransportAdapter):
    """TLS-enforced SMTP transport reading AEAD-encrypted credentials and archiving via MediaStore."""

    def __init__(
        self,
        *,
        media_store: MediaStoreAdapter,
        key_ring: crypto_mod.KeyRing | None = None,
        key_ring_loader: Callable[[], crypto_mod.KeyRing] | None = None,
        host_validator: Callable[[str, int], SMTPTarget | None] | None = None,
        connection_factory: Callable[[SMTPTarget, str, ssl.SSLContext, float], Any] | None = None,
        timeout_seconds: float = 30.0,
        stale_sending_timeout: timedelta = STALE_SENDING_TIMEOUT,
        credential_purpose: str = DEFAULT_SMTP_PURPOSE,
        mode: str | None = None,
        allowed_ports: Sequence[int] | None = None,
        resolver: Callable[..., list[Any]] | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self.media_store = media_store
        self._key_ring = key_ring
        self._key_ring_loader = key_ring_loader
        effective_mode = resolve_perennote_mode(mode, env=env)
        if host_validator is None and effective_mode == "hosted":
            self._host_validator: Callable[[str, int], SMTPTarget | None] | None = (
                build_hosted_smtp_host_validator(
                    allowed_ports=allowed_ports,
                    env=env,
                    resolver=resolver,
                )
            )
        else:
            self._host_validator = host_validator
        self._connection_factory = connection_factory
        self.timeout_seconds = float(timeout_seconds)
        self.stale_sending_timeout = stale_sending_timeout
        self.credential_purpose = credential_purpose

    def _resolve_key_ring(self) -> crypto_mod.KeyRing:
        if self._key_ring is not None:
            return self._key_ring
        if self._key_ring_loader is not None:
            return self._key_ring_loader()
        return crypto_mod.load_master_keyring()

    def validate_host(self, host: str, port: int) -> SMTPTarget:
        """Validate target SMTP host/port via optional hosted SSRF/IP-pinning hook."""
        clean_host = mailer.sanitize_header(str(host or ""), "smtp_host")
        if not clean_host:
            raise MailConfigurationError("SMTP host must be non-empty.")
        if not isinstance(port, int) or isinstance(port, bool) or not (1 <= port <= 65535):
            raise MailConfigurationError(f"SMTP port must be an integer in 1..65535; got {port!r}.")
        if self._host_validator is not None:
            validated = self._host_validator(clean_host, port)
            if validated is not None:
                if not isinstance(validated, SMTPTarget):
                    raise TypeError("host_validator must return SMTPTarget or None.")
                return validated
        return SMTPTarget(host=clean_host, port=port)

    def load_smtp_credentials(
        self,
        session: WorkspaceScopedSession,
        *,
        credential_id: str | None = None,
    ) -> SMTPCredentials:
        """Load and decrypt workspace SMTP credentials using canonical AAD binding."""
        stmt = select(WorkspaceCredential).where(
            WorkspaceCredential.purpose == self.credential_purpose
        )
        if credential_id is not None:
            stmt = stmt.where(WorkspaceCredential.id == credential_id)
        stmt = stmt.order_by(
            WorkspaceCredential.updated_at.desc(),
            WorkspaceCredential.created_at.desc(),
            WorkspaceCredential.id.desc(),
        )
        cred_row = session.scalars(stmt).first()
        if cred_row is None:
            raise MailConfigurationError(
                f"No SMTP credentials configured for workspace {session.workspace_id!r}."
            )

        try:
            key_ring = self._resolve_key_ring()
            payload = crypto_mod.decrypt_json(
                cred_row.ciphertext,
                workspace_id=session.workspace_id,
                credential_id=cred_row.id,
                purpose=self.credential_purpose,
                key_ring=key_ring,
                expected_key_version=cred_row.key_version,
            )
        except crypto_mod.CryptoError as exc:
            raise MailConfigurationError(
                f"Failed to decrypt SMTP credentials ({cred_row.id}): {exc}"
            ) from exc

        tls_mode = _normalize_tls_mode(payload.get("tls_mode", "starttls"))
        default_port = 465 if tls_mode == "smtps" else 587
        raw_port = payload.get("port", default_port)
        if isinstance(raw_port, bool):
            raise MailConfigurationError(f"Invalid SMTP port in credential {cred_row.id}.")
        try:
            port = int(raw_port)
        except (TypeError, ValueError) as exc:
            raise MailConfigurationError(f"Invalid SMTP port in credential {cred_row.id}.") from exc
        if not (1 <= port <= 65535):
            raise MailConfigurationError(f"SMTP port out of range (1..65535) in credential {cred_row.id}.")

        host = str(payload.get("host") or "").strip()
        if not host:
            raise MailConfigurationError(f"SMTP host is required in credential {cred_row.id}.")
        username = str(payload.get("username") or "").strip()
        password = str(payload.get("password") or "")
        if not username or not password.strip():
            raise MailConfigurationError(
                f"SMTP username and password are required in credential {cred_row.id}."
            )

        return SMTPCredentials(
            credential_id=cred_row.id,
            host=host,
            port=port,
            username=username,
            password=password,
            tls_mode=tls_mode,
        )

    def _open_smtp_connection(
        self,
        target: SMTPTarget,
        tls_mode: str,
        ssl_context: ssl.SSLContext,
    ) -> Any:
        if not ssl_context.check_hostname or ssl_context.verify_mode != ssl.CERT_REQUIRED:
            raise MailConfigurationError(
                "SMTP TLS requires certificate verification and hostname checking."
            )
        if self._connection_factory is not None:
            return self._connection_factory(target, tls_mode, ssl_context, self.timeout_seconds)

        connect_host = target.effective_connect_host()
        server_hostname = target.effective_server_hostname()
        if tls_mode == "smtps":
            if connect_host != server_hostname:
                return _PinnedSMTPSSL(
                    connect_host=connect_host,
                    port=target.port,
                    server_hostname=server_hostname,
                    timeout=self.timeout_seconds,
                    context=ssl_context,
                )
            return smtplib.SMTP_SSL(
                connect_host,
                target.port,
                timeout=self.timeout_seconds,
                context=ssl_context,
            )
        if tls_mode == "starttls":
            return smtplib.SMTP(connect_host, target.port, timeout=self.timeout_seconds)
        raise MailConfigurationError(f"Unsupported TLS mode: {tls_mode!r}")

    def _transmit_smtp(
        self,
        prepared_msg: EmailMessage,
        *,
        envelope_from: str,
        envelope_recipients: list[str],
        creds: SMTPCredentials,
        target: SMTPTarget,
    ) -> None:
        ssl_context = _build_strict_ssl_context()
        try:
            with self._open_smtp_connection(target, creds.tls_mode, ssl_context) as server:
                if creds.tls_mode == "starttls":
                    server.ehlo()
                    if hasattr(server, "has_extn") and not server.has_extn("starttls"):
                        raise MailDeliveryError(
                            "SMTP server does not advertise STARTTLS; refusing plaintext auth downgrade."
                        )
                    server_hostname = target.effective_server_hostname()
                    if server_hostname and target.effective_connect_host() != server_hostname:
                        server._host = server_hostname
                    server.starttls(context=ssl_context)
                    server.ehlo()
                elif creds.tls_mode == "smtps":
                    server.ehlo()
                else:
                    raise MailConfigurationError(
                        f"Plaintext SMTP transmission is prohibited (tls_mode={creds.tls_mode!r})."
                    )
                server.login(creds.username, creds.password)
                server.send_message(
                    prepared_msg,
                    from_addr=envelope_from,
                    to_addrs=envelope_recipients,
                )
        except MailConfigurationError:
            raise
        except MailDeliveryError:
            raise
        except Exception as exc:
            redacted = redact_smtp_secrets(
                str(exc),
                username=creds.username,
                password=creds.password,
            )
            raise MailDeliveryError(f"SMTP delivery failed: {redacted}") from None

    def send_message(
        self,
        session: WorkspaceScopedSession,
        msg: EmailMessage,
        *,
        bcc_addrs: Sequence[str] | str | None = None,
        credential_id: str | None = None,
        card_draft_id: str | None = None,
        scheduled_job_id: str | None = None,
        person_id: str | None = None,
        household_id: str | None = None,
        slug: str = "",
        template: str = "",
        is_test: bool = False,
        archive_blob_key: str | None = None,
        now: datetime | None = None,
        commit: bool = True,
    ) -> SentMessage:
        ref_now = _as_utc(now or utc_now())
        prepared_msg, envelope_from, envelope_recipients, normalized_bcc = _prepare_outbound_message(
            msg,
            bcc_addrs=bcc_addrs,
        )
        creds = self.load_smtp_credentials(session, credential_id=credential_id)
        target = self.validate_host(creds.host, creds.port)

        self._transmit_smtp(
            prepared_msg,
            envelope_from=envelope_from,
            envelope_recipients=envelope_recipients,
            creds=creds,
            target=target,
        )

        # Post-SMTP archive error isolation: delivery already succeeded; never retry SMTP.
        to_header = str(prepared_msg.get("To", ""))
        subject = str(prepared_msg.get("Subject", ""))
        chosen_key = archive_blob_key or _build_archive_blob_key(
            slug=slug,
            to_addr=to_header,
            is_test=is_test,
            now=ref_now,
        )
        if not chosen_key.lower().endswith(".eml"):
            chosen_key = f"{chosen_key}.eml"

        archived_key = ""
        archive_warning = ""
        try:
            archived_key = self.media_store.put_blob(
                session.workspace_id,
                chosen_key,
                prepared_msg.as_bytes(),
                content_type="message/rfc822",
            )
        except Exception as exc:
            archive_warning = redact_smtp_secrets(
                f"Sent, but archiving .eml failed: {exc}",
                username=creds.username,
                password=creds.password,
            )
            sys.stderr.write(f"[perennote] WARNING: {archive_warning}\n")

        sent_row = SentMessage(
            workspace_id=session.workspace_id,
            card_draft_id=card_draft_id,
            scheduled_job_id=scheduled_job_id,
            person_id=person_id,
            household_id=household_id,
            slug=slug,
            template=template,
            from_email=envelope_from,
            to_addr=to_header,
            bcc_json=json.dumps(normalized_bcc, ensure_ascii=False),
            subject=subject,
            is_test=bool(is_test),
            status="sent",
            eml_blob_key=archived_key,
            archive_warning=archive_warning,
            error="",
            sent_at=ref_now,
            created_at=ref_now,
            updated_at=ref_now,
        )
        session.add(sent_row)
        session.flush()
        if commit:
            session.commit()
        return sent_row

    def recover_stale_sending_jobs(
        self,
        session: WorkspaceScopedSession,
        *,
        now: datetime | None = None,
        commit: bool = True,
    ) -> list[ScheduledJob]:
        ref_now = _as_utc(now or utc_now())
        stmt = (
            select(ScheduledJob)
            .where(ScheduledJob.status == "sending")
            .order_by(ScheduledJob.send_at.asc(), ScheduledJob.id.asc())
        )
        sending_jobs = list(session.scalars(stmt).all())
        recovered: list[ScheduledJob] = []
        for job in sending_jobs:
            started_dt = _as_utc(job.sending_started_at or job.send_at)
            if ref_now - started_dt >= self.stale_sending_timeout:
                job.status = "stale_review_required"
                job.error = STALE_REVIEW_GUIDANCE
                job.updated_at = ref_now
                recovered.append(job)
        if recovered:
            session.flush()
            if commit:
                session.commit()
        return recovered

    def dispatch_due_scheduled(
        self,
        session: WorkspaceScopedSession,
        *,
        now: datetime | None = None,
        dry_run: bool = False,
        credential_id: str | None = None,
    ) -> list[ScheduledJob]:
        ref_now = _as_utc(now or utc_now())
        results: list[ScheduledJob] = []

        if not dry_run:
            results.extend(self.recover_stale_sending_jobs(session, now=ref_now, commit=True))

        due_stmt = (
            select(ScheduledJob)
            .where(
                ScheduledJob.status == "scheduled",
                ScheduledJob.send_at <= ref_now,
            )
            .order_by(ScheduledJob.send_at.asc(), ScheduledJob.id.asc())
        )
        due_jobs = list(session.scalars(due_stmt).all())
        if dry_run or not due_jobs:
            return due_jobs if dry_run else results

        for job in due_jobs:
            creds: SMTPCredentials | None = None
            try:
                creds = self.load_smtp_credentials(session, credential_id=credential_id)
            except Exception as exc:
                err_msg = redact_smtp_secrets(str(exc))
                job.status = "failed"
                job.error = err_msg
                job.updated_at = ref_now
                session.commit()
                results.append(job)
                continue

            if not job.eml_blob_key:
                job.status = "failed"
                job.error = "Scheduled .eml blob key is missing."
                job.updated_at = ref_now
                session.commit()
                results.append(job)
                continue

            try:
                raw_eml = self.media_store.get_blob(session.workspace_id, job.eml_blob_key)
            except Exception as exc:
                err_msg = redact_smtp_secrets(
                    f"Scheduled .eml blob could not be loaded: {exc}",
                    username=creds.username,
                    password=creds.password,
                )
                job.status = "failed"
                job.error = err_msg
                job.updated_at = ref_now
                session.commit()
                results.append(job)
                continue

            # Persist 'sending' state before calling SMTP so crashes recover to stale_review_required.
            job.status = "sending"
            job.sending_started_at = ref_now
            job.updated_at = ref_now
            session.commit()

            try:
                parsed_msg = BytesParser(policy=policy.default).parsebytes(raw_eml)
                try:
                    stored_bcc = json.loads(job.bcc_json or "[]")
                    if not isinstance(stored_bcc, list):
                        stored_bcc = []
                except json.JSONDecodeError:
                    stored_bcc = []

                prepared_msg, envelope_from, envelope_recipients, normalized_bcc = (
                    _prepare_outbound_message(
                        parsed_msg,
                        bcc_addrs=stored_bcc,
                        refresh_date=ref_now,
                    )
                )
                target = self.validate_host(creds.host, creds.port)
                self._transmit_smtp(
                    prepared_msg,
                    envelope_from=envelope_from,
                    envelope_recipients=envelope_recipients,
                    creds=creds,
                    target=target,
                )
            except Exception as exc:
                redacted_err = redact_smtp_secrets(
                    str(exc),
                    username=creds.username,
                    password=creds.password,
                )
                fail_ts = utc_now()
                job.status = "failed"
                job.error = redacted_err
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
                        error=redacted_err,
                        sent_at=fail_ts,
                        created_at=fail_ts,
                        updated_at=fail_ts,
                    )
                )
                session.commit()
                results.append(job)
                continue

            # SMTP accepted: isolate post-send archival from delivery status and never retry SMTP.
            sent_ts = utc_now()
            archive_key = _build_archive_blob_key(
                slug=job.slug,
                to_addr=str(prepared_msg.get("To", job.to_addr)),
                is_test=bool(job.is_test),
                now=sent_ts,
            )
            archived_key = ""
            archive_warning = ""
            try:
                archived_key = self.media_store.put_blob(
                    session.workspace_id,
                    archive_key,
                    prepared_msg.as_bytes(),
                    content_type="message/rfc822",
                )
            except Exception as exc:
                archive_warning = redact_smtp_secrets(
                    f"Sent, but archiving .eml failed: {exc}",
                    username=creds.username,
                    password=creds.password,
                )
                sys.stderr.write(f"[perennote] WARNING: {archive_warning}\n")

            job.status = "sent"
            job.sent_at = sent_ts
            job.sent_eml_blob_key = archived_key
            job.error = archive_warning
            job.updated_at = sent_ts

            session.add(
                SentMessage(
                    workspace_id=session.workspace_id,
                    card_draft_id=job.card_draft_id,
                    scheduled_job_id=job.id,
                    person_id=job.person_id,
                    household_id=job.household_id,
                    slug=job.slug,
                    template=job.template,
                    from_email=envelope_from,
                    to_addr=str(prepared_msg.get("To", job.to_addr)),
                    bcc_json=json.dumps(normalized_bcc, ensure_ascii=False),
                    subject=str(prepared_msg.get("Subject", job.subject)),
                    is_test=bool(job.is_test),
                    status="sent",
                    eml_blob_key=archived_key,
                    archive_warning=archive_warning,
                    error="",
                    sent_at=sent_ts,
                    created_at=sent_ts,
                    updated_at=sent_ts,
                )
            )

            if not job.is_test:
                if job.person_id:
                    person = session.scalars(
                        select(Person).where(Person.id == job.person_id)
                    ).first()
                    if person is not None and (
                        person.last_contacted_at is None or sent_ts > person.last_contacted_at
                    ):
                        person.last_contacted_at = sent_ts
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
            results.append(job)

        return results


@dataclass(frozen=True)
class GmailOAuthConfig:
    """Operator configuration for invited Gmail OAuth 2.0 (``gmail.send``) mail delivery."""

    client_id: str = ""
    client_secret: str = ""
    redirect_uri: str = ""
    scope: str = GMAIL_SEND_SCOPE
    authorize_url: str = GMAIL_AUTHORIZE_URL
    token_url: str = GMAIL_TOKEN_URL
    send_url: str = GMAIL_SEND_URL
    timeout_seconds: float = 20.0

    @property
    def is_configured(self) -> bool:
        return bool(
            self.client_id.strip()
            and self.client_secret.strip()
            and self.redirect_uri.strip()
        )

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "GmailOAuthConfig":
        environ = os.environ if env is None else env
        return cls(
            client_id=(environ.get("PERENNOTE_GMAIL_CLIENT_ID") or "").strip(),
            client_secret=(environ.get("PERENNOTE_GMAIL_CLIENT_SECRET") or "").strip(),
            redirect_uri=(environ.get("PERENNOTE_GMAIL_REDIRECT_URI") or "").strip(),
            scope=(environ.get("PERENNOTE_GMAIL_SCOPE") or GMAIL_SEND_SCOPE).strip()
            or GMAIL_SEND_SCOPE,
            authorize_url=(environ.get("PERENNOTE_GMAIL_AUTHORIZE_URL") or GMAIL_AUTHORIZE_URL).strip()
            or GMAIL_AUTHORIZE_URL,
            token_url=(environ.get("PERENNOTE_GMAIL_TOKEN_URL") or GMAIL_TOKEN_URL).strip()
            or GMAIL_TOKEN_URL,
            send_url=(environ.get("PERENNOTE_GMAIL_SEND_URL") or GMAIL_SEND_URL).strip()
            or GMAIL_SEND_URL,
        )


@dataclass(frozen=True)
class GmailTokenBundle:
    """Decrypted workspace Gmail OAuth 2.0 token bundle (never prints raw tokens in ``repr``)."""

    credential_id: str
    access_token: str
    refresh_token: str = ""
    expires_at: str | None = None
    scope: str = GMAIL_SEND_SCOPE
    account_email: str = ""

    def __repr__(self) -> str:
        return (
            f"GmailTokenBundle(credential_id={self.credential_id!r}, "
            f"account_email={self.account_email!r}, scope={self.scope!r}, "
            f"has_refresh_token={bool(self.refresh_token)})"
        )


def build_gmail_authorize_url(
    config: GmailOAuthConfig,
    *,
    state: str,
    code_challenge: str,
    redirect_uri: str,
    scope: str | None = None,
) -> str:
    """Build the official Google OAuth 2.0 authorization URL with PKCE ``S256`` and ``gmail.send``."""
    if not config.is_configured:
        raise MailConfigurationError(
            "Gmail OAuth is not configured (set PERENNOTE_GMAIL_CLIENT_ID, "
            "PERENNOTE_GMAIL_CLIENT_SECRET, and PERENNOTE_GMAIL_REDIRECT_URI)."
        )
    params = {
        "response_type": "code",
        "client_id": config.client_id,
        "redirect_uri": redirect_uri,
        "scope": (scope or config.scope or GMAIL_SEND_SCOPE).strip(),
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "access_type": "offline",
        "prompt": "consent",
    }
    sep = "&" if "?" in config.authorize_url else "?"
    return f"{config.authorize_url}{sep}{urlencode(params)}"


async def exchange_gmail_code(
    config: GmailOAuthConfig,
    *,
    code: str,
    code_verifier: str,
    redirect_uri: str,
    transport: httpx.AsyncBaseTransport | None = None,
    now: datetime | None = None,
) -> GmailTokenBundle:
    """Exchange a Gmail OAuth authorization code and PKCE verifier for encrypted-ready tokens."""
    if not config.is_configured:
        raise MailConfigurationError("Gmail OAuth is not configured.")
    clean_code = str(code or "").strip()
    if not clean_code:
        raise MailConfigurationError("Missing Gmail OAuth authorization code.")

    form = {
        "grant_type": "authorization_code",
        "code": clean_code,
        "code_verifier": code_verifier,
        "redirect_uri": redirect_uri,
        "client_id": config.client_id,
        "client_secret": config.client_secret,
    }
    try:
        async with httpx.AsyncClient(
            transport=transport,
            timeout=config.timeout_seconds,
            follow_redirects=False,
        ) as client:
            resp = await client.post(
                config.token_url,
                data=form,
                headers={"Accept": "application/json"},
            )
        if resp.status_code != 200:
            safe = redact_smtp_secrets(
                resp.text[:300],
                extra_secrets=(config.client_secret,),
            )
            raise MailDeliveryError(
                f"Gmail OAuth token exchange failed (HTTP {resp.status_code}): {safe}"
            )
        data = resp.json()
    except MailTransportError:
        raise
    except Exception as exc:
        safe = redact_smtp_secrets(str(exc), extra_secrets=(config.client_secret,))
        raise MailDeliveryError(f"Gmail OAuth token exchange failed: {safe}") from None

    access_token = str((data or {}).get("access_token") or "").strip()
    refresh_token = str((data or {}).get("refresh_token") or "").strip()
    if not access_token:
        raise MailDeliveryError("Gmail OAuth token response did not include an access_token.")

    ref_now = _as_utc(now or utc_now())
    expires_at: str | None = None
    raw_exp = (data or {}).get("expires_in")
    if isinstance(raw_exp, (int, float)) and not isinstance(raw_exp, bool) and raw_exp > 0:
        expires_at = (ref_now + timedelta(seconds=int(raw_exp))).isoformat()

    scope = str((data or {}).get("scope") or config.scope or GMAIL_SEND_SCOPE).strip()
    account_email = str((data or {}).get("email") or "").strip().lower()
    return GmailTokenBundle(
        credential_id="",
        access_token=access_token,
        refresh_token=refresh_token,
        expires_at=expires_at,
        scope=scope,
        account_email=account_email,
    )


def store_gmail_tokens(
    session: WorkspaceScopedSession,
    bundle: GmailTokenBundle,
    *,
    key_ring: crypto_mod.KeyRing,
    now: datetime | None = None,
) -> WorkspaceCredential:
    """Encrypt and upsert workspace Gmail OAuth tokens in ``workspace_credentials`` via canonical AAD."""
    ref_now = _as_utc(now or utc_now())
    existing = session.scalars(
        select(WorkspaceCredential)
        .where(WorkspaceCredential.purpose == GMAIL_OAUTH_CREDENTIAL_PURPOSE)
        .order_by(WorkspaceCredential.updated_at.desc(), WorkspaceCredential.id.desc())
    ).first()

    # Preserve an existing refresh_token if Google omitted refresh_token on re-consent/refresh.
    effective_refresh = bundle.refresh_token
    if not effective_refresh and existing is not None:
        try:
            prev_payload = crypto_mod.decrypt_json(
                existing.ciphertext,
                workspace_id=session.workspace_id,
                credential_id=existing.id,
                purpose=GMAIL_OAUTH_CREDENTIAL_PURPOSE,
                key_ring=key_ring,
                expected_key_version=existing.key_version,
            )
            effective_refresh = str(prev_payload.get("refresh_token") or "").strip()
        except crypto_mod.CryptoError:
            pass

    cred_id = existing.id if existing is not None else new_id()
    secret_payload = {
        "access_token": bundle.access_token,
        "refresh_token": effective_refresh,
        "expires_at": bundle.expires_at,
        "scope": bundle.scope or GMAIL_SEND_SCOPE,
        "account_email": bundle.account_email,
    }
    key_ver, env_json = crypto_mod.encrypt_json(
        secret_payload,
        workspace_id=session.workspace_id,
        credential_id=cred_id,
        purpose=GMAIL_OAUTH_CREDENTIAL_PURPOSE,
        key_ring=key_ring,
    )
    meta = {
        "scope": bundle.scope or GMAIL_SEND_SCOPE,
        "account_email": bundle.account_email,
        "expires_at": bundle.expires_at,
        "has_refresh_token": bool(effective_refresh),
    }

    if existing is not None:
        existing.key_version = key_ver
        existing.ciphertext = env_json
        existing.label = f"Gmail OAuth ({bundle.account_email or 'connected'})"[:255]
        existing.metadata_json = json.dumps(meta, ensure_ascii=False)
        existing.updated_at = ref_now
        session.flush()
        return existing

    row = WorkspaceCredential(
        id=cred_id,
        workspace_id=session.workspace_id,
        purpose=GMAIL_OAUTH_CREDENTIAL_PURPOSE,
        label=f"Gmail OAuth ({bundle.account_email or 'connected'})"[:255],
        key_version=key_ver,
        ciphertext=env_json,
        metadata_json=json.dumps(meta, ensure_ascii=False),
        created_at=ref_now,
        updated_at=ref_now,
    )
    session.add(row)
    session.flush()
    return row


def load_gmail_tokens(
    session: WorkspaceScopedSession,
    *,
    key_ring: crypto_mod.KeyRing,
    credential_id: str | None = None,
) -> GmailTokenBundle | None:
    """Load and decrypt workspace Gmail OAuth tokens using canonical AAD binding."""
    stmt = select(WorkspaceCredential).where(
        WorkspaceCredential.purpose == GMAIL_OAUTH_CREDENTIAL_PURPOSE
    )
    if credential_id is not None:
        stmt = stmt.where(WorkspaceCredential.id == credential_id)
    stmt = stmt.order_by(WorkspaceCredential.updated_at.desc(), WorkspaceCredential.id.desc())
    row = session.scalars(stmt).first()
    if row is None:
        return None

    try:
        payload = crypto_mod.decrypt_json(
            row.ciphertext,
            workspace_id=session.workspace_id,
            credential_id=row.id,
            purpose=GMAIL_OAUTH_CREDENTIAL_PURPOSE,
            key_ring=key_ring,
            expected_key_version=row.key_version,
        )
    except crypto_mod.CryptoError as exc:
        raise MailConfigurationError(
            f"Failed to decrypt Gmail OAuth credentials ({row.id}): {exc}"
        ) from exc

    return GmailTokenBundle(
        credential_id=row.id,
        access_token=str(payload.get("access_token") or "").strip(),
        refresh_token=str(payload.get("refresh_token") or "").strip(),
        expires_at=str(payload.get("expires_at") or "").strip() or None,
        scope=str(payload.get("scope") or GMAIL_SEND_SCOPE).strip(),
        account_email=str(payload.get("account_email") or "").strip().lower(),
    )


def get_gmail_connection_status(
    session: WorkspaceScopedSession,
    *,
    config: GmailOAuthConfig,
) -> dict[str, Any]:
    """Return masked Gmail OAuth connection status (never exposes raw tokens)."""
    row = session.scalars(
        select(WorkspaceCredential)
        .where(WorkspaceCredential.purpose == GMAIL_OAUTH_CREDENTIAL_PURPOSE)
        .order_by(WorkspaceCredential.updated_at.desc(), WorkspaceCredential.id.desc())
    ).first()
    if row is None:
        return {
            "provider": "gmail",
            "configured": config.is_configured,
            "connected": False,
            "account_email": "",
            "scope": config.scope,
            "expires_at": None,
            "has_refresh_token": False,
        }
    try:
        meta = json.loads(row.metadata_json or "{}")
        if not isinstance(meta, dict):
            meta = {}
    except json.JSONDecodeError:
        meta = {}
    return {
        "provider": "gmail",
        "configured": config.is_configured,
        "connected": True,
        "credential_id": row.id,
        "account_email": str(meta.get("account_email") or ""),
        "scope": str(meta.get("scope") or config.scope),
        "expires_at": meta.get("expires_at"),
        "has_refresh_token": bool(meta.get("has_refresh_token", False)),
        "connected_at": _as_utc(row.created_at).isoformat() if row.created_at else None,
        "updated_at": _as_utc(row.updated_at).isoformat() if row.updated_at else None,
    }


def disconnect_gmail_credential(session: WorkspaceScopedSession) -> bool:
    """Remove all workspace ``gmail_oauth`` credentials."""
    rows = list(
        session.scalars(
            select(WorkspaceCredential).where(
                WorkspaceCredential.purpose == GMAIL_OAUTH_CREDENTIAL_PURPOSE
            )
        ).all()
    )
    if not rows:
        return False
    for row in rows:
        session.delete(row)
    session.flush()
    return True


def _token_is_expiring(expires_at: str | None, *, now: datetime, leeway_seconds: int = 60) -> bool:
    if not expires_at:
        return False
    try:
        text = expires_at.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        parsed = datetime.fromisoformat(text)
        exp_utc = _as_utc(parsed)
    except ValueError:
        return False
    return _as_utc(now) + timedelta(seconds=leeway_seconds) >= exp_utc


class GmailOAuthMailTransportAdapter(MailTransportAdapter):
    """Invited Gmail OAuth (``gmail.send``) mail transport preserving all six R-18 invariants.

    Stores encrypted access/refresh tokens in ``workspace_credentials`` using canonical
    AAD, refreshes expired tokens automatically over ``httpx``, submits base64url-encoded
    RFC 5322 MIME payloads to the Gmail API, isolates post-accept ``.eml`` archiving via
    ``MediaStoreAdapter`` without duplicate sends, recovers stale ``sending`` jobs to
    ``stale_review_required`` without blind retries, and redacts all tokens/secrets.
    """

    def __init__(
        self,
        *,
        media_store: MediaStoreAdapter,
        config: GmailOAuthConfig | None = None,
        key_ring: crypto_mod.KeyRing | None = None,
        key_ring_loader: Callable[[], crypto_mod.KeyRing] | None = None,
        http_transport: httpx.BaseTransport | None = None,
        stale_sending_timeout: timedelta = STALE_SENDING_TIMEOUT,
    ) -> None:
        self.media_store = media_store
        self.config = config if config is not None else GmailOAuthConfig.from_env()
        self._key_ring = key_ring
        self._key_ring_loader = key_ring_loader
        self._http_transport = http_transport
        self.stale_sending_timeout = stale_sending_timeout

    def _resolve_key_ring(self) -> crypto_mod.KeyRing:
        if self._key_ring is not None:
            return self._key_ring
        if self._key_ring_loader is not None:
            return self._key_ring_loader()
        return crypto_mod.load_master_keyring()

    def _redact(self, message: str, *, tokens: GmailTokenBundle | None = None) -> str:
        secrets_list: list[str] = []
        if self.config.client_secret:
            secrets_list.append(self.config.client_secret)
        if tokens is not None:
            if tokens.access_token:
                secrets_list.append(tokens.access_token)
            if tokens.refresh_token:
                secrets_list.append(tokens.refresh_token)
        return redact_smtp_secrets(str(message or ""), extra_secrets=secrets_list)

    def _refresh_access_token(
        self,
        session: WorkspaceScopedSession,
        tokens: GmailTokenBundle,
        *,
        now: datetime,
    ) -> GmailTokenBundle:
        if not tokens.refresh_token:
            raise MailConfigurationError(
                "Gmail OAuth access token expired and no refresh_token is stored; reconnect Gmail."
            )
        if not self.config.client_id or not self.config.client_secret:
            raise MailConfigurationError(
                "Gmail OAuth client_id and client_secret are required to refresh tokens."
            )
        form = {
            "grant_type": "refresh_token",
            "refresh_token": tokens.refresh_token,
            "client_id": self.config.client_id,
            "client_secret": self.config.client_secret,
        }
        try:
            with httpx.Client(
                transport=self._http_transport,
                timeout=self.config.timeout_seconds,
                follow_redirects=False,
            ) as client:
                resp = client.post(
                    self.config.token_url,
                    data=form,
                    headers={"Accept": "application/json"},
                )
            if resp.status_code != 200:
                safe = self._redact(resp.text[:300], tokens=tokens)
                raise MailDeliveryError(
                    f"Gmail OAuth token refresh failed (HTTP {resp.status_code}): {safe}"
                )
            data = resp.json()
        except MailTransportError:
            raise
        except Exception as exc:
            raise MailDeliveryError(
                f"Gmail OAuth token refresh failed: {self._redact(str(exc), tokens=tokens)}"
            ) from None

        new_access = str((data or {}).get("access_token") or "").strip()
        if not new_access:
            raise MailDeliveryError("Gmail OAuth token refresh returned no access_token.")
        new_refresh = str((data or {}).get("refresh_token") or "").strip() or tokens.refresh_token
        expires_at = tokens.expires_at
        raw_exp = (data or {}).get("expires_in")
        if isinstance(raw_exp, (int, float)) and not isinstance(raw_exp, bool) and raw_exp > 0:
            expires_at = (_as_utc(now) + timedelta(seconds=int(raw_exp))).isoformat()

        updated = GmailTokenBundle(
            credential_id=tokens.credential_id,
            access_token=new_access,
            refresh_token=new_refresh,
            expires_at=expires_at,
            scope=str((data or {}).get("scope") or tokens.scope),
            account_email=tokens.account_email,
        )
        kr = self._resolve_key_ring()
        store_gmail_tokens(session, updated, key_ring=kr, now=now)
        return updated

    def _transmit_gmail(
        self,
        session: WorkspaceScopedSession,
        prepared_msg: EmailMessage,
        *,
        normalized_bcc: list[str],
        credential_id: str | None,
        now: datetime,
    ) -> GmailTokenBundle:
        kr = self._resolve_key_ring()
        tokens = load_gmail_tokens(session, key_ring=kr, credential_id=credential_id)
        if tokens is None:
            raise MailConfigurationError(
                f"No Gmail OAuth credentials configured for workspace {session.workspace_id!r}."
            )

        if not tokens.access_token or _token_is_expiring(tokens.expires_at, now=now):
            tokens = self._refresh_access_token(session, tokens, now=now)

        # Build the Gmail wire copy (including Bcc only on the wire so Gmail delivers Bcc
        # recipients and strips Bcc itself, while the archived .eml stays Bcc-stripped).
        wire_msg = BytesParser(policy=policy.default).parsebytes(prepared_msg.as_bytes())
        if normalized_bcc:
            wire_msg["Bcc"] = ", ".join(normalized_bcc)
        encoded_raw = base64.urlsafe_b64encode(wire_msg.as_bytes()).decode("ascii")

        def _post(access_tok: str) -> httpx.Response:
            with httpx.Client(
                transport=self._http_transport,
                timeout=self.config.timeout_seconds,
                follow_redirects=False,
            ) as client:
                return client.post(
                    self.config.send_url,
                    json={"raw": encoded_raw},
                    headers={
                        "Authorization": f"Bearer {access_tok}",
                        "Accept": "application/json",
                    },
                )

        try:
            resp = _post(tokens.access_token)
            if resp.status_code == 401 and tokens.refresh_token:
                # 401 happened before Gmail accepted the message; refresh once and retry.
                tokens = self._refresh_access_token(session, tokens, now=now)
                resp = _post(tokens.access_token)
            if not (200 <= resp.status_code < 300):
                safe = self._redact(resp.text[:300], tokens=tokens)
                raise MailDeliveryError(
                    f"Gmail API send failed (HTTP {resp.status_code}): {safe}"
                )
        except MailTransportError:
            raise
        except Exception as exc:
            raise MailDeliveryError(
                f"Gmail API send failed: {self._redact(str(exc), tokens=tokens)}"
            ) from None

        return tokens

    def send_message(
        self,
        session: WorkspaceScopedSession,
        msg: EmailMessage,
        *,
        bcc_addrs: Sequence[str] | str | None = None,
        credential_id: str | None = None,
        card_draft_id: str | None = None,
        scheduled_job_id: str | None = None,
        person_id: str | None = None,
        household_id: str | None = None,
        slug: str = "",
        template: str = "",
        is_test: bool = False,
        archive_blob_key: str | None = None,
        now: datetime | None = None,
        commit: bool = True,
    ) -> SentMessage:
        ref_now = _as_utc(now or utc_now())
        prepared_msg, envelope_from, _envelope_recipients, normalized_bcc = _prepare_outbound_message(
            msg,
            bcc_addrs=bcc_addrs,
        )
        tokens = self._transmit_gmail(
            session,
            prepared_msg,
            normalized_bcc=normalized_bcc,
            credential_id=credential_id,
            now=ref_now,
        )

        # Post-accept archive error isolation: Gmail accepted; never retry send.
        to_header = str(prepared_msg.get("To", ""))
        subject = str(prepared_msg.get("Subject", ""))
        chosen_key = archive_blob_key or _build_archive_blob_key(
            slug=slug,
            to_addr=to_header,
            is_test=is_test,
            now=ref_now,
        )
        if not chosen_key.lower().endswith(".eml"):
            chosen_key = f"{chosen_key}.eml"

        archived_key = ""
        archive_warning = ""
        try:
            archived_key = self.media_store.put_blob(
                session.workspace_id,
                chosen_key,
                prepared_msg.as_bytes(),
                content_type="message/rfc822",
            )
        except Exception as exc:
            archive_warning = self._redact(
                f"Sent, but archiving .eml failed: {exc}",
                tokens=tokens,
            )
            sys.stderr.write(f"[perennote] WARNING: {archive_warning}\n")

        sent_row = SentMessage(
            workspace_id=session.workspace_id,
            card_draft_id=card_draft_id,
            scheduled_job_id=scheduled_job_id,
            person_id=person_id,
            household_id=household_id,
            slug=slug,
            template=template,
            from_email=envelope_from,
            to_addr=to_header,
            bcc_json=json.dumps(normalized_bcc, ensure_ascii=False),
            subject=subject,
            is_test=bool(is_test),
            status="sent",
            eml_blob_key=archived_key,
            archive_warning=archive_warning,
            error="",
            sent_at=ref_now,
            created_at=ref_now,
            updated_at=ref_now,
        )
        session.add(sent_row)
        session.flush()
        if commit:
            session.commit()
        return sent_row

    def recover_stale_sending_jobs(
        self,
        session: WorkspaceScopedSession,
        *,
        now: datetime | None = None,
        commit: bool = True,
    ) -> list[ScheduledJob]:
        ref_now = _as_utc(now or utc_now())
        stmt = (
            select(ScheduledJob)
            .where(ScheduledJob.status == "sending")
            .order_by(ScheduledJob.send_at.asc(), ScheduledJob.id.asc())
        )
        sending_jobs = list(session.scalars(stmt).all())
        recovered: list[ScheduledJob] = []
        for job in sending_jobs:
            started_dt = _as_utc(job.sending_started_at or job.send_at)
            if ref_now - started_dt >= self.stale_sending_timeout:
                job.status = "stale_review_required"
                job.error = STALE_REVIEW_GUIDANCE
                job.updated_at = ref_now
                recovered.append(job)
        if recovered:
            session.flush()
            if commit:
                session.commit()
        return recovered

    def dispatch_due_scheduled(
        self,
        session: WorkspaceScopedSession,
        *,
        now: datetime | None = None,
        dry_run: bool = False,
        credential_id: str | None = None,
    ) -> list[ScheduledJob]:
        ref_now = _as_utc(now or utc_now())
        results: list[ScheduledJob] = []
        if not dry_run:
            results.extend(self.recover_stale_sending_jobs(session, now=ref_now, commit=True))

        due_jobs = list(
            session.scalars(
                select(ScheduledJob)
                .where(
                    ScheduledJob.status == "scheduled",
                    ScheduledJob.send_at <= ref_now,
                )
                .order_by(ScheduledJob.send_at.asc(), ScheduledJob.id.asc())
            ).all()
        )
        if dry_run or not due_jobs:
            return due_jobs if dry_run else results

        for job in due_jobs:
            if not job.eml_blob_key:
                job.status = "failed"
                job.error = "Scheduled .eml blob key is missing."
                job.updated_at = ref_now
                session.commit()
                results.append(job)
                continue
            try:
                raw_eml = self.media_store.get_blob(session.workspace_id, job.eml_blob_key)
            except Exception as exc:
                job.status = "failed"
                job.error = self._redact(f"Scheduled .eml blob could not be loaded: {exc}")
                job.updated_at = ref_now
                session.commit()
                results.append(job)
                continue

            job.status = "sending"
            job.sending_started_at = ref_now
            job.updated_at = ref_now
            session.commit()

            try:
                parsed_msg = BytesParser(policy=policy.default).parsebytes(raw_eml)
                try:
                    stored_bcc = json.loads(job.bcc_json or "[]")
                    if not isinstance(stored_bcc, list):
                        stored_bcc = []
                except json.JSONDecodeError:
                    stored_bcc = []
                prepared_msg, _env_from, _env_rcpts, _norm_bcc = _prepare_outbound_message(
                    parsed_msg,
                    bcc_addrs=stored_bcc,
                    refresh_date=ref_now,
                )
                sent_msg = self.send_message(
                    session,
                    prepared_msg,
                    bcc_addrs=stored_bcc,
                    credential_id=credential_id,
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
                redacted_err = self._redact(str(exc))
                job.status = "failed"
                job.error = redacted_err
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
                        error=redacted_err,
                        sent_at=fail_ts,
                        created_at=fail_ts,
                        updated_at=fail_ts,
                    )
                )
                session.commit()
                results.append(job)
                continue

            sent_ts = _as_utc(sent_msg.sent_at or utc_now())
            job.status = "sent"
            job.sent_at = sent_ts
            job.sent_eml_blob_key = sent_msg.eml_blob_key
            job.error = sent_msg.archive_warning
            job.updated_at = sent_ts
            if not job.is_test:
                if job.person_id:
                    person = session.scalars(
                        select(Person).where(Person.id == job.person_id)
                    ).first()
                    if person is not None and (
                        person.last_contacted_at is None or sent_ts > person.last_contacted_at
                    ):
                        person.last_contacted_at = sent_ts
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
            results.append(job)

        return results


class CompositeMailTransportAdapter(MailTransportAdapter):
    """Routes workspace email delivery to Gmail OAuth (``gmail.send``) or TLS-enforced SMTP."""

    def __init__(
        self,
        *,
        smtp_adapter: SMTPMailTransportAdapter,
        gmail_adapter: GmailOAuthMailTransportAdapter,
    ) -> None:
        self.smtp_adapter = smtp_adapter
        self.gmail_adapter = gmail_adapter

    def _select_adapter(
        self,
        session: WorkspaceScopedSession,
        *,
        credential_id: str | None = None,
    ) -> MailTransportAdapter:
        if credential_id:
            row = session.scalars(
                select(WorkspaceCredential).where(WorkspaceCredential.id == credential_id)
            ).first()
            if row is not None and row.purpose == GMAIL_OAUTH_CREDENTIAL_PURPOSE:
                return self.gmail_adapter
            if row is not None and row.purpose == self.smtp_adapter.credential_purpose:
                return self.smtp_adapter
        has_gmail = session.scalars(
            select(WorkspaceCredential.id)
            .where(WorkspaceCredential.purpose == GMAIL_OAUTH_CREDENTIAL_PURPOSE)
            .limit(1)
        ).first()
        if has_gmail is not None:
            return self.gmail_adapter
        return self.smtp_adapter

    def send_message(
        self,
        session: WorkspaceScopedSession,
        msg: EmailMessage,
        *,
        bcc_addrs: Sequence[str] | str | None = None,
        credential_id: str | None = None,
        card_draft_id: str | None = None,
        scheduled_job_id: str | None = None,
        person_id: str | None = None,
        household_id: str | None = None,
        slug: str = "",
        template: str = "",
        is_test: bool = False,
        archive_blob_key: str | None = None,
        now: datetime | None = None,
        commit: bool = True,
    ) -> SentMessage:
        adapter = self._select_adapter(session, credential_id=credential_id)
        return adapter.send_message(
            session,
            msg,
            bcc_addrs=bcc_addrs,
            credential_id=credential_id,
            card_draft_id=card_draft_id,
            scheduled_job_id=scheduled_job_id,
            person_id=person_id,
            household_id=household_id,
            slug=slug,
            template=template,
            is_test=is_test,
            archive_blob_key=archive_blob_key,
            now=now,
            commit=commit,
        )

    def recover_stale_sending_jobs(
        self,
        session: WorkspaceScopedSession,
        *,
        now: datetime | None = None,
        commit: bool = True,
    ) -> list[ScheduledJob]:
        return self.smtp_adapter.recover_stale_sending_jobs(session, now=now, commit=commit)

    def dispatch_due_scheduled(
        self,
        session: WorkspaceScopedSession,
        *,
        now: datetime | None = None,
        dry_run: bool = False,
        credential_id: str | None = None,
    ) -> list[ScheduledJob]:
        adapter = self._select_adapter(session, credential_id=credential_id)
        return adapter.dispatch_due_scheduled(
            session,
            now=now,
            dry_run=dry_run,
            credential_id=credential_id,
        )


def build_mail_transport_from_env(
    *,
    media_store: MediaStoreAdapter,
    key_ring: crypto_mod.KeyRing | None = None,
    key_ring_loader: Callable[[], crypto_mod.KeyRing] | None = None,
    mode: str | None = None,
    gmail_config: GmailOAuthConfig | None = None,
    gmail_http_transport: httpx.BaseTransport | None = None,
    smtp_resolver: Callable[..., list[Any]] | None = None,
    env: Mapping[str, str] | None = None,
) -> MailTransportAdapter:
    """Build a mode-aware composite mail transport (Gmail OAuth + SSRF-guarded hosted SMTP)."""
    effective_mode = resolve_perennote_mode(mode, env=env)
    smtp_adapter = SMTPMailTransportAdapter(
        media_store=media_store,
        key_ring=key_ring,
        key_ring_loader=key_ring_loader,
        mode=effective_mode or None,
        resolver=smtp_resolver,
        env=env,
    )
    gmail_adapter = GmailOAuthMailTransportAdapter(
        media_store=media_store,
        config=gmail_config if gmail_config is not None else GmailOAuthConfig.from_env(env),
        key_ring=key_ring,
        key_ring_loader=key_ring_loader,
        http_transport=gmail_http_transport,
    )
    return CompositeMailTransportAdapter(
        smtp_adapter=smtp_adapter,
        gmail_adapter=gmail_adapter,
    )
