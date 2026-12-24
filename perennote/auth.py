"""Authentication adapters, typed ``AuthContext``, and CSRF defense for Perennote.

Implements the ``AuthAdapter`` seam (keeping room for ``OIDCAuthAdapter`` in
hosted multi-tenant mode), fail-closed ``ReverseProxyAuthAdapter`` for solo
reverse-proxy deployments over restricted Unix domain sockets or shared-secret
loopback, an explicit opt-in loopback-only ``LocalDevAuthAdapter`` that never
trusts ``X-Forwarded-User``, and Cross-Site Request Forgery (CSRF) validation
for state-changing HTTP requests.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import stat
import threading
import time
from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlparse, urlsplit

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from fastapi import HTTPException, Request, Response
from sqlalchemy import Engine, delete, func, or_, select, text, update

from .db_session import (
    WorkspaceScopedSession,
    _apply_pg_workspace_context,
    open_system_session,
    open_workspace_session,
)
from .models import (
    Invite,
    RateLimitEvent,
    UserMembership,
    Workspace,
    WorkspaceRateLimit,
    new_id,
    utc_now,
)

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

SESSION_COOKIE_NAME = "perennote_session"
OIDC_PRELOGIN_COOKIE_NAME = "perennote_oidc_prelogin"
DEFAULT_OIDC_SCOPES = "openid email profile"
DEFAULT_SESSION_TTL_SECONDS = 86400
DEFAULT_PRELOGIN_TTL_SECONDS = 600
DEFAULT_OIDC_CLOCK_SKEW_SECONDS = 60
DEFAULT_OIDC_TIMEOUT_SECONDS = 15.0

RATE_LIMIT_CATEGORY_LLM = "llm_generation"
RATE_LIMIT_CATEGORY_MAIL = "outbound_mail"
DEFAULT_HOSTED_LLM_MAX_REQUESTS = 60
DEFAULT_HOSTED_LLM_WINDOW_SECONDS = 3600
DEFAULT_HOSTED_MAIL_MAX_REQUESTS = 100
DEFAULT_HOSTED_MAIL_WINDOW_SECONDS = 3600

_ALLOWED_OIDC_ALGS = frozenset(
    {"RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512"}
)
_SLUG_RE = re.compile(r"[^a-z0-9]+")


class AuthError(HTTPException):
    """Authentication or authorization refusal surfaced as HTTP 401 or 403."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(status_code=status_code, detail=detail)


class RateLimitExceededError(HTTPException):
    """Persistent per-workspace rate-cap refusal surfaced as HTTP 429 with ``Retry-After``."""

    def __init__(self, detail: str, *, retry_after: int) -> None:
        self.retry_after = max(1, int(retry_after))
        super().__init__(
            status_code=429,
            detail=detail,
            headers={"Retry-After": str(self.retry_after)},
        )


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


def require_workspace_owner(ctx: AuthContext, *, detail: str | None = None) -> None:
    """Enforce default-deny workspace ``owner`` authorization (HTTP 403 for ``member``)."""
    if ctx.role != "owner" and not ctx.is_instance_admin:
        raise AuthError(
            403,
            detail or "Workspace owner role is required for this action.",
        )


def require_instance_admin(ctx: AuthContext, *, detail: str | None = None) -> None:
    """Enforce default-deny instance ``admin`` authorization (HTTP 403 for non-admins)."""
    if not ctx.is_instance_admin:
        raise AuthError(
            403,
            detail or "Instance administrator privileges are required for this action.",
        )


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(encoded: str) -> bytes:
    if not isinstance(encoded, str) or not encoded:
        raise ValueError("Empty base64url segment.")
    padded = encoded + "=" * ((4 - len(encoded) % 4) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii"))


def _generate_pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = _b64url_encode(hashlib.sha256(verifier.encode("ascii")).digest())
    return verifier, challenge


def _validate_oidc_redirect_uri(redirect_uri: str, *, require_https: bool = False) -> str:
    cleaned = str(redirect_uri or "").strip()
    if not cleaned:
        raise AuthError(503, "OIDC redirect_uri is not configured.")
    if any(ord(ch) <= 32 or ord(ch) == 127 for ch in cleaned):
        raise AuthError(503, "OIDC redirect_uri contains invalid control or whitespace characters.")
    parsed = urlsplit(cleaned)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise AuthError(503, "OIDC redirect_uri must use http:// or https://.")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise AuthError(503, "OIDC redirect_uri must not embed credentials.")
    if not parsed.hostname:
        raise AuthError(503, "OIDC redirect_uri must contain a valid hostname.")
    if require_https and scheme != "https" and parsed.hostname.lower() not in ("localhost", "127.0.0.1", "::1"):
        raise AuthError(503, "OIDC redirect_uri must use https:// in hosted mode.")
    return cleaned


def sign_cookie_payload(payload: Mapping[str, Any], secret: str) -> str:
    """Serialize and HMAC-SHA256-sign a JSON cookie payload."""
    clean_secret = str(secret or "")
    if len(clean_secret) < 16:
        raise AuthError(503, "Session signing secret must be at least 16 characters.")
    raw_json = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    body = _b64url_encode(raw_json)
    sig = hmac.new(clean_secret.encode("utf-8"), body.encode("ascii"), hashlib.sha256).digest()
    return f"{body}.{_b64url_encode(sig)}"


def verify_cookie_payload(
    token: str,
    secret: str,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Verify an HMAC-SHA256 signed cookie token in constant time and check its ``exp`` claim."""
    clean_secret = str(secret or "")
    if len(clean_secret) < 16:
        raise AuthError(503, "Session signing secret is not configured.")
    raw = str(token or "").strip()
    if "." not in raw:
        raise AuthError(401, "Invalid signed cookie format.")
    parts = raw.split(".")
    if len(parts) != 2:
        raise AuthError(401, "Invalid signed cookie format.")
    body, sig_b64 = parts
    expected_sig = _b64url_encode(
        hmac.new(clean_secret.encode("utf-8"), body.encode("ascii"), hashlib.sha256).digest()
    )
    if not hmac.compare_digest(sig_b64.encode("ascii"), expected_sig.encode("ascii")):
        raise AuthError(401, "Invalid session or pre-login cookie signature.")
    try:
        decoded = json.loads(_b64url_decode(body).decode("utf-8"))
    except Exception as exc:
        raise AuthError(401, "Malformed signed cookie payload.") from exc
    if not isinstance(decoded, dict):
        raise AuthError(401, "Signed cookie payload must be a JSON object.")
    exp = decoded.get("exp")
    if not isinstance(exp, (int, float)) or isinstance(exp, bool):
        raise AuthError(401, "Signed cookie is missing a valid expiration claim.")
    ref_ts = _as_utc(now or utc_now()).timestamp()
    if ref_ts >= float(exp):
        raise AuthError(401, "Signed cookie has expired.")
    return decoded


def _jwk_int(value: Any, field: str) -> int:
    if not isinstance(value, str) or not value:
        raise AuthError(401, f"OIDC JWK is missing required field {field!r}.")
    try:
        return int.from_bytes(_b64url_decode(value), byteorder="big")
    except Exception as exc:
        raise AuthError(401, f"OIDC JWK field {field!r} is malformed.") from exc


def _verify_jws_signature(
    *,
    alg: str,
    signing_input: bytes,
    signature: bytes,
    jwk: Mapping[str, Any],
) -> None:
    kty = str(jwk.get("kty") or "").upper()
    hash_map: dict[str, Any] = {
        "256": hashes.SHA256(),
        "384": hashes.SHA384(),
        "512": hashes.SHA512(),
    }
    hash_alg = hash_map.get(alg[2:])
    if hash_alg is None:
        raise AuthError(401, f"Unsupported OIDC id_token signing algorithm {alg!r}.")

    try:
        if alg.startswith(("RS", "PS")):
            if kty != "RSA":
                raise AuthError(401, "OIDC JWK key type does not match RSA algorithm.")
            pub_key = rsa.RSAPublicNumbers(
                e=_jwk_int(jwk.get("e"), "e"),
                n=_jwk_int(jwk.get("n"), "n"),
            ).public_key()
            if alg.startswith("RS"):
                pad = padding.PKCS1v15()
            else:
                pad = padding.PSS(
                    mgf=padding.MGF1(hash_alg),
                    salt_length=hash_alg.digest_size,
                )
            pub_key.verify(signature, signing_input, pad, hash_alg)
            return

        if alg.startswith("ES"):
            if kty != "EC":
                raise AuthError(401, "OIDC JWK key type does not match EC algorithm.")
            crv = str(jwk.get("crv") or "")
            curve_map: dict[str, tuple[ec.EllipticCurve, int]] = {
                "P-256": (ec.SECP256R1(), 32),
                "P-384": (ec.SECP384R1(), 48),
                "P-521": (ec.SECP521R1(), 66),
            }
            curve_entry = curve_map.get(crv)
            if curve_entry is None:
                raise AuthError(401, f"Unsupported OIDC JWK EC curve {crv!r}.")
            curve, coord_size = curve_entry
            if len(signature) != coord_size * 2:
                raise AuthError(401, "Malformed ECDSA JWS signature length.")
            r_int = int.from_bytes(signature[:coord_size], byteorder="big")
            s_int = int.from_bytes(signature[coord_size:], byteorder="big")
            der_sig = encode_dss_signature(r_int, s_int)
            pub_key = ec.EllipticCurvePublicNumbers(
                x=_jwk_int(jwk.get("x"), "x"),
                y=_jwk_int(jwk.get("y"), "y"),
                curve=curve,
            ).public_key()
            pub_key.verify(der_sig, signing_input, ec.ECDSA(hash_alg))
            return
    except AuthError:
        raise
    except InvalidSignature as exc:
        raise AuthError(401, "OIDC id_token signature verification failed.") from exc
    except Exception as exc:
        raise AuthError(401, f"OIDC id_token cryptographic verification failed: {exc}") from exc

    raise AuthError(401, f"Unsupported OIDC id_token signing algorithm {alg!r}.")


def verify_oidc_id_token(
    id_token: str,
    *,
    jwks: Mapping[str, Any],
    issuer: str,
    client_id: str,
    expected_nonce: str,
    now: datetime | None = None,
    clock_skew_seconds: int = DEFAULT_OIDC_CLOCK_SKEW_SECONDS,
) -> dict[str, Any]:
    """Verify OIDC ``id_token`` JWKS signature, ``iss``, ``aud``, ``exp``, ``nonce``, and ``email_verified``."""
    raw = str(id_token or "").strip()
    parts = raw.split(".")
    if len(parts) != 3:
        raise AuthError(401, "OIDC id_token must be a 3-part JWS.")
    header_b64, payload_b64, sig_b64 = parts

    try:
        header = json.loads(_b64url_decode(header_b64).decode("utf-8"))
        claims = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
        signature = _b64url_decode(sig_b64)
    except Exception as exc:
        raise AuthError(401, "OIDC id_token encoding is malformed.") from exc

    if not isinstance(header, dict) or not isinstance(claims, dict):
        raise AuthError(401, "OIDC id_token header and claims must be JSON objects.")

    alg = str(header.get("alg") or "")
    if alg not in _ALLOWED_OIDC_ALGS:
        raise AuthError(401, f"Refused unsupported or insecure OIDC id_token algorithm {alg!r}.")

    keys = jwks.get("keys")
    if not isinstance(keys, list) or not keys:
        raise AuthError(401, "OIDC issuer JWKS contains no verification keys.")

    kid = header.get("kid")
    expected_kty = "EC" if alg.startswith("ES") else "RSA"
    candidates: list[Mapping[str, Any]] = []
    for entry in keys:
        if not isinstance(entry, Mapping):
            continue
        use = str(entry.get("use") or "sig")
        if use != "sig":
            continue
        if str(entry.get("kty") or "").upper() != expected_kty:
            continue
        if kid is not None:
            if entry.get("kid") == kid:
                candidates.append(entry)
        else:
            candidates.append(entry)

    if not candidates:
        raise AuthError(401, "No matching signing key found in OIDC issuer JWKS.")

    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    verified = False
    last_err: AuthError | None = None
    for jwk in candidates:
        try:
            _verify_jws_signature(
                alg=alg,
                signing_input=signing_input,
                signature=signature,
                jwk=jwk,
            )
            verified = True
            break
        except AuthError as exc:
            last_err = exc
    if not verified:
        raise last_err or AuthError(401, "OIDC id_token signature verification failed.")

    expected_iss = issuer.strip().rstrip("/")
    actual_iss = str(claims.get("iss") or "").strip().rstrip("/")
    if not expected_iss or actual_iss != expected_iss:
        raise AuthError(401, "OIDC id_token issuer (iss) does not match configured issuer.")

    aud = claims.get("aud")
    if isinstance(aud, str):
        if aud != client_id:
            raise AuthError(401, "OIDC id_token audience (aud) does not match client_id.")
    elif isinstance(aud, list):
        if client_id not in aud:
            raise AuthError(401, "OIDC id_token audience list does not include client_id.")
        azp = claims.get("azp")
        if (len(aud) > 1 or azp is not None) and azp != client_id:
            raise AuthError(401, "OIDC id_token authorized party (azp) does not match client_id.")
    else:
        raise AuthError(401, "OIDC id_token is missing a valid audience (aud) claim.")

    ref_ts = _as_utc(now or utc_now()).timestamp()
    skew = max(0, int(clock_skew_seconds))
    exp = claims.get("exp")
    if not isinstance(exp, (int, float)) or isinstance(exp, bool):
        raise AuthError(401, "OIDC id_token is missing a valid exp claim.")
    if ref_ts > float(exp) + skew:
        raise AuthError(401, "OIDC id_token has expired.")

    nbf = claims.get("nbf")
    if nbf is not None:
        if not isinstance(nbf, (int, float)) or isinstance(nbf, bool):
            raise AuthError(401, "OIDC id_token has an invalid nbf claim.")
        if ref_ts + skew < float(nbf):
            raise AuthError(401, "OIDC id_token is not yet valid (nbf).")

    token_nonce = claims.get("nonce")
    if not isinstance(token_nonce, str) or not expected_nonce:
        raise AuthError(401, "OIDC id_token is missing the expected nonce claim.")
    if not hmac.compare_digest(token_nonce.encode("utf-8"), expected_nonce.encode("utf-8")):
        raise AuthError(401, "OIDC id_token nonce mismatch.")

    sub = str(claims.get("sub") or "").strip()
    if not sub:
        raise AuthError(401, "OIDC id_token is missing a subject (sub) claim.")

    email = str(claims.get("email") or "").strip().lower()
    if not email or "@" not in email:
        raise AuthError(401, "OIDC id_token is missing a valid email claim.")
    if claims.get("email_verified") is not True:
        raise AuthError(403, "OIDC account email must be verified (email_verified == true).")

    return claims


def hash_invite_code(code: str) -> str:
    """Return the canonical SHA-256 hex digest for an invite code (never store plaintext)."""
    cleaned = str(code or "").strip()
    if not cleaned:
        raise ValueError("Invite code must be non-empty.")
    return hashlib.sha256(cleaned.encode("utf-8")).hexdigest()


def create_invite(
    engine: Engine,
    *,
    created_by_user_id: str,
    email: str = "",
    workspace_id: str | None = None,
    role: str = "owner",
    max_uses: int = 1,
    expires_at: datetime | None = None,
    note: str = "",
    code: str | None = None,
) -> tuple[Invite, str]:
    """Create a hosted invite row storing only ``code_hash`` and return ``(invite, plaintext_code)``."""
    clean_role = str(role or "owner").strip().lower()
    if clean_role not in ("owner", "member"):
        raise ValueError("Invite role must be 'owner' or 'member'.")
    if not isinstance(max_uses, int) or isinstance(max_uses, bool) or max_uses < 1:
        raise ValueError("Invite max_uses must be an integer >= 1.")
    clean_email = str(email or "").strip().lower()
    plaintext = (code or "").strip() or secrets.token_urlsafe(24)
    digest = hash_invite_code(plaintext)
    now = utc_now()
    exp_utc = _as_utc(expires_at) if expires_at is not None else None

    with open_system_session(engine, reason="create hosted invite") as session:
        if workspace_id is not None:
            ws = session.scalars(select(Workspace).where(Workspace.id == workspace_id)).first()
            if ws is None:
                raise AuthError(404, "Target workspace for invite was not found.")
        inv = Invite(
            id=new_id(),
            code_hash=digest,
            email=clean_email,
            workspace_id=workspace_id,
            role=clean_role,
            max_uses=max_uses,
            uses_count=0,
            expires_at=exp_utc,
            revoked_at=None,
            created_by_user_id=created_by_user_id.strip(),
            note=str(note or "").strip(),
            created_at=now,
            updated_at=now,
        )
        session.add(inv)
        session.commit()
        session.refresh(inv)
        return inv, plaintext


def _lookup_existing_membership(
    session: Any,
    *,
    user_id: str,
    email: str,
) -> tuple[str, str, str, str, bool, str] | None:
    """Resolve an existing membership by ``user_id`` or normalized ``email``.

    Uses the narrow PostgreSQL ``SECURITY DEFINER`` helper ``perennote_lookup_membership``
    when connected as a non-owner ``NOBYPASSRLS`` web role so RLS on ``user_memberships``
    stays strictly fail-closed while returning users can still log in.
    """
    row = session.scalars(
        select(UserMembership)
        .where(UserMembership.user_id == user_id)
        .order_by(UserMembership.created_at.asc(), UserMembership.id.asc())
        .limit(1)
    ).first()
    if row is None and email:
        row = session.scalars(
            select(UserMembership)
            .where(func.lower(UserMembership.email) == email.lower())
            .order_by(UserMembership.created_at.asc(), UserMembership.id.asc())
            .limit(1)
        ).first()
    if row is not None:
        return (
            row.workspace_id,
            row.user_id,
            row.email,
            row.role,
            bool(row.is_instance_admin),
            row.status,
        )

    conn = session.connection()
    if conn.dialect.name == "postgresql":
        try:
            with session.begin_nested():
                pg_row = conn.execute(
                    text(
                        "SELECT workspace_id, user_id, email, role, is_instance_admin, status "
                        "FROM perennote_lookup_membership(:uid, :email)"
                    ),
                    {"uid": user_id, "email": email},
                ).first()
            if pg_row is not None:
                return (
                    str(pg_row[0]),
                    str(pg_row[1]),
                    str(pg_row[2]),
                    str(pg_row[3]),
                    bool(pg_row[4]),
                    str(pg_row[5]),
                )
        except Exception:
            pass
    return None


def _unique_workspace_slug(session: Any, email: str, display_name: str) -> str:
    seed = (email.split("@", 1)[0] if "@" in email else display_name) or "workspace"
    base = _SLUG_RE.sub("-", seed.lower()).strip("-")[:48] or "workspace"
    candidate = base
    for _ in range(8):
        exists = session.scalars(
            select(Workspace.id).where(Workspace.slug == candidate).limit(1)
        ).first()
        if exists is None:
            return candidate
        candidate = f"{base}-{secrets.token_hex(3)}"
    return f"ws-{secrets.token_hex(6)}"


def redeem_invite_or_allowlist_and_provision(
    engine: Engine,
    *,
    user_id: str,
    email: str,
    display_name: str = "",
    invite_code: str | None = None,
    allowed_emails: frozenset[str] = frozenset(),
    admin_emails: frozenset[str] = frozenset(),
    now: datetime | None = None,
) -> AuthContext:
    """Resolve an existing hosted user or atomically redeem an invite/allowlist entry.

    Single-use and bounded-use invite redemption executes a single atomic SQL
    compare-and-set ``UPDATE invites SET uses_count = uses_count + 1 WHERE ...
    AND uses_count < max_uses`` asserting ``rowcount == 1`` inside the
    account-creation transaction so concurrent duplicate OIDC callbacks allow
    at most ``max_uses`` redemptions and leave zero partial rows on refusal.
    """
    clean_uid = str(user_id or "").strip()
    clean_email = str(email or "").strip().lower()
    clean_name = str(display_name or "").strip() or clean_email.split("@", 1)[0] or clean_uid
    if not clean_uid or not clean_email or "@" not in clean_email:
        raise AuthError(401, "Verified user_id and email are required.")

    ref_now = _as_utc(now or utc_now())
    clean_invite = str(invite_code or "").strip()

    with open_system_session(engine, reason="hosted oidc login and invite redemption") as session:
        conn = session.connection()
        if conn.dialect.name == "sqlite" and clean_invite:
            dbapi_conn = conn.connection.dbapi_connection
            if dbapi_conn is not None and not getattr(dbapi_conn, "in_transaction", False):
                conn.exec_driver_sql("BEGIN IMMEDIATE")

        existing = _lookup_existing_membership(session, user_id=clean_uid, email=clean_email)
        if existing is not None:
            ws_id, mem_uid, mem_email, mem_role, mem_admin, mem_status = existing
            if mem_status != "active":
                session.rollback()
                raise AuthError(403, "User membership is not active.")
            session.rollback()
            return AuthContext(
                workspace_id=ws_id,
                user_id=mem_uid,
                email=mem_email or clean_email,
                role=mem_role,
                is_instance_admin=bool(mem_admin or (clean_email in admin_emails)),
                auth_method="oidc",
            )

        target_workspace_id: str | None = None
        assigned_role = "owner"
        is_admin = clean_email in admin_emails

        if clean_invite:
            digest = hash_invite_code(clean_invite)
            res = session.execute(
                update(Invite)
                .where(
                    Invite.code_hash == digest,
                    Invite.revoked_at.is_(None),
                    or_(Invite.expires_at.is_(None), Invite.expires_at > ref_now),
                    Invite.uses_count < Invite.max_uses,
                )
                .values(
                    uses_count=Invite.uses_count + 1,
                    updated_at=ref_now,
                )
            )
            if res.rowcount != 1:
                session.rollback()
                raise AuthError(
                    403,
                    "Invite code is invalid, expired, revoked, or already redeemed.",
                )
            inv_row = session.scalars(select(Invite).where(Invite.code_hash == digest)).first()
            if inv_row is None:
                session.rollback()
                raise AuthError(403, "Invite code could not be loaded.")
            if inv_row.email and inv_row.email.strip().lower() != clean_email:
                session.rollback()
                raise AuthError(
                    403,
                    "Invite code is bound to a different email address.",
                )
            target_workspace_id = inv_row.workspace_id
            assigned_role = inv_row.role
        elif clean_email in allowed_emails or clean_email in admin_emails:
            target_workspace_id = None
            assigned_role = "owner"
        else:
            session.rollback()
            raise AuthError(
                403,
                "Registration is invite-only; your email is not allowlisted and no valid invite code was provided.",
            )

        if target_workspace_id is None:
            ws_id = new_id()
            slug = _unique_workspace_slug(session, clean_email, clean_name)
            ws = Workspace(
                id=ws_id,
                name=f"{clean_name}'s Workspace",
                slug=slug,
                from_name=clean_name,
                from_email=clean_email,
                created_at=ref_now,
                updated_at=ref_now,
            )
            session.add(ws)
            session.flush()
            target_workspace_id = ws.id
        else:
            ws = session.scalars(select(Workspace).where(Workspace.id == target_workspace_id)).first()
            if ws is None:
                session.rollback()
                raise AuthError(403, "Invite target workspace no longer exists.")

        # Bind app.workspace_id transaction-locally on PostgreSQL so INSERT into
        # user_memberships satisfies FORCE ROW LEVEL SECURITY under NOBYPASSRLS.
        _apply_pg_workspace_context(session.connection(), target_workspace_id)

        membership = UserMembership(
            id=new_id(),
            workspace_id=target_workspace_id,
            user_id=clean_uid,
            email=clean_email,
            display_name=clean_name,
            role=assigned_role,
            is_instance_admin=is_admin,
            status="active",
            created_at=ref_now,
            updated_at=ref_now,
        )
        session.add(membership)
        session.commit()
        return AuthContext(
            workspace_id=target_workspace_id,
            user_id=clean_uid,
            email=clean_email,
            role=assigned_role,
            is_instance_admin=is_admin,
            auth_method="oidc",
        )


@dataclass(frozen=True)
class OIDCConfig:
    """Operator configuration for generic OIDC / Google Sign-In in hosted multi-tenant mode."""

    issuer: str = ""
    client_id: str = ""
    client_secret: str = ""
    redirect_uri: str = ""
    authorization_endpoint: str = ""
    token_endpoint: str = ""
    jwks_uri: str = ""
    scopes: str = DEFAULT_OIDC_SCOPES
    session_secret: str = ""
    session_ttl_seconds: int = DEFAULT_SESSION_TTL_SECONDS
    prelogin_ttl_seconds: int = DEFAULT_PRELOGIN_TTL_SECONDS
    allowed_emails: frozenset[str] = frozenset()
    admin_emails: frozenset[str] = frozenset()
    cookie_secure: bool = True
    timeout_seconds: float = DEFAULT_OIDC_TIMEOUT_SECONDS
    clock_skew_seconds: int = DEFAULT_OIDC_CLOCK_SKEW_SECONDS

    @property
    def is_configured(self) -> bool:
        return bool(
            self.issuer.strip()
            and self.client_id.strip()
            and self.redirect_uri.strip()
            and len(self.session_secret) >= 16
        )

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "OIDCConfig":
        environ = os.environ if env is None else env

        def _csv_emails(key: str) -> frozenset[str]:
            raw = environ.get(key) or ""
            return frozenset(
                part.strip().lower() for part in raw.split(",") if part.strip()
            )

        def _int_env(key: str, default: int) -> int:
            raw = (environ.get(key) or "").strip()
            if not raw:
                return default
            try:
                val = int(raw)
                return val if val >= 60 else default
            except ValueError:
                return default

        raw_secure = (environ.get("PERENNOTE_COOKIE_SECURE") or "true").strip().lower()
        cookie_secure = raw_secure not in ("0", "false", "no")

        return cls(
            issuer=(environ.get("PERENNOTE_OIDC_ISSUER") or "").strip(),
            client_id=(environ.get("PERENNOTE_OIDC_CLIENT_ID") or "").strip(),
            client_secret=(environ.get("PERENNOTE_OIDC_CLIENT_SECRET") or "").strip(),
            redirect_uri=(environ.get("PERENNOTE_OIDC_REDIRECT_URI") or "").strip(),
            authorization_endpoint=(environ.get("PERENNOTE_OIDC_AUTH_URL") or "").strip(),
            token_endpoint=(environ.get("PERENNOTE_OIDC_TOKEN_URL") or "").strip(),
            jwks_uri=(environ.get("PERENNOTE_OIDC_JWKS_URL") or "").strip(),
            scopes=(environ.get("PERENNOTE_OIDC_SCOPES") or DEFAULT_OIDC_SCOPES).strip()
            or DEFAULT_OIDC_SCOPES,
            session_secret=(environ.get("PERENNOTE_SESSION_SECRET") or "").strip(),
            session_ttl_seconds=_int_env("PERENNOTE_SESSION_TTL_SECONDS", DEFAULT_SESSION_TTL_SECONDS),
            prelogin_ttl_seconds=_int_env("PERENNOTE_PRELOGIN_TTL_SECONDS", DEFAULT_PRELOGIN_TTL_SECONDS),
            allowed_emails=_csv_emails("PERENNOTE_ALLOWED_EMAILS"),
            admin_emails=_csv_emails("PERENNOTE_ADMIN_EMAILS"),
            cookie_secure=cookie_secure,
        )


class OIDCAuthAdapter(AuthAdapter):
    """Invite-only generic OIDC / Google Sign-In adapter for ``PERENNOTE_MODE=hosted``.

    Enforces PKCE ``S256``, >=256-bit cryptographic ``state`` and ``nonce`` bound to a
    short-TTL HTTP-only signed pre-login cookie invalidated on first use, JWKS ``id_token``
    verification with ``email_verified == true``, atomic compare-and-set invite redemption,
    HMAC-signed HTTP-only ``Secure`` ``SameSite=Lax`` session cookies, per-request active
    membership verification, and strict CSRF protection. Never trusts ``X-Forwarded-User``.
    """

    trust_forwarded_host: bool = True

    def __init__(
        self,
        engine: Engine,
        config: OIDCConfig,
        *,
        mode: str | None = None,
        http_transport: httpx.AsyncBaseTransport | None = None,
        jwks_override: Mapping[str, Any] | None = None,
        discovery_override: Mapping[str, Any] | None = None,
    ) -> None:
        self.engine = engine
        self.config = config
        self._mode = mode
        self._http_transport = http_transport
        self._jwks_override = dict(jwks_override) if jwks_override is not None else None
        self._discovery_override = (
            dict(discovery_override) if discovery_override is not None else None
        )
        self._discovery_cache: dict[str, Any] | None = None
        self._jwks_cache: tuple[float, dict[str, Any]] | None = None
        self._replay_lock = threading.Lock()
        self._consumed_states: dict[str, float] = {}

    def _effective_mode(self) -> str:
        return resolve_perennote_mode(self._mode)

    def _ensure_hosted_and_configured(self) -> None:
        if self._effective_mode() != "hosted":
            raise AuthError(403, "OIDCAuthAdapter is active only when PERENNOTE_MODE=hosted.")
        if not self.config.is_configured:
            raise AuthError(
                503,
                "Hosted OIDC authentication is not configured (require issuer, client_id, "
                "redirect_uri, and a >=16-char PERENNOTE_SESSION_SECRET).",
            )

    def _is_cookie_secure(self, request: Request) -> bool:
        if self.config.cookie_secure:
            return True
        return request.url.scheme == "https" or (
            (request.headers.get("x-forwarded-proto") or "").strip().lower() == "https"
        )

    def _mark_state_consumed(self, state: str, exp_ts: float, now_ts: float) -> None:
        with self._replay_lock:
            expired = [k for k, v in self._consumed_states.items() if v <= now_ts]
            for key in expired:
                self._consumed_states.pop(key, None)
            for existing in self._consumed_states:
                if hmac.compare_digest(existing.encode("utf-8"), state.encode("utf-8")):
                    raise AuthError(400, "OIDC state has already been consumed (replay refused).")
            self._consumed_states[state] = exp_ts

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=self._http_transport,
            timeout=self.config.timeout_seconds,
            follow_redirects=False,
        )

    async def _resolve_discovery(self) -> dict[str, Any]:
        if self._discovery_override is not None:
            return dict(self._discovery_override)
        if (
            self.config.authorization_endpoint
            and self.config.token_endpoint
            and self.config.jwks_uri
        ):
            return {
                "issuer": self.config.issuer,
                "authorization_endpoint": self.config.authorization_endpoint,
                "token_endpoint": self.config.token_endpoint,
                "jwks_uri": self.config.jwks_uri,
            }
        if self._discovery_cache is not None:
            return dict(self._discovery_cache)

        disc_url = f"{self.config.issuer.rstrip('/')}/.well-known/openid-configuration"
        try:
            async with self._client() as client:
                resp = await client.get(disc_url)
            if resp.status_code != 200:
                raise AuthError(502, f"OIDC discovery failed with HTTP {resp.status_code}.")
            data = resp.json()
        except AuthError:
            raise
        except Exception as exc:
            raise AuthError(502, f"OIDC discovery request failed: {exc}") from None

        if not isinstance(data, dict):
            raise AuthError(502, "OIDC discovery document must be a JSON object.")
        merged = {
            "issuer": str(data.get("issuer") or self.config.issuer),
            "authorization_endpoint": self.config.authorization_endpoint
            or str(data.get("authorization_endpoint") or ""),
            "token_endpoint": self.config.token_endpoint
            or str(data.get("token_endpoint") or ""),
            "jwks_uri": self.config.jwks_uri or str(data.get("jwks_uri") or ""),
        }
        self._discovery_cache = merged
        return dict(merged)

    async def _resolve_jwks(self, jwks_uri: str, *, force_refresh: bool = False) -> dict[str, Any]:
        if self._jwks_override is not None:
            return dict(self._jwks_override)
        now_m = time.monotonic()
        if not force_refresh and self._jwks_cache is not None:
            cached_at, cached_jwks = self._jwks_cache
            if now_m - cached_at < 300.0:
                return dict(cached_jwks)
        if not jwks_uri:
            raise AuthError(503, "OIDC jwks_uri is not configured.")
        try:
            async with self._client() as client:
                resp = await client.get(jwks_uri)
            if resp.status_code != 200:
                raise AuthError(502, f"OIDC JWKS fetch failed with HTTP {resp.status_code}.")
            data = resp.json()
        except AuthError:
            raise
        except Exception as exc:
            raise AuthError(502, f"OIDC JWKS fetch failed: {exc}") from None
        if not isinstance(data, dict) or not isinstance(data.get("keys"), list):
            raise AuthError(502, "OIDC JWKS payload is malformed.")
        self._jwks_cache = (now_m, data)
        return dict(data)

    async def start_login(
        self,
        request: Request,
        response: Response,
        *,
        invite_code: str | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Begin an OIDC PKCE login flow, attaching a short-TTL signed HTTP-only pre-login cookie."""
        self._ensure_hosted_and_configured()
        redirect_uri = _validate_oidc_redirect_uri(
            self.config.redirect_uri,
            require_https=self.config.cookie_secure,
        )
        disc = await self._resolve_discovery()
        auth_endpoint = str(disc.get("authorization_endpoint") or "").strip()
        if not auth_endpoint:
            raise AuthError(503, "OIDC authorization_endpoint is not configured.")

        state_token = secrets.token_urlsafe(32)  # >= 256 bits
        nonce_token = secrets.token_urlsafe(32)  # >= 256 bits
        code_verifier, code_challenge = _generate_pkce_pair()
        ref_now = _as_utc(now or utc_now())
        exp_ts = int((ref_now + timedelta(seconds=self.config.prelogin_ttl_seconds)).timestamp())

        prelogin_payload: dict[str, Any] = {
            "state": state_token,
            "nonce": nonce_token,
            "code_verifier": code_verifier,
            "redirect_uri": redirect_uri,
            "exp": exp_ts,
        }
        clean_invite = str(invite_code or "").strip()
        if clean_invite:
            prelogin_payload["invite_code"] = clean_invite

        signed_cookie = sign_cookie_payload(prelogin_payload, self.config.session_secret)
        response.set_cookie(
            key=OIDC_PRELOGIN_COOKIE_NAME,
            value=signed_cookie,
            max_age=self.config.prelogin_ttl_seconds,
            httponly=True,
            secure=self._is_cookie_secure(request),
            samesite="lax",
            path="/",
        )

        params = {
            "response_type": "code",
            "client_id": self.config.client_id,
            "redirect_uri": redirect_uri,
            "scope": self.config.scopes,
            "state": state_token,
            "nonce": nonce_token,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        }
        sep = "&" if "?" in auth_endpoint else "?"
        authorize_url = f"{auth_endpoint}{sep}{urlencode(params)}"
        return {
            "authorize_url": authorize_url,
            "state": state_token,
            "code_challenge_method": "S256",
            "expires_in_seconds": self.config.prelogin_ttl_seconds,
        }

    def issue_session_cookie(
        self,
        request: Request,
        response: Response,
        ctx: AuthContext,
        *,
        now: datetime | None = None,
    ) -> str:
        """Issue an HMAC-signed HTTP-only ``Secure`` ``SameSite=Lax`` session cookie + CSRF cookie."""
        ref_now = _as_utc(now or utc_now())
        exp_ts = int((ref_now + timedelta(seconds=self.config.session_ttl_seconds)).timestamp())
        payload = {
            "wid": ctx.workspace_id,
            "uid": ctx.user_id,
            "email": ctx.email,
            "iat": int(ref_now.timestamp()),
            "exp": exp_ts,
            "jti": secrets.token_urlsafe(16),
        }
        signed = sign_cookie_payload(payload, self.config.session_secret)
        secure = self._is_cookie_secure(request)
        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=signed,
            max_age=self.config.session_ttl_seconds,
            httponly=True,
            secure=secure,
            samesite="lax",
            path="/",
        )
        issue_csrf_cookie(response, secure=secure)
        return signed

    async def complete_callback(
        self,
        request: Request,
        response: Response,
        *,
        code: str,
        state: str,
        invite_code: str | None = None,
        error: str = "",
        error_description: str = "",
        now: datetime | None = None,
    ) -> AuthContext:
        """Complete OIDC callback: verify pre-login state/PKCE/replay, exchange code, verify JWKS ``id_token``, redeem invite."""
        self._ensure_hosted_and_configured()
        # Always clear pre-login cookie on callback so it is invalidated on first use.
        response.delete_cookie(key=OIDC_PRELOGIN_COOKIE_NAME, path="/")

        if error:
            raise AuthError(400, f"OIDC provider returned error: {error}.")
        clean_code = str(code or "").strip()
        clean_state = str(state or "").strip()
        if not clean_code or not clean_state:
            raise AuthError(400, "OIDC callback requires non-empty code and state parameters.")

        raw_prelogin = (request.cookies.get(OIDC_PRELOGIN_COOKIE_NAME) or "").strip()
        if not raw_prelogin:
            raise AuthError(400, "Missing OIDC pre-login verification cookie.")

        ref_now = _as_utc(now or utc_now())
        prelogin = verify_cookie_payload(raw_prelogin, self.config.session_secret, now=ref_now)
        expected_state = str(prelogin.get("state") or "")
        expected_nonce = str(prelogin.get("nonce") or "")
        code_verifier = str(prelogin.get("code_verifier") or "")
        expected_redirect = str(prelogin.get("redirect_uri") or "")

        if not expected_state or not hmac.compare_digest(
            clean_state.encode("utf-8"),
            expected_state.encode("utf-8"),
        ):
            raise AuthError(400, "OIDC callback state mismatch.")

        configured_redirect = _validate_oidc_redirect_uri(
            self.config.redirect_uri,
            require_https=self.config.cookie_secure,
        )
        if not hmac.compare_digest(
            expected_redirect.encode("utf-8"),
            configured_redirect.encode("utf-8"),
        ):
            raise AuthError(400, "OIDC pre-login redirect_uri does not match operator configuration.")

        if not code_verifier or not expected_nonce:
            raise AuthError(400, "OIDC pre-login cookie is missing PKCE verifier or nonce.")

        # Invalidate state single-use in memory so cookie replay is rejected even if resent.
        self._mark_state_consumed(expected_state, float(prelogin["exp"]), ref_now.timestamp())

        disc = await self._resolve_discovery()
        token_endpoint = str(disc.get("token_endpoint") or "").strip()
        jwks_uri = str(disc.get("jwks_uri") or "").strip()
        if not token_endpoint:
            raise AuthError(503, "OIDC token_endpoint is not configured.")

        form_data: dict[str, str] = {
            "grant_type": "authorization_code",
            "code": clean_code,
            "redirect_uri": configured_redirect,
            "client_id": self.config.client_id,
            "code_verifier": code_verifier,
        }
        if self.config.client_secret:
            form_data["client_secret"] = self.config.client_secret

        try:
            async with self._client() as client:
                token_resp = await client.post(
                    token_endpoint,
                    data=form_data,
                    headers={"Accept": "application/json"},
                )
            if token_resp.status_code != 200:
                raise AuthError(401, f"OIDC token exchange failed (HTTP {token_resp.status_code}).")
            token_data = token_resp.json()
        except AuthError:
            raise
        except Exception as exc:
            raise AuthError(502, f"OIDC token exchange failed: {exc}") from None

        id_token = str((token_data or {}).get("id_token") or "").strip()
        if not id_token:
            raise AuthError(401, "OIDC token response did not include an id_token.")

        jwks = await self._resolve_jwks(jwks_uri)
        try:
            claims = verify_oidc_id_token(
                id_token,
                jwks=jwks,
                issuer=str(disc.get("issuer") or self.config.issuer),
                client_id=self.config.client_id,
                expected_nonce=expected_nonce,
                now=ref_now,
                clock_skew_seconds=self.config.clock_skew_seconds,
            )
        except AuthError:
            # Retry once with a fresh JWKS fetch in case of key rotation.
            if self._jwks_override is None and jwks_uri:
                jwks = await self._resolve_jwks(jwks_uri, force_refresh=True)
                claims = verify_oidc_id_token(
                    id_token,
                    jwks=jwks,
                    issuer=str(disc.get("issuer") or self.config.issuer),
                    client_id=self.config.client_id,
                    expected_nonce=expected_nonce,
                    now=ref_now,
                    clock_skew_seconds=self.config.clock_skew_seconds,
                )
            else:
                raise

        effective_invite = str(prelogin.get("invite_code") or invite_code or "").strip() or None
        sub = str(claims["sub"]).strip()
        email = str(claims["email"]).strip().lower()
        display_name = str(claims.get("name") or "").strip()

        ctx = redeem_invite_or_allowlist_and_provision(
            self.engine,
            user_id=sub,
            email=email,
            display_name=display_name,
            invite_code=effective_invite,
            allowed_emails=self.config.allowed_emails,
            admin_emails=self.config.admin_emails,
            now=ref_now,
        )
        self.issue_session_cookie(request, response, ctx, now=ref_now)
        return ctx

    def logout(self, response: Response) -> None:
        """Clear hosted session and CSRF cookies."""
        response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
        response.delete_cookie(key=CSRF_COOKIE_NAME, path="/")
        response.delete_cookie(key=OIDC_PRELOGIN_COOKIE_NAME, path="/")

    def authenticate(self, request: Request) -> AuthContext:
        self._ensure_hosted_and_configured()
        raw_cookie = (request.cookies.get(SESSION_COOKIE_NAME) or "").strip()
        if not raw_cookie:
            raise AuthError(401, "Authentication required: missing hosted session cookie.")
        payload = verify_cookie_payload(raw_cookie, self.config.session_secret)
        workspace_id = str(payload.get("wid") or "").strip()
        user_id = str(payload.get("uid") or "").strip()
        if not workspace_id or not user_id:
            raise AuthError(401, "Hosted session cookie is missing workspace or user binding.")

        with open_workspace_session(self.engine, workspace_id) as session:
            membership = session.scalars(
                select(UserMembership).where(UserMembership.user_id == user_id)
            ).first()
            if membership is None:
                raise AuthError(401, "Workspace membership was not found for session user.")
            if membership.status != "active":
                raise AuthError(403, "Workspace membership is not active.")
            effective_email = (membership.email or str(payload.get("email") or "")).strip().lower()
            return AuthContext(
                workspace_id=membership.workspace_id,
                user_id=membership.user_id,
                email=membership.email or str(payload.get("email") or ""),
                role=membership.role,
                is_instance_admin=bool(
                    membership.is_instance_admin or (effective_email in self.config.admin_emails)
                ),
                auth_method="oidc",
            )


def resolve_default_rate_limits_from_env(
    env: Mapping[str, str] | None = None,
) -> dict[str, tuple[int, int]]:
    """Resolve hosted default ``(max_requests, window_seconds)`` per rate-limit category."""
    environ = os.environ if env is None else env

    def _parse_int(key: str, default: int, *, minimum: int = 0) -> int:
        raw = (environ.get(key) or "").strip()
        if not raw:
            return default
        try:
            val = int(raw)
            return val if val >= minimum else default
        except ValueError:
            return default

    return {
        RATE_LIMIT_CATEGORY_LLM: (
            _parse_int("PERENNOTE_RATE_LIMIT_LLM_MAX", DEFAULT_HOSTED_LLM_MAX_REQUESTS, minimum=0),
            _parse_int(
                "PERENNOTE_RATE_LIMIT_LLM_WINDOW_SECONDS",
                DEFAULT_HOSTED_LLM_WINDOW_SECONDS,
                minimum=1,
            ),
        ),
        RATE_LIMIT_CATEGORY_MAIL: (
            _parse_int(
                "PERENNOTE_RATE_LIMIT_MAIL_MAX",
                DEFAULT_HOSTED_MAIL_MAX_REQUESTS,
                minimum=0,
            ),
            _parse_int(
                "PERENNOTE_RATE_LIMIT_MAIL_WINDOW_SECONDS",
                DEFAULT_HOSTED_MAIL_WINDOW_SECONDS,
                minimum=1,
            ),
        ),
    }


def enforce_workspace_rate_limit(
    session: WorkspaceScopedSession,
    *,
    category: str,
    actor_user_id: str = "",
    default_max_requests: int | None = None,
    default_window_seconds: int = 3600,
    now: datetime | None = None,
) -> dict[str, int]:
    """Enforce a persistent DB-backed sliding-window per-workspace rate cap (HTTP 429 on exceed)."""
    clean_cat = str(category or "").strip()
    if clean_cat not in (RATE_LIMIT_CATEGORY_LLM, RATE_LIMIT_CATEGORY_MAIL):
        raise ValueError(f"Unsupported rate-limit category {category!r}.")

    policy_row = session.scalars(
        select(WorkspaceRateLimit).where(WorkspaceRateLimit.category == clean_cat)
    ).first()

    if policy_row is not None:
        max_requests = int(policy_row.max_requests)
        window_seconds = max(1, int(policy_row.window_seconds))
    elif default_max_requests is not None:
        max_requests = int(default_max_requests)
        window_seconds = max(1, int(default_window_seconds))
    else:
        return {"enforced": 0, "remaining": -1, "limit": -1, "window_seconds": 0}

    ref_now = _as_utc(now or utc_now())
    cutoff = ref_now - timedelta(seconds=window_seconds)

    session.execute(
        delete(RateLimitEvent).where(
            RateLimitEvent.category == clean_cat,
            RateLimitEvent.created_at < cutoff,
        )
    )

    active_events = list(
        session.scalars(
            select(RateLimitEvent)
            .where(
                RateLimitEvent.category == clean_cat,
                RateLimitEvent.created_at >= cutoff,
            )
            .order_by(RateLimitEvent.created_at.asc(), RateLimitEvent.id.asc())
        ).all()
    )

    if len(active_events) >= max_requests:
        if max_requests == 0 or not active_events:
            retry_after = window_seconds
        else:
            oldest = _as_utc(active_events[0].created_at)
            retry_after = max(1, int(math.ceil((oldest + timedelta(seconds=window_seconds) - ref_now).total_seconds())))
        raise RateLimitExceededError(
            f"Workspace rate limit exceeded for {clean_cat} ({max_requests} requests per {window_seconds}s).",
            retry_after=retry_after,
        )

    session.add(
        RateLimitEvent(
            id=new_id(),
            workspace_id=session.workspace_id,
            category=clean_cat,
            actor_user_id=str(actor_user_id or "").strip(),
            created_at=ref_now,
        )
    )
    session.flush()
    return {
        "enforced": 1,
        "limit": max_requests,
        "remaining": max(0, max_requests - len(active_events) - 1),
        "window_seconds": window_seconds,
    }


def build_llm_rate_cap_hook(
    *,
    default_max_requests: int = DEFAULT_HOSTED_LLM_MAX_REQUESTS,
    default_window_seconds: int = DEFAULT_HOSTED_LLM_WINDOW_SECONDS,
) -> Any:
    """Build a ``GenerationRateCapHook`` enforcing persistent DB-backed LLM generation caps."""

    def _hook(
        session: WorkspaceScopedSession,
        workspace_id: str,
        backend_id: str | None,
        request_snapshot: Mapping[str, Any],
    ) -> None:
        del workspace_id, backend_id
        enforce_workspace_rate_limit(
            session,
            category=RATE_LIMIT_CATEGORY_LLM,
            actor_user_id=str(request_snapshot.get("actor_user_id") or ""),
            default_max_requests=default_max_requests,
            default_window_seconds=default_window_seconds,
        )

    return _hook


def build_auth_adapter_from_env(
    engine: Engine,
    *,
    mode: str | None = None,
    env: Mapping[str, str] | None = None,
) -> AuthAdapter:
    """Build the configured ``AuthAdapter`` from environment variables, failing closed by default."""
    environ = os.environ if env is None else env
    effective_mode = resolve_perennote_mode(mode, env=environ)
    uds_path = (environ.get("PERENNOTE_UDS_PATH") or "").strip() or None
    proxy_secret = (environ.get("PERENNOTE_PROXY_SECRET") or "").strip() or None
    dev_auth = (environ.get("PERENNOTE_DEV_AUTH") or "").strip().lower() in ("1", "true", "yes")
    default_ws = (environ.get("PERENNOTE_DEFAULT_WORKSPACE_ID") or "").strip() or None

    if effective_mode == "hosted":
        return OIDCAuthAdapter(
            engine,
            OIDCConfig.from_env(environ),
            mode="hosted",
        )
    if effective_mode == "solo" and (uds_path or proxy_secret):
        return ReverseProxyAuthAdapter(
            engine,
            mode=effective_mode,
            uds_path=uds_path,
            proxy_secret=proxy_secret,
            default_workspace_id=default_ws,
        )
    if effective_mode == "solo" and dev_auth:
        return LocalDevAuthAdapter(
            engine,
            mode=effective_mode,
            user_id=(environ.get("PERENNOTE_DEV_USER") or "local-owner").strip() or "local-owner",
            email=(environ.get("PERENNOTE_DEV_EMAIL") or "owner@localhost").strip(),
            default_workspace_id=default_ws,
        )
    # Fail closed: unconfigured mode or missing trust boundary rejects all requests.
    return ReverseProxyAuthAdapter(
        engine,
        mode=effective_mode,
        uds_path=None,
        proxy_secret=None,
        default_workspace_id=default_ws,
    )
