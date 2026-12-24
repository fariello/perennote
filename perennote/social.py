"""Pluggable social publishing adapters, LinkedIn OAuth 2.0 (w_member_social), and Share Assist.

Defines the ``SocialPublisherAdapter`` interface (keeping future v1.1+ Bluesky,
Mastodon, and managed Facebook Pages adapters decoupled from core schema),
implements ``LinkedInPublisher`` with cryptographic ``state`` and PKCE (``S256``)
replay protection, canonical AEAD AAD-encrypted token storage in
``workspace_credentials``, official LinkedIn REST image upload + post creation
over ``httpx``, redacted failure recording, Share Assist caption tailoring with
strict ``https:``/``http:`` profile URL validation, and ``interaction_participants``
timeline logging.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import threading
from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlencode, urlsplit

import httpx
from sqlalchemy import select

from . import card_renderer
from . import crypto as crypto_mod
from .db_session import WorkspaceScopedSession
from .jobs import redact_job_error, resolve_target_person_ids
from .models import (
    CardDraft,
    Interaction,
    InteractionParticipant,
    MediaAsset,
    Person,
    PersonChannel,
    SocialPost,
    WorkspaceCredential,
    new_id,
    utc_now,
)

LINKEDIN_PROVIDER_ID = "linkedin"
LINKEDIN_CREDENTIAL_PURPOSE = "linkedin_oauth"
LINKEDIN_AUTHORIZE_URL = "https://www.linkedin.com/oauth/v2/authorization"
LINKEDIN_TOKEN_URL = "https://www.linkedin.com/oauth/v2/accessToken"
LINKEDIN_USERINFO_URL = "https://api.linkedin.com/v2/userinfo"
LINKEDIN_IMAGES_INIT_URL = "https://api.linkedin.com/rest/images?action=initializeUpload"
LINKEDIN_POSTS_URL = "https://api.linkedin.com/rest/posts"
DEFAULT_LINKEDIN_SCOPE = "openid profile w_member_social"
DEFAULT_LINKEDIN_API_VERSION = "202501"
DEFAULT_OAUTH_STATE_TTL_SECONDS = 600
DEFAULT_HTTP_TIMEOUT_SECONDS = 20.0

VALID_LINKEDIN_VISIBILITIES: dict[str, str] = {
    "connections": "CONNECTIONS",
    "public": "PUBLIC",
}
VALID_SHARE_ASSIST_PLATFORMS: tuple[str, ...] = (
    "facebook_personal",
    "linkedin_dm",
    "sms",
    "whatsapp",
)

SHARE_ASSIST_HONEST_LIMITS_NOTICE = (
    "Share Assist prepares copy-ready captions and rendered PNG cards for personal "
    "Facebook timelines, LinkedIn Direct Messages, SMS, and WhatsApp without unofficial "
    "browser scraping or automation. After you share manually, click 'Log as shared' to "
    "record the touchpoint in your timeline."
)


class SocialError(RuntimeError):
    """Base error for social publishing and OAuth operations."""

    def __init__(self, message: str, *, status_code: int = 500) -> None:
        super().__init__(message)
        self.status_code = status_code


class SocialConfigError(SocialError):
    """Raised when required OAuth or adapter configuration is missing or invalid."""

    def __init__(self, message: str, *, status_code: int = 422) -> None:
        super().__init__(message, status_code=status_code)


class OAuthStateError(SocialError):
    """Raised when OAuth ``state``, PKCE, or ``redirect_uri`` validation fails."""

    def __init__(self, message: str, *, status_code: int = 400) -> None:
        super().__init__(message, status_code=status_code)


class SocialPublishError(SocialError):
    """Raised when an upstream social API call fails; messages are always redacted."""

    def __init__(self, message: str, *, status_code: int = 502) -> None:
        super().__init__(message, status_code=status_code)


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def redact_social_error(text: str, *, secrets_to_scrub: Sequence[str] = ()) -> str:
    """Redact OAuth access/refresh tokens, client secrets, and Authorization headers."""
    extra = [s for s in secrets_to_scrub if isinstance(s, str) and len(s) >= 4]
    return redact_job_error(str(text or ""), extra_secrets=extra)


def generate_pkce_pair() -> tuple[str, str]:
    """Generate RFC 7636 PKCE ``(code_verifier, code_challenge)`` using ``S256``."""
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def validate_configured_redirect_uri(
    redirect_uri: str | None,
    *,
    expected_redirect_uri: str,
) -> str:
    """Validate an OAuth redirect URI against the operator-configured allowlist value."""
    expected = (expected_redirect_uri or "").strip()
    if not expected:
        raise SocialConfigError("LinkedIn OAuth redirect_uri is not configured.")
    try:
        card_renderer.validate_safe_url(expected, field_name="redirect_uri")
    except card_renderer.UnsafeUrlError as exc:
        raise SocialConfigError(f"Configured LinkedIn redirect_uri is invalid: {exc}") from exc
    parsed_expected = urlsplit(expected)
    if parsed_expected.scheme.lower() not in ("http", "https"):
        raise SocialConfigError("Configured LinkedIn redirect_uri must use http:// or https://.")

    provided = (redirect_uri or expected).strip()
    if not hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
        raise OAuthStateError(
            "OAuth redirect_uri does not match the operator-configured callback URL.",
            status_code=400,
        )
    return expected


@dataclass(frozen=True)
class PendingOAuthState:
    """Single-use OAuth ``state`` and PKCE record bound to ``(workspace_id, user_id)``."""

    state: str
    workspace_id: str
    user_id: str
    provider_id: str
    code_verifier: str
    code_challenge: str
    redirect_uri: str
    created_at: datetime
    expires_at: datetime


class OAuthStateStore:
    """Thread-safe single-use OAuth ``state`` + PKCE store with 10-minute TTL and constant-time checks."""

    def __init__(self, *, ttl_seconds: int = DEFAULT_OAUTH_STATE_TTL_SECONDS) -> None:
        self.ttl_seconds = max(1, int(ttl_seconds))
        self._lock = threading.Lock()
        self._entries: dict[str, PendingOAuthState] = {}

    def _prune_expired(self, now: datetime) -> None:
        expired_keys = [
            key for key, item in self._entries.items() if _as_utc(item.expires_at) <= now
        ]
        for key in expired_keys:
            self._entries.pop(key, None)

    def issue(
        self,
        *,
        workspace_id: str,
        user_id: str,
        provider_id: str,
        redirect_uri: str,
        now: datetime | None = None,
    ) -> PendingOAuthState:
        """Mint a >=256-bit cryptographic ``state`` and PKCE ``S256`` challenge bound to the caller."""
        issued_at = _as_utc(now or utc_now())
        state_token = secrets.token_urlsafe(32)  # 256 bits of cryptographic entropy
        verifier, challenge = generate_pkce_pair()
        record = PendingOAuthState(
            state=state_token,
            workspace_id=workspace_id,
            user_id=user_id,
            provider_id=provider_id,
            code_verifier=verifier,
            code_challenge=challenge,
            redirect_uri=redirect_uri,
            created_at=issued_at,
            expires_at=issued_at + timedelta(seconds=self.ttl_seconds),
        )
        with self._lock:
            self._prune_expired(issued_at)
            self._entries[state_token] = record
        return record

    def consume(
        self,
        *,
        state: str,
        workspace_id: str,
        user_id: str,
        provider_id: str,
        redirect_uri: str | None = None,
        now: datetime | None = None,
    ) -> PendingOAuthState:
        """Validate ``state`` in constant time, enforce workspace/user binding and TTL, and invalidate."""
        candidate = str(state or "").strip()
        if not candidate:
            raise OAuthStateError("Missing OAuth state parameter.", status_code=400)

        check_now = _as_utc(now or utc_now())
        with self._lock:
            matched_key: str | None = None
            matched_record: PendingOAuthState | None = None
            # Scan all active entries with constant-time comparison to avoid timing leaks.
            cand_bytes = candidate.encode("utf-8")
            for key, record in list(self._entries.items()):
                if hmac.compare_digest(key.encode("utf-8"), cand_bytes):
                    matched_key = key
                    matched_record = record

            if matched_key is None or matched_record is None:
                raise OAuthStateError(
                    "Invalid or already consumed OAuth state parameter.",
                    status_code=400,
                )

            if _as_utc(matched_record.expires_at) <= check_now:
                self._entries.pop(matched_key, None)
                raise OAuthStateError("OAuth state parameter has expired.", status_code=400)

            if not hmac.compare_digest(
                matched_record.workspace_id.encode("utf-8"),
                workspace_id.encode("utf-8"),
            ) or not hmac.compare_digest(
                matched_record.user_id.encode("utf-8"),
                user_id.encode("utf-8"),
            ):
                raise OAuthStateError(
                    "OAuth callback state does not belong to the active workspace or user.",
                    status_code=403,
                )

            if matched_record.provider_id != provider_id:
                raise OAuthStateError(
                    "OAuth state provider mismatch.",
                    status_code=400,
                )

            if redirect_uri is not None and not hmac.compare_digest(
                matched_record.redirect_uri.encode("utf-8"),
                redirect_uri.strip().encode("utf-8"),
            ):
                raise OAuthStateError(
                    "OAuth callback redirect_uri does not match the authorization request.",
                    status_code=400,
                )

            # Single-use invalidation: remove immediately on successful validation.
            self._entries.pop(matched_key, None)
            return matched_record


@dataclass(frozen=True)
class OAuthTokenBundle:
    """Decrypted OAuth token bundle passed between credential storage and publisher adapters."""

    access_token: str
    refresh_token: str = ""
    expires_at: str | None = None
    refresh_token_expires_at: str | None = None
    scope: str = DEFAULT_LINKEDIN_SCOPE
    member_urn: str = ""
    member_name: str = ""

    def __repr__(self) -> str:
        return (
            f"OAuthTokenBundle(member_urn={self.member_urn!r}, "
            f"scope={self.scope!r}, has_refresh_token={bool(self.refresh_token)})"
        )


@dataclass(frozen=True)
class SocialPublishResult:
    """Normalized result returned by ``SocialPublisherAdapter.publish_post``."""

    provider_id: str
    external_post_id: str
    external_url: str = ""
    image_urn: str = ""
    raw_status: str = "published"


class SocialPublisherAdapter(ABC):
    """Pluggable social publishing contract (v1.0 LinkedIn; v1.1+ Bluesky/Mastodon/Pages)."""

    provider_id: str = ""

    @abstractmethod
    def build_authorize_url(
        self,
        *,
        state: str,
        code_challenge: str,
        redirect_uri: str,
        scope: str | None = None,
    ) -> str:
        """Return the official OAuth 2.0 authorization URL with ``state`` and PKCE ``S256``."""

    @abstractmethod
    async def exchange_code(
        self,
        *,
        code: str,
        code_verifier: str,
        redirect_uri: str,
    ) -> OAuthTokenBundle:
        """Exchange an authorization code and PKCE verifier for OAuth tokens and account URN."""

    @abstractmethod
    async def publish_post(
        self,
        *,
        token: OAuthTokenBundle,
        caption: str,
        image_bytes: bytes | None = None,
        visibility: str = "connections",
        alt_text: str = "",
    ) -> SocialPublishResult:
        """Upload optional PNG image and publish a post via the provider's official API."""

    @abstractmethod
    async def disconnect(self, *, token: OAuthTokenBundle | None = None) -> None:
        """Perform any provider-side cleanup during disconnect (credential deletion occurs in DB)."""


class SocialAdapterRegistry:
    """Extensible registry mapping ``provider_id`` values to ``SocialPublisherAdapter`` instances."""

    def __init__(self) -> None:
        self._adapters: dict[str, SocialPublisherAdapter] = {}

    def register(self, adapter: SocialPublisherAdapter) -> None:
        key = str(adapter.provider_id or "").strip().lower()
        if not key:
            raise ValueError("SocialPublisherAdapter.provider_id must be non-empty.")
        self._adapters[key] = adapter

    def get(self, provider_id: str) -> SocialPublisherAdapter | None:
        return self._adapters.get(str(provider_id or "").strip().lower())

    def list_providers(self) -> list[str]:
        return sorted(self._adapters.keys())


@dataclass(frozen=True)
class LinkedInOAuthConfig:
    """Operator configuration for official LinkedIn OAuth 2.0 (``w_member_social``)."""

    client_id: str = ""
    client_secret: str = ""
    redirect_uri: str = ""
    scope: str = DEFAULT_LINKEDIN_SCOPE
    api_version: str = DEFAULT_LINKEDIN_API_VERSION
    authorize_url: str = LINKEDIN_AUTHORIZE_URL
    token_url: str = LINKEDIN_TOKEN_URL
    userinfo_url: str = LINKEDIN_USERINFO_URL
    images_init_url: str = LINKEDIN_IMAGES_INIT_URL
    posts_url: str = LINKEDIN_POSTS_URL
    timeout_seconds: float = DEFAULT_HTTP_TIMEOUT_SECONDS

    @property
    def is_configured(self) -> bool:
        return bool(
            self.client_id.strip()
            and self.client_secret.strip()
            and self.redirect_uri.strip()
        )

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "LinkedInOAuthConfig":
        environ = os.environ if env is None else env
        return cls(
            client_id=(environ.get("PERENNOTE_LINKEDIN_CLIENT_ID") or "").strip(),
            client_secret=(environ.get("PERENNOTE_LINKEDIN_CLIENT_SECRET") or "").strip(),
            redirect_uri=(environ.get("PERENNOTE_LINKEDIN_REDIRECT_URI") or "").strip(),
            scope=(environ.get("PERENNOTE_LINKEDIN_SCOPE") or DEFAULT_LINKEDIN_SCOPE).strip()
            or DEFAULT_LINKEDIN_SCOPE,
            api_version=(
                environ.get("PERENNOTE_LINKEDIN_API_VERSION") or DEFAULT_LINKEDIN_API_VERSION
            ).strip()
            or DEFAULT_LINKEDIN_API_VERSION,
        )

    def __repr__(self) -> str:
        return (
            f"LinkedInOAuthConfig(configured={self.is_configured}, "
            f"redirect_uri={self.redirect_uri!r}, scope={self.scope!r})"
        )


def normalize_linkedin_visibility(visibility: str | None) -> tuple[str, str]:
    """Validate and return ``(canonical_lower, linkedin_api_enum)`` visibility."""
    clean = str(visibility or "connections").strip().lower()
    api_enum = VALID_LINKEDIN_VISIBILITIES.get(clean)
    if api_enum is None:
        allowed = ", ".join(sorted(VALID_LINKEDIN_VISIBILITIES.keys()))
        raise ValueError(f"Invalid LinkedIn visibility {visibility!r}; expected one of: {allowed}.")
    return clean, api_enum


class LinkedInPublisher(SocialPublisherAdapter):
    """Official LinkedIn OAuth 2.0 (``w_member_social``) publisher over ``httpx``."""

    provider_id = LINKEDIN_PROVIDER_ID

    def __init__(
        self,
        config: LinkedInOAuthConfig | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.config = config if config is not None else LinkedInOAuthConfig.from_env()
        self._transport = transport

    def _require_configured(self) -> None:
        if not self.config.is_configured:
            raise SocialConfigError(
                "LinkedIn OAuth is not configured (set PERENNOTE_LINKEDIN_CLIENT_ID, "
                "PERENNOTE_LINKEDIN_CLIENT_SECRET, and PERENNOTE_LINKEDIN_REDIRECT_URI).",
                status_code=503,
            )

    def _build_client(self, *, timeout_seconds: float | None = None) -> httpx.AsyncClient:
        timeout = max(1.0, float(timeout_seconds or self.config.timeout_seconds))
        kwargs: dict[str, Any] = {
            "timeout": httpx.Timeout(timeout),
            "follow_redirects": False,
        }
        if self._transport is not None:
            kwargs["transport"] = self._transport
        return httpx.AsyncClient(**kwargs)

    def build_authorize_url(
        self,
        *,
        state: str,
        code_challenge: str,
        redirect_uri: str,
        scope: str | None = None,
    ) -> str:
        self._require_configured()
        valid_redirect = validate_configured_redirect_uri(
            redirect_uri,
            expected_redirect_uri=self.config.redirect_uri,
        )
        effective_scope = (scope or self.config.scope or DEFAULT_LINKEDIN_SCOPE).strip()
        if "w_member_social" not in effective_scope.split():
            effective_scope = f"{effective_scope} w_member_social".strip()
        params = {
            "response_type": "code",
            "client_id": self.config.client_id,
            "redirect_uri": valid_redirect,
            "state": state,
            "scope": effective_scope,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        }
        return f"{self.config.authorize_url}?{urlencode(params)}"

    async def exchange_code(
        self,
        *,
        code: str,
        code_verifier: str,
        redirect_uri: str,
    ) -> OAuthTokenBundle:
        self._require_configured()
        clean_code = str(code or "").strip()
        if not clean_code:
            raise OAuthStateError("Missing OAuth authorization code.", status_code=400)
        valid_redirect = validate_configured_redirect_uri(
            redirect_uri,
            expected_redirect_uri=self.config.redirect_uri,
        )

        secrets_list = [self.config.client_secret, clean_code, code_verifier]
        async with self._build_client() as client:
            try:
                resp = await client.post(
                    self.config.token_url,
                    data={
                        "grant_type": "authorization_code",
                        "code": clean_code,
                        "redirect_uri": valid_redirect,
                        "client_id": self.config.client_id,
                        "client_secret": self.config.client_secret,
                        "code_verifier": code_verifier,
                    },
                    headers={"Accept": "application/json"},
                )
            except httpx.HTTPError as exc:
                raise SocialPublishError(
                    redact_social_error(
                        f"LinkedIn token exchange network error: {exc}",
                        secrets_to_scrub=secrets_list,
                    ),
                    status_code=502,
                ) from None

            if resp.status_code >= 400:
                raise SocialPublishError(
                    redact_social_error(
                        f"LinkedIn token exchange failed (HTTP {resp.status_code}): {resp.text[:300]}",
                        secrets_to_scrub=secrets_list,
                    ),
                    status_code=502,
                )

            try:
                token_data = resp.json()
            except ValueError as exc:
                raise SocialPublishError(
                    "LinkedIn token endpoint returned malformed JSON.",
                    status_code=502,
                ) from exc

            access_token = str(token_data.get("access_token") or "").strip()
            if not access_token:
                raise SocialPublishError(
                    "LinkedIn token response did not include an access_token.",
                    status_code=502,
                )
            refresh_token = str(token_data.get("refresh_token") or "").strip()
            secrets_list.extend([access_token, refresh_token])

            now = utc_now()
            expires_at: str | None = None
            if token_data.get("expires_in"):
                try:
                    expires_at = (
                        now + timedelta(seconds=int(token_data["expires_in"]))
                    ).isoformat()
                except (TypeError, ValueError):
                    expires_at = None

            refresh_expires_at: str | None = None
            if token_data.get("refresh_token_expires_in"):
                try:
                    refresh_expires_at = (
                        now + timedelta(seconds=int(token_data["refresh_token_expires_in"]))
                    ).isoformat()
                except (TypeError, ValueError):
                    refresh_expires_at = None

            scope = str(token_data.get("scope") or self.config.scope or DEFAULT_LINKEDIN_SCOPE)
            member_urn = str(token_data.get("member_urn") or "").strip()
            member_name = str(token_data.get("member_name") or "").strip()

            if not member_urn:
                try:
                    info_resp = await client.get(
                        self.config.userinfo_url,
                        headers={
                            "Authorization": f"Bearer {access_token}",
                            "Accept": "application/json",
                        },
                    )
                    if info_resp.status_code < 400:
                        info = info_resp.json()
                        sub = str(info.get("sub") or "").strip()
                        if sub:
                            member_urn = (
                                sub if sub.startswith("urn:li:") else f"urn:li:person:{sub}"
                            )
                        member_name = str(
                            info.get("name")
                            or f"{info.get('given_name', '')} {info.get('family_name', '')}".strip()
                        ).strip()
                except (httpx.HTTPError, ValueError):
                    # Keep error redacted if userinfo fails; require member URN before publishing.
                    pass

            if not member_urn:
                raise SocialPublishError(
                    "LinkedIn OAuth succeeded, but member profile URN could not be resolved.",
                    status_code=502,
                )

            return OAuthTokenBundle(
                access_token=access_token,
                refresh_token=refresh_token,
                expires_at=expires_at,
                refresh_token_expires_at=refresh_expires_at,
                scope=scope,
                member_urn=member_urn,
                member_name=member_name,
            )

    async def publish_post(
        self,
        *,
        token: OAuthTokenBundle,
        caption: str,
        image_bytes: bytes | None = None,
        visibility: str = "connections",
        alt_text: str = "",
    ) -> SocialPublishResult:
        if not token.access_token.strip():
            raise SocialPublishError("LinkedIn access token is missing.", status_code=422)
        if not token.member_urn.strip():
            raise SocialPublishError("LinkedIn member URN is missing.", status_code=422)

        _, li_visibility = normalize_linkedin_visibility(visibility)
        secrets_list = [token.access_token, token.refresh_token, self.config.client_secret]
        rest_headers = {
            "Authorization": f"Bearer {token.access_token}",
            "LinkedIn-Version": self.config.api_version,
            "X-Restli-Protocol-Version": "2.0.0",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

        image_urn = ""
        async with self._build_client() as client:
            if image_bytes:
                try:
                    init_resp = await client.post(
                        self.config.images_init_url,
                        headers=rest_headers,
                        json={"initializeUploadRequest": {"owner": token.member_urn}},
                    )
                except httpx.HTTPError as exc:
                    raise SocialPublishError(
                        redact_social_error(
                            f"LinkedIn image upload initialization error: {exc}",
                            secrets_to_scrub=secrets_list,
                        ),
                        status_code=502,
                    ) from None

                if init_resp.status_code >= 400:
                    raise SocialPublishError(
                        redact_social_error(
                            f"LinkedIn image upload initialization failed "
                            f"(HTTP {init_resp.status_code}): {init_resp.text[:300]}",
                            secrets_to_scrub=secrets_list,
                        ),
                        status_code=502,
                    )
                try:
                    init_json = init_resp.json()
                    init_val = init_json.get("value") or {}
                    upload_url = str(init_val.get("uploadUrl") or "").strip()
                    image_urn = str(init_val.get("image") or "").strip()
                except ValueError:
                    upload_url = ""
                    image_urn = ""

                if not upload_url or not image_urn:
                    raise SocialPublishError(
                        "LinkedIn image initialization response missing uploadUrl or image URN.",
                        status_code=502,
                    )

                try:
                    upload_resp = await client.put(
                        upload_url,
                        headers={
                            "Authorization": f"Bearer {token.access_token}",
                            "Content-Type": "image/png",
                        },
                        content=image_bytes,
                    )
                except httpx.HTTPError as exc:
                    raise SocialPublishError(
                        redact_social_error(
                            f"LinkedIn binary PNG upload error: {exc}",
                            secrets_to_scrub=secrets_list,
                        ),
                        status_code=502,
                    ) from None

                if upload_resp.status_code >= 400:
                    raise SocialPublishError(
                        redact_social_error(
                            f"LinkedIn binary PNG upload failed "
                            f"(HTTP {upload_resp.status_code}): {upload_resp.text[:300]}",
                            secrets_to_scrub=secrets_list,
                        ),
                        status_code=502,
                    )

            post_payload: dict[str, Any] = {
                "author": token.member_urn,
                "commentary": caption,
                "visibility": li_visibility,
                "distribution": {
                    "feedDistribution": "MAIN_FEED",
                    "targetEntities": [],
                    "thirdPartyDistributionChannels": [],
                },
                "lifecycleState": "PUBLISHED",
                "isReshareDisabledByAuthor": False,
            }
            if image_urn:
                post_payload["content"] = {
                    "media": {
                        "title": (alt_text or "Perennote card")[:200],
                        "id": image_urn,
                    }
                }

            try:
                post_resp = await client.post(
                    self.config.posts_url,
                    headers=rest_headers,
                    json=post_payload,
                )
            except httpx.HTTPError as exc:
                raise SocialPublishError(
                    redact_social_error(
                        f"LinkedIn post publish network error: {exc}",
                        secrets_to_scrub=secrets_list,
                    ),
                    status_code=502,
                ) from None

            if post_resp.status_code >= 400:
                raise SocialPublishError(
                    redact_social_error(
                        f"LinkedIn post publish failed "
                        f"(HTTP {post_resp.status_code}): {post_resp.text[:300]}",
                        secrets_to_scrub=secrets_list,
                    ),
                    status_code=502,
                )

            external_post_id = str(post_resp.headers.get("x-restli-id") or "").strip()
            if not external_post_id:
                try:
                    resp_body = post_resp.json()
                    if isinstance(resp_body, dict):
                        external_post_id = str(resp_body.get("id") or "").strip()
                except ValueError:
                    pass
            if not external_post_id:
                external_post_id = f"urn:li:share:{new_id()[:12]}"

            external_url = f"https://www.linkedin.com/feed/update/{external_post_id}"
            return SocialPublishResult(
                provider_id=self.provider_id,
                external_post_id=external_post_id,
                external_url=external_url,
                image_urn=image_urn,
                raw_status="published",
            )

    async def disconnect(self, *, token: OAuthTokenBundle | None = None) -> None:
        # LinkedIn OAuth credentials are deleted from workspace_credentials by the caller.
        return None


# ---------------------------------------------------------------------------
# WorkspaceCredential AEAD encryption helpers for LinkedIn OAuth
# ---------------------------------------------------------------------------


def store_linkedin_tokens(
    session: WorkspaceScopedSession,
    token: OAuthTokenBundle,
    *,
    key_ring: crypto_mod.KeyRing,
) -> WorkspaceCredential:
    """Encrypt and upsert workspace LinkedIn OAuth tokens with canonical AEAD AAD."""
    now = utc_now()
    existing = session.scalars(
        select(WorkspaceCredential)
        .where(WorkspaceCredential.purpose == LINKEDIN_CREDENTIAL_PURPOSE)
        .order_by(WorkspaceCredential.created_at.asc())
        .limit(1)
    ).first()

    cred_id = existing.id if existing is not None else new_id()
    secret_payload = {
        "access_token": token.access_token,
        "refresh_token": token.refresh_token,
        "expires_at": token.expires_at,
        "refresh_token_expires_at": token.refresh_token_expires_at,
        "scope": token.scope,
        "member_urn": token.member_urn,
        "member_name": token.member_name,
    }
    key_ver, envelope_json = crypto_mod.encrypt_json(
        secret_payload,
        workspace_id=session.workspace_id,
        credential_id=cred_id,
        purpose=LINKEDIN_CREDENTIAL_PURPOSE,
        key_ring=key_ring,
    )
    # Non-secret display metadata only: NEVER persist tokens in metadata_json.
    public_meta = {
        "provider": LINKEDIN_PROVIDER_ID,
        "member_urn": token.member_urn,
        "member_name": token.member_name,
        "scope": token.scope,
        "expires_at": token.expires_at,
        "has_refresh_token": bool(token.refresh_token),
        "connected_at": now.isoformat(),
    }

    if existing is not None:
        existing.key_version = key_ver
        existing.ciphertext = envelope_json
        existing.label = f"LinkedIn ({token.member_name or token.member_urn})"[:255]
        existing.metadata_json = json.dumps(public_meta, ensure_ascii=False)
        existing.updated_at = now
        session.flush()
        return existing

    cred = WorkspaceCredential(
        id=cred_id,
        workspace_id=session.workspace_id,
        purpose=LINKEDIN_CREDENTIAL_PURPOSE,
        label=f"LinkedIn ({token.member_name or token.member_urn})"[:255],
        key_version=key_ver,
        ciphertext=envelope_json,
        metadata_json=json.dumps(public_meta, ensure_ascii=False),
        created_at=now,
        updated_at=now,
    )
    session.add(cred)
    session.flush()
    return cred


def load_linkedin_tokens(
    session: WorkspaceScopedSession,
    *,
    key_ring: crypto_mod.KeyRing,
) -> OAuthTokenBundle | None:
    """Decrypt the workspace's stored LinkedIn OAuth tokens verifying canonical AAD."""
    cred = session.scalars(
        select(WorkspaceCredential)
        .where(WorkspaceCredential.purpose == LINKEDIN_CREDENTIAL_PURPOSE)
        .order_by(WorkspaceCredential.created_at.asc())
        .limit(1)
    ).first()
    if cred is None:
        return None
    decrypted = crypto_mod.decrypt_json(
        cred.ciphertext,
        workspace_id=session.workspace_id,
        credential_id=cred.id,
        purpose=cred.purpose,
        key_ring=key_ring,
        expected_key_version=cred.key_version,
    )
    return OAuthTokenBundle(
        access_token=str(decrypted.get("access_token") or ""),
        refresh_token=str(decrypted.get("refresh_token") or ""),
        expires_at=decrypted.get("expires_at"),
        refresh_token_expires_at=decrypted.get("refresh_token_expires_at"),
        scope=str(decrypted.get("scope") or DEFAULT_LINKEDIN_SCOPE),
        member_urn=str(decrypted.get("member_urn") or ""),
        member_name=str(decrypted.get("member_name") or ""),
    )


def get_linkedin_connection_status(
    session: WorkspaceScopedSession,
    *,
    config: LinkedInOAuthConfig | None = None,
) -> dict[str, Any]:
    """Return masked LinkedIn connection status without exposing plaintext tokens."""
    cred = session.scalars(
        select(WorkspaceCredential)
        .where(WorkspaceCredential.purpose == LINKEDIN_CREDENTIAL_PURPOSE)
        .order_by(WorkspaceCredential.created_at.asc())
        .limit(1)
    ).first()
    configured = bool(config.is_configured) if config is not None else False
    if cred is None:
        return {
            "provider": LINKEDIN_PROVIDER_ID,
            "configured": configured,
            "connected": False,
            "member_urn": "",
            "member_name": "",
            "scope": "",
            "expires_at": None,
            "connected_at": None,
            "has_refresh_token": False,
        }

    meta: dict[str, Any] = {}
    try:
        parsed = json.loads(cred.metadata_json or "{}")
        if isinstance(parsed, dict):
            meta = parsed
    except json.JSONDecodeError:
        meta = {}

    return {
        "provider": LINKEDIN_PROVIDER_ID,
        "configured": configured,
        "connected": True,
        "member_urn": str(meta.get("member_urn") or ""),
        "member_name": str(meta.get("member_name") or ""),
        "scope": str(meta.get("scope") or ""),
        "expires_at": meta.get("expires_at"),
        "connected_at": meta.get("connected_at")
        or (cred.updated_at.isoformat() if cred.updated_at else None),
        "has_refresh_token": bool(meta.get("has_refresh_token", False)),
    }


def disconnect_linkedin_credential(session: WorkspaceScopedSession) -> bool:
    """Delete stored LinkedIn OAuth credentials for the active workspace."""
    creds = list(
        session.scalars(
            select(WorkspaceCredential).where(
                WorkspaceCredential.purpose == LINKEDIN_CREDENTIAL_PURPOSE
            )
        ).all()
    )
    if not creds:
        return False
    for cred in creds:
        session.delete(cred)
    session.flush()
    return True


# ---------------------------------------------------------------------------
# Share Assist caption tailoring, profile URL validation, and interaction logging
# ---------------------------------------------------------------------------


def validate_profile_url(raw_url: str | None) -> tuple[str | None, bool]:
    """Validate a recipient profile URL strictly against ``https:``/``http:``.

    Returns ``(safe_url, blocked_unsafe)``. Empty inputs yield ``(None, False)``;
    non-empty unsafe inputs (such as ``javascript:``, ``data:``, ``vbscript:``,
    ``file:``) are neutralized to ``(None, True)``.
    """
    text = str(raw_url or "").strip()
    if not text:
        return None, False
    try:
        clean = card_renderer.validate_safe_url(text, field_name="profile_url")
    except card_renderer.UnsafeUrlError:
        return None, True
    scheme = urlsplit(clean).scheme.lower()
    if scheme not in ("http", "https"):
        return None, True
    return clean, False


def build_share_assist_captions(
    draft: CardDraft,
    *,
    profile: dict[str, Any],
    signer_group_data: card_renderer.SignerGroupRenderData | None = None,
    omit_private_footer: bool = True,
) -> dict[str, str]:
    """Build platform-tailored plain-text captions honoring ``omit_private_footer``."""
    try:
        paragraphs = json.loads(draft.paragraphs_json or "[]")
        if not isinstance(paragraphs, list):
            paragraphs = []
    except json.JSONDecodeError:
        paragraphs = []

    note = {
        "slug": draft.slug,
        "template": draft.template,
        "subject": draft.subject,
        "title": draft.title,
        "subtitle": draft.subtitle,
        "salutation": draft.salutation,
        "paragraphs": [str(p) for p in paragraphs],
        "closing": draft.closing,
        "include_signature_image": bool(draft.include_signature_image),
        "footer_style": draft.footer_style,
    }
    plain_body = card_renderer.build_plain_text(
        note,
        profile,
        signer_group=signer_group_data,
        photo_layout=draft.photo_layout or "none",
        photo_caption=draft.photo_caption or "",
        from_email=str(profile.get("from_email") or ""),
        omit_private_footer=bool(omit_private_footer),
    ).strip()

    title_line = str(draft.title or draft.subject or "").strip()
    clean_paras = [str(p).strip() for p in paragraphs if str(p).strip()]
    salutation = str(draft.salutation or "").strip()
    closing = str(draft.closing or "").strip()

    # Facebook personal timeline: title + full plain-text card body (honoring omit_private_footer)
    fb_parts = [p for p in (title_line, plain_body) if p]
    facebook_personal = "\n\n".join(fb_parts)

    # LinkedIn DM: direct personal message body (honoring omit_private_footer)
    linkedin_dm = plain_body

    # SMS: concise compact version without decorative dividers
    sms_lines = [p for p in (salutation, " ".join(clean_paras), closing) if p]
    sms_text = " ".join(sms_lines).strip() or plain_body
    if len(sms_text) > 480:
        sms_text = sms_text[:477].rstrip() + "..."

    # WhatsApp: friendly line-separated format
    wa_parts = [p for p in (salutation, "\n\n".join(clean_paras), closing) if p]
    whatsapp_text = "\n\n".join(wa_parts).strip() or plain_body

    return {
        "facebook_personal": facebook_personal,
        "linkedin_dm": linkedin_dm,
        "sms": sms_text,
        "whatsapp": whatsapp_text,
    }


def collect_recipient_profile_links(
    session: WorkspaceScopedSession,
    *,
    person_ids: Sequence[str],
) -> list[dict[str, Any]]:
    """Collect and strictly validate recipient profile links for Share Assist."""
    if not person_ids:
        return []
    people = list(
        session.scalars(
            select(Person)
            .where(Person.id.in_(list(person_ids)))
            .order_by(Person.sort_order.asc(), Person.name.asc(), Person.id.asc())
        ).all()
    )
    channels = list(
        session.scalars(
            select(PersonChannel)
            .where(
                PersonChannel.person_id.in_(list(person_ids)),
                PersonChannel.channel_type.in_(("linkedin", "social", "website")),
            )
            .order_by(PersonChannel.is_primary.desc(), PersonChannel.created_at.asc())
        ).all()
    )
    ch_by_person: dict[str, list[PersonChannel]] = {}
    for ch in channels:
        ch_by_person.setdefault(ch.person_id, []).append(ch)

    recipients: list[dict[str, Any]] = []
    for person in people:
        links: list[dict[str, Any]] = []
        seen_urls: set[str] = set()
        for ch in ch_by_person.get(person.id, []):
            safe_url, blocked = validate_profile_url(ch.value)
            if safe_url is not None:
                if safe_url in seen_urls:
                    continue
                seen_urls.add(safe_url)
            links.append(
                {
                    "label": ch.label.strip() or ch.channel_type.title(),
                    "channel_type": ch.channel_type,
                    "url": safe_url,
                    "blocked_unsafe": blocked,
                }
            )

        # Also inspect extra_links_json (e.g. LinkedIn / Facebook links from imports).
        try:
            extra_links = json.loads(person.extra_links_json or "{}")
            if isinstance(extra_links, dict):
                for key, val in extra_links.items():
                    if not isinstance(val, str) or not val.strip():
                        continue
                    safe_url, blocked = validate_profile_url(val)
                    if safe_url is not None and safe_url in seen_urls:
                        continue
                    if safe_url is not None:
                        seen_urls.add(safe_url)
                    links.append(
                        {
                            "label": str(key).strip() or "Profile",
                            "channel_type": "social",
                            "url": safe_url,
                            "blocked_unsafe": blocked,
                        }
                    )
        except json.JSONDecodeError:
            pass

        recipients.append(
            {
                "person_id": person.id,
                "name": person.name,
                "profile_links": links,
            }
        )
    return recipients


def build_share_assist_payload(
    session: WorkspaceScopedSession,
    draft: CardDraft,
    *,
    profile: dict[str, Any],
    signer_group_data: card_renderer.SignerGroupRenderData | None = None,
    omit_private_footer: bool = True,
    png_asset: MediaAsset | None = None,
) -> dict[str, Any]:
    """Assemble the complete Share Assist payload for a workspace card draft."""
    captions = build_share_assist_captions(
        draft,
        profile=profile,
        signer_group_data=signer_group_data,
        omit_private_footer=omit_private_footer,
    )
    target_person_ids = resolve_target_person_ids(
        session,
        person_id=draft.person_id,
        household_id=draft.household_id,
    )
    recipients = collect_recipient_profile_links(session, person_ids=target_person_ids)
    return {
        "card_draft_id": draft.id,
        "omit_private_footer": bool(omit_private_footer),
        "captions": captions,
        "png_media_asset_id": png_asset.id if png_asset is not None else None,
        "png_download_url": f"api/png-renders/{png_asset.id}" if png_asset is not None else None,
        "recipients": recipients,
        "recipient_person_ids": target_person_ids,
        "honest_limits_notice": SHARE_ASSIST_HONEST_LIMITS_NOTICE,
    }


def record_social_interaction(
    session: WorkspaceScopedSession,
    *,
    platform: str,
    caption: str,
    social_post_id: str | None = None,
    card_draft: CardDraft | None = None,
    recipient_person_ids: Sequence[str] | None = None,
    subject: str = "",
    summary: str = "",
    occurred_at: datetime | None = None,
) -> Interaction | None:
    """Create one ``Interaction`` linked via ``InteractionParticipant`` to every targeted person."""
    resolved_ids: list[str] = []
    if recipient_person_ids:
        seen: set[str] = set()
        for pid in recipient_person_ids:
            clean = str(pid or "").strip()
            if clean and clean not in seen:
                seen.add(clean)
                resolved_ids.append(clean)
    elif card_draft is not None:
        resolved_ids = resolve_target_person_ids(
            session,
            person_id=card_draft.person_id,
            household_id=card_draft.household_id,
        )

    if not resolved_ids:
        return None

    ts = _as_utc(occurred_at or utc_now())
    clean_platform = str(platform or "social").strip().lower()
    interaction_type = "social" if clean_platform == "linkedin" else f"share_assist_{clean_platform}"
    if len(interaction_type) > 32:
        interaction_type = interaction_type[:32]

    effective_subject = (
        subject.strip()
        or (card_draft.subject.strip() if card_draft is not None else "")
        or f"Shared via {clean_platform}"
    )
    effective_summary = (
        summary.strip()
        or f"Shared via {clean_platform}: {caption.strip()[:220]}"
    )

    interaction = Interaction(
        workspace_id=session.workspace_id,
        interaction_type=interaction_type,
        direction="outbound",
        subject=effective_subject,
        summary=effective_summary,
        occurred_at=ts,
        social_post_id=social_post_id,
        created_at=ts,
        updated_at=ts,
    )
    session.add(interaction)
    session.flush()

    for pid in resolved_ids:
        session.add(
            InteractionParticipant(
                workspace_id=session.workspace_id,
                interaction_id=interaction.id,
                person_id=pid,
                role="recipient",
                created_at=ts,
            )
        )
        person = session.scalars(select(Person).where(Person.id == pid)).first()
        if person is not None and (
            person.last_contacted_at is None or ts > _as_utc(person.last_contacted_at)
        ):
            person.last_contacted_at = ts
            person.updated_at = utc_now()

    session.flush()
    return interaction
