"""Authentication adapters, typed ``AuthContext``, and CSRF defense for Perennote.

Implements the ``AuthAdapter`` seam (keeping room for ``OIDCAuthAdapter`` in
hosted multi-tenant mode), fail-closed ``ReverseProxyAuthAdapter`` for solo
reverse-proxy deployments over restricted Unix domain sockets or shared-secret
loopback, an explicit opt-in loopback-only ``LocalDevAuthAdapter`` that never
trusts ``X-Forwarded-User``, and Cross-Site Request Forgery (CSRF) validation
for state-changing HTTP requests.
"""

from __future__ import annotations

import hmac
import os
import secrets
import stat
from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from fastapi import HTTPException, Request, Response
from sqlalchemy import Engine, select

from .db_session import open_system_session
from .models import UserMembership, Workspace, utc_now

VALID_PERENNOTE_MODES = frozenset({"solo", "hosted"})
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "::ffff:127.0.0.1"})
SAFE_HTTP_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
STATE_CHANGING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

CSRF_COOKIE_NAME = "perennote_csrf"
CSRF_HEADER_NAME = "X-CSRF-Token"
CSRF_REQUESTED_WITH_HEADER = "X-Requested-With"
CSRF_REQUESTED_WITH_VALUE = "perennote-app"
DEFAULT_PROXY_SECRET_HEADER = "X-Perennote-Proxy-Secret"
DEFAULT_FORWARDED_USER_HEADER = "X-Forwarded-User"


class AuthError(HTTPException):
    """Authentication or authorization refusal surfaced as HTTP 401 or 403."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(status_code=status_code, detail=detail)


@dataclass(frozen=True)
class AuthContext:
    """Verified caller identity and tenant workspace binding."""

    workspace_id: str
    user_id: str
    email: str
    role: str
    is_instance_admin: bool
    auth_method: str = "reverse_proxy"


def resolve_perennote_mode(
    mode: str | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> str:
    """Resolve ``PERENNOTE_MODE`` without defaulting; unrecognized values return ``""``."""
    raw = mode if mode is not None else (os.environ if env is None else env).get("PERENNOTE_MODE", "")
    normalized = str(raw or "").strip().lower()
    if normalized in VALID_PERENNOTE_MODES:
        return normalized
    return ""


def validate_uds_directory(uds_path: Path | str) -> Path:
    """Verify the parent directory of a Unix domain socket forbids world access (``mode & 0o007 == 0``)."""
    resolved = Path(uds_path).expanduser()
    parent = resolved.parent
    try:
        st = os.stat(parent)
    except FileNotFoundError as exc:
        raise AuthError(
            403,
            "Unix domain socket directory does not exist; failing closed.",
        ) from exc
    except OSError as exc:
        raise AuthError(
            403,
            "Unix domain socket directory could not be inspected; failing closed.",
        ) from exc
    if not stat.S_ISDIR(st.st_mode):
        raise AuthError(403, "Unix domain socket parent path is not a directory.")
    if os.name == "posix":
        mode = stat.S_IMODE(st.st_mode)
        if mode & 0o007 != 0:
            raise AuthError(
                403,
                f"Unix domain socket directory has world permissions ({oct(mode)}); "
                "require mode & 0o007 == 0 (such as 0700 or 0750).",
            )
    return resolved


def _is_loopback_client(request: Request) -> bool:
    client = request.client
    if client is None or not client.host:
        return False
    return client.host.strip().lower() in LOOPBACK_HOSTS


def _is_uds_client(request: Request, uds_path: Path) -> bool:
    client = request.client
    if client is None:
        return True
    host = (client.host or "").strip()
    if host in ("", "unix", str(uds_path)):
        return True
    if host.startswith("/"):
        return True
    return False


def _normalize_host_header(raw_host: str) -> tuple[str, int | None]:
    """Parse a Host or X-Forwarded-Host header into ``(lowercase_hostname, optional_port)``.

    Reverse proxies (such as Apache ``mod_proxy``) append the authoritative host to the right
    of any client-supplied ``X-Forwarded-Host`` list, so the rightmost comma-separated entry
    is used and userinfo/path delimiters are rejected.
    """
    cleaned = raw_host.strip().split(",")[-1].strip()
    if not cleaned or any(ch in cleaned for ch in ("@", "/", "?", "#", " ", "\t", "\r", "\n")):
        return "", None
    parsed = urlparse(f"http://{cleaned}")
    hostname = (parsed.hostname or "").lower()
    try:
        port = parsed.port
    except ValueError:
        return "", None
    return hostname, port


def _same_origin_url(url_value: str, expected_host_header: str) -> bool:
    """Return True when ``url_value`` (Origin or Referer) matches ``expected_host_header``."""
    text = url_value.strip()
    if not text or text.lower() == "null":
        return False
    parsed = urlparse(text)
    if parsed.scheme not in ("http", "https"):
        return False
    url_host = (parsed.hostname or "").lower()
    if not url_host:
        return False
    try:
        url_port = parsed.port
    except ValueError:
        return False

    exp_host, exp_port = _normalize_host_header(expected_host_header)
    if not exp_host:
        return False
    if url_host != exp_host:
        return False

    def _effective_port(scheme: str, port: int | None) -> int:
        if port is not None:
            return port
        return 443 if scheme == "https" else 80

    if exp_port is not None:
        return _effective_port(parsed.scheme, url_port) == exp_port
    if url_port is not None:
        return url_port in (80, 443) and url_port == _effective_port(parsed.scheme, None)
    return True


def issue_csrf_cookie(response: Response, *, secure: bool = False) -> str:
    """Mint and attach a SameSite=Lax CSRF synchronizer cookie to ``response``."""
    token = secrets.token_urlsafe(32)
    response.set_cookie(
        key=CSRF_COOKIE_NAME,
        value=token,
        httponly=False,
        samesite="lax",
        secure=secure,
        path="/",
    )
    return token


def validate_csrf(request: Request, *, trust_forwarded_host: bool = False) -> None:
    """Enforce CSRF protection on state-changing HTTP requests (``POST``, ``PUT``, ``PATCH``, ``DELETE``)."""
    method = request.method.upper()
    if method in SAFE_HTTP_METHODS:
        return

    expected_host = ""
    if trust_forwarded_host:
        expected_host = (request.headers.get("x-forwarded-host") or "").strip()
    if not expected_host:
        expected_host = (request.headers.get("host") or "").strip()

    origin = request.headers.get("origin")
    referer = request.headers.get("referer")
    if origin is not None:
        if not _same_origin_url(origin, expected_host):
            raise AuthError(403, "Cross-origin or invalid Origin header rejected by CSRF policy.")
    elif referer is not None:
        if not _same_origin_url(referer, expected_host):
            raise AuthError(403, "Cross-origin or invalid Referer header rejected by CSRF policy.")

    csrf_header = (request.headers.get(CSRF_HEADER_NAME) or "").strip()
    csrf_cookie = (request.cookies.get(CSRF_COOKIE_NAME) or "").strip()
    requested_with = (request.headers.get(CSRF_REQUESTED_WITH_HEADER) or "").strip()

    if csrf_header:
        if not csrf_cookie:
            raise AuthError(403, "CSRF token header provided without matching CSRF cookie.")
        if not hmac.compare_digest(csrf_header.encode("utf-8"), csrf_cookie.encode("utf-8")):
            raise AuthError(403, "CSRF token header does not match CSRF cookie.")
        return

    if requested_with == CSRF_REQUESTED_WITH_VALUE:
        return

    raise AuthError(
        403,
        f"Missing CSRF protection: provide matching {CSRF_HEADER_NAME}/{CSRF_COOKIE_NAME} "
        f"or {CSRF_REQUESTED_WITH_HEADER}: {CSRF_REQUESTED_WITH_VALUE}.",
    )


def ensure_solo_workspace_and_membership(
    engine: Engine,
    *,
    user_id: str,
    email: str = "",
    default_workspace_id: str | None = None,
    default_workspace_name: str = "Personal",
    default_workspace_slug: str = "default",
) -> AuthContext:
    """Resolve or initialize the single solo workspace and caller membership via system session."""
    clean_user = user_id.strip()
    resolved_email = email.strip() or (clean_user if "@" in clean_user else "")
    now = utc_now()

    with open_system_session(engine, reason="solo auth workspace resolution") as session:
        workspace: Workspace | None = None
        if default_workspace_id:
            workspace = session.scalars(
                select(Workspace).where(Workspace.id == default_workspace_id)
            ).first()
        if workspace is None:
            workspace = session.scalars(
                select(Workspace).order_by(Workspace.created_at.asc(), Workspace.id.asc())
            ).first()
        if workspace is None:
            ws_kwargs: dict[str, object] = {
                "name": default_workspace_name,
                "slug": default_workspace_slug,
                "created_at": now,
                "updated_at": now,
            }
            if default_workspace_id:
                ws_kwargs["id"] = default_workspace_id
            workspace = Workspace(**ws_kwargs)  # type: ignore[arg-type]
            session.add(workspace)
            session.flush()

        membership = session.scalars(
            select(UserMembership).where(
                UserMembership.workspace_id == workspace.id,
                UserMembership.user_id == clean_user,
            )
        ).first()
        if membership is None:
            membership = UserMembership(
                workspace_id=workspace.id,
                user_id=clean_user,
                email=resolved_email,
                display_name=clean_user,
                role="owner",
                is_instance_admin=True,
                status="active",
                created_at=now,
                updated_at=now,
            )
            session.add(membership)
            session.flush()
        elif membership.status != "active":
            raise AuthError(403, "User membership is not active.")

        ctx = AuthContext(
            workspace_id=workspace.id,
            user_id=membership.user_id,
            email=membership.email or resolved_email,
            role=membership.role,
            is_instance_admin=bool(membership.is_instance_admin),
            auth_method="reverse_proxy",
        )
        session.commit()
        return ctx


class AuthAdapter(ABC):
    """Abstract authentication and CSRF boundary for Perennote HTTP requests."""

    trust_forwarded_host: bool = False

    @abstractmethod
    def authenticate(self, request: Request) -> AuthContext:
        """Authenticate ``request`` and return a verified ``AuthContext`` or raise ``AuthError``."""

    def validate_csrf(self, request: Request, _context: AuthContext | None = None) -> None:
        """Validate CSRF protection for state-changing requests."""
        validate_csrf(request, trust_forwarded_host=self.trust_forwarded_host)


class ReverseProxyAuthAdapter(AuthAdapter):
    """Fail-closed solo reverse-proxy adapter trusting ``X-Forwarded-User`` only over UDS or secret loopback."""

    trust_forwarded_host: bool = True

    def __init__(
        self,
        engine: Engine,
        *,
        mode: str | None = None,
        uds_path: Path | str | None = None,
        proxy_secret: str | None = None,
        proxy_secret_header: str = DEFAULT_PROXY_SECRET_HEADER,
        user_header: str = DEFAULT_FORWARDED_USER_HEADER,
        default_workspace_id: str | None = None,
        default_workspace_name: str = "Personal",
        default_workspace_slug: str = "default",
        allowed_users: Sequence[str] | None = None,
    ) -> None:
        self.engine = engine
        self._mode = mode
        self.uds_path = Path(uds_path).expanduser() if uds_path else None
        self.proxy_secret = (proxy_secret or "").strip()
        self.proxy_secret_header = proxy_secret_header
        self.user_header = user_header
        self.default_workspace_id = default_workspace_id
        self.default_workspace_name = default_workspace_name
        self.default_workspace_slug = default_workspace_slug
        self.allowed_users = (
            frozenset(u.strip().lower() for u in allowed_users if u and u.strip())
            if allowed_users is not None
            else None
        )

    def _effective_mode(self) -> str:
        return resolve_perennote_mode(self._mode)

    def _verify_trust_boundary(self, request: Request) -> None:
        uds_error: AuthError | None = None
        if self.uds_path is not None:
            if _is_uds_client(request, self.uds_path):
                validate_uds_directory(self.uds_path)
                return
            uds_error = AuthError(
                403,
                "Request did not arrive over the configured Unix domain socket.",
            )

        if self.proxy_secret:
            if not _is_loopback_client(request):
                raise AuthError(
                    403,
                    "Loopback reverse-proxy requests must originate from 127.0.0.1 or ::1.",
                )
            provided = (request.headers.get(self.proxy_secret_header) or "").strip()
            if not provided:
                raise AuthError(
                    403,
                    f"Missing required {self.proxy_secret_header} shared proxy secret header.",
                )
            if not hmac.compare_digest(
                provided.encode("utf-8"),
                self.proxy_secret.encode("utf-8"),
            ):
                raise AuthError(403, "Invalid shared proxy secret header.")
            return

        if uds_error is not None:
            raise uds_error
        raise AuthError(
            403,
            "ReverseProxyAuthAdapter requires a restricted Unix domain socket "
            "or a non-empty shared proxy secret on loopback.",
        )

    def authenticate(self, request: Request) -> AuthContext:
        if self._effective_mode() != "solo":
            raise AuthError(
                403,
                "ReverseProxyAuthAdapter is active only when PERENNOTE_MODE=solo.",
            )

        self._verify_trust_boundary(request)

        raw_user = request.headers.get(self.user_header)
        if raw_user is None:
            raise AuthError(401, f"Missing {self.user_header} header.")
        if "\r" in raw_user or "\n" in raw_user or "\x00" in raw_user:
            raise AuthError(401, f"Invalid control characters in {self.user_header} header.")
        user = raw_user.strip()
        if not user or user.lower() == "(null)":
            raise AuthError(
                401,
                f"Rejected empty or literal (null) {self.user_header} header.",
            )
        if self.allowed_users is not None and user.lower() not in self.allowed_users:
            raise AuthError(403, "Authenticated proxy user is not allowlisted.")

        return ensure_solo_workspace_and_membership(
            self.engine,
            user_id=user,
            default_workspace_id=self.default_workspace_id,
            default_workspace_name=self.default_workspace_name,
            default_workspace_slug=self.default_workspace_slug,
        )


class LocalDevAuthAdapter(AuthAdapter):
    """Explicit opt-in loopback-only solo dev adapter that never trusts ``X-Forwarded-User``."""

    trust_forwarded_host: bool = False

    def __init__(
        self,
        engine: Engine,
        *,
        mode: str | None = None,
        user_id: str = "local-owner",
        email: str = "owner@localhost",
        default_workspace_id: str | None = None,
        default_workspace_name: str = "Personal",
        default_workspace_slug: str = "default",
    ) -> None:
        self.engine = engine
        self._mode = mode
        self.user_id = user_id.strip() or "local-owner"
        self.email = email.strip()
        self.default_workspace_id = default_workspace_id
        self.default_workspace_name = default_workspace_name
        self.default_workspace_slug = default_workspace_slug

    def authenticate(self, request: Request) -> AuthContext:
        if resolve_perennote_mode(self._mode) != "solo":
            raise AuthError(
                403,
                "LocalDevAuthAdapter is active only when PERENNOTE_MODE=solo.",
            )
        if not _is_loopback_client(request):
            raise AuthError(
                403,
                "LocalDevAuthAdapter accepts loopback (127.0.0.1 / ::1) requests only.",
            )
        ctx = ensure_solo_workspace_and_membership(
            self.engine,
            user_id=self.user_id,
            email=self.email,
            default_workspace_id=self.default_workspace_id,
            default_workspace_name=self.default_workspace_name,
            default_workspace_slug=self.default_workspace_slug,
        )
        return AuthContext(
            workspace_id=ctx.workspace_id,
            user_id=ctx.user_id,
            email=ctx.email,
            role=ctx.role,
            is_instance_admin=ctx.is_instance_admin,
            auth_method="local_dev",
        )


def build_auth_adapter_from_env(
    engine: Engine,
    *,
    env: Mapping[str, str] | None = None,
) -> AuthAdapter:
    """Build the configured ``AuthAdapter`` from environment variables, failing closed by default."""
    environ = os.environ if env is None else env
    mode = resolve_perennote_mode(env=environ)
    uds_path = (environ.get("PERENNOTE_UDS_PATH") or "").strip() or None
    proxy_secret = (environ.get("PERENNOTE_PROXY_SECRET") or "").strip() or None
    dev_auth = (environ.get("PERENNOTE_DEV_AUTH") or "").strip().lower() in ("1", "true", "yes")
    default_ws = (environ.get("PERENNOTE_DEFAULT_WORKSPACE_ID") or "").strip() or None

    if mode == "solo" and (uds_path or proxy_secret):
        return ReverseProxyAuthAdapter(
            engine,
            mode=mode,
            uds_path=uds_path,
            proxy_secret=proxy_secret,
            default_workspace_id=default_ws,
        )
    if mode == "solo" and dev_auth:
        return LocalDevAuthAdapter(
            engine,
            mode=mode,
            user_id=(environ.get("PERENNOTE_DEV_USER") or "local-owner").strip() or "local-owner",
            email=(environ.get("PERENNOTE_DEV_EMAIL") or "owner@localhost").strip(),
            default_workspace_id=default_ws,
        )
    # Fail closed: unconfigured mode or missing trust boundary rejects all requests.
    return ReverseProxyAuthAdapter(
        engine,
        mode=mode,
        uds_path=None,
        proxy_secret=None,
        default_workspace_id=default_ws,
    )
