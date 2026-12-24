"""Reusable outbound URL, DNS, SSRF, and validated-IP connection-pinning guard.

Shared security boundary for direct HTTP Large Language Model (LLM) drivers and
hosted Simple Mail Transfer Protocol (SMTP) checks. Enforces scheme allowlists,
forbids embedded URL credentials, blocks all non-public IPv4, IPv6, and
IPv4-mapped IPv6 targets in hosted (or fail-closed non-solo) mode, refuses HTTP
3xx redirects, and pins outbound ``httpx`` connections directly to the validated
IP address while preserving the original ``Host`` header and TLS Server Name
Indication (SNI) with full certificate and hostname verification.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
import ssl
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx

from .auth import resolve_perennote_mode

ALLOWED_HTTP_SCHEMES = frozenset({"http", "https"})

_BLOCKED_IPV4_NETWORKS: tuple[ipaddress.IPv4Network, ...] = (
    ipaddress.IPv4Network("0.0.0.0/8"),          # Unspecified / "this network"
    ipaddress.IPv4Network("10.0.0.0/8"),         # RFC 1918 private
    ipaddress.IPv4Network("100.64.0.0/10"),      # RFC 6598 CGNAT
    ipaddress.IPv4Network("127.0.0.0/8"),        # Loopback
    ipaddress.IPv4Network("169.254.0.0/16"),     # Link-local and cloud metadata (169.254.169.254)
    ipaddress.IPv4Network("172.16.0.0/12"),      # RFC 1918 private
    ipaddress.IPv4Network("192.0.0.0/24"),       # IETF protocol assignments
    ipaddress.IPv4Network("192.0.2.0/24"),       # TEST-NET-1
    ipaddress.IPv4Network("192.168.0.0/16"),     # RFC 1918 private
    ipaddress.IPv4Network("198.18.0.0/15"),      # Benchmarking
    ipaddress.IPv4Network("198.51.100.0/24"),    # TEST-NET-2
    ipaddress.IPv4Network("203.0.113.0/24"),     # TEST-NET-3
    ipaddress.IPv4Network("224.0.0.0/4"),        # Multicast
    ipaddress.IPv4Network("240.0.0.0/4"),        # Reserved and broadcast
)

_BLOCKED_IPV6_NETWORKS: tuple[ipaddress.IPv6Network, ...] = (
    ipaddress.IPv6Network("::/128"),             # Unspecified
    ipaddress.IPv6Network("::1/128"),            # Loopback
    ipaddress.IPv6Network("64:ff9b::/96"),       # NAT64 well-known prefix
    ipaddress.IPv6Network("64:ff9b:1::/48"),     # NAT64 local-use prefix
    ipaddress.IPv6Network("100::/64"),           # Discard-only
    ipaddress.IPv6Network("2001:db8::/32"),      # Documentation
    ipaddress.IPv6Network("fc00::/7"),           # Unique Local Address (ULA)
    ipaddress.IPv6Network("fe80::/10"),          # Link-local
    ipaddress.IPv6Network("fec0::/10"),          # Deprecated site-local
    ipaddress.IPv6Network("ff00::/8"),           # Multicast
)

ResolverFn = Callable[[str, int, int, int], list[Any]]


class NetGuardError(ValueError):
    """Base error raised when an outbound URL, host, IP, or redirect fails validation."""


class SSRFBlockedError(NetGuardError):
    """Raised when a target resolves to a blocked non-public IP address."""


class RedirectBlockedError(NetGuardError):
    """Raised when an outbound HTTP endpoint responds with a 3xx redirect."""


@dataclass(frozen=True)
class ResolvedHost:
    """Validated DNS resolution result suitable for both HTTP and SMTP IP pinning."""

    host: str
    port: int
    pinned_ip: str
    resolved_ips: tuple[str, ...]
    family: int
    public_only: bool


@dataclass(frozen=True)
class ValidatedEndpoint:
    """Validated HTTP(S) target URL paired with its pinned IP, Host header, and TLS SNI."""

    original_url: str
    scheme: str
    host: str
    port: int
    path: str
    query: str
    pinned_ip: str
    resolved_ips: tuple[str, ...]
    family: int
    host_header: str
    sni_hostname: str
    public_only: bool

    @property
    def pinned_url(self) -> str:
        """Return the request URL rewritten to connect directly to ``pinned_ip``."""
        ip_literal = f"[{self.pinned_ip}]" if ":" in self.pinned_ip else self.pinned_ip
        default_port = 443 if self.scheme == "https" else 80
        netloc = ip_literal if self.port == default_port else f"{ip_literal}:{self.port}"
        return urlunsplit((self.scheme, netloc, self.path or "/", self.query, ""))


def _normalize_ip(ip_value: str | ipaddress.IPv4Address | ipaddress.IPv6Address) -> (
    ipaddress.IPv4Address | ipaddress.IPv6Address
):
    if isinstance(ip_value, (ipaddress.IPv4Address, ipaddress.IPv6Address)):
        parsed = ip_value
    else:
        raw = str(ip_value).strip()
        if "%" in raw:
            # Strip IPv6 zone identifier before parsing; zone-scoped addresses are link-local.
            raw = raw.split("%", 1)[0]
        if raw.startswith("[") and raw.endswith("]"):
            raw = raw[1:-1]
        parsed = ipaddress.ip_address(raw)
    if isinstance(parsed, ipaddress.IPv6Address) and parsed.ipv4_mapped is not None:
        return parsed.ipv4_mapped
    return parsed


def is_public_ip(ip_value: str | ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return True only when ``ip_value`` (unwrapping IPv4-mapped IPv6) is globally routable."""
    try:
        raw_str = str(ip_value).strip()
        if "%" in raw_str:
            return False
        addr = _normalize_ip(ip_value)
    except ValueError:
        return False

    if isinstance(addr, ipaddress.IPv4Address):
        for net in _BLOCKED_IPV4_NETWORKS:
            if addr in net:
                return False
    else:
        for net in _BLOCKED_IPV6_NETWORKS:
            if addr in net:
                return False

    if (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    ):
        return False

    return bool(addr.is_global)


def _should_enforce_public(*, mode: str | None = None, require_public: bool | None = None) -> bool:
    if require_public is not None:
        return bool(require_public)
    effective_mode = resolve_perennote_mode(mode)
    # Fail closed: require public-only global-unicast targets unless explicitly in solo mode.
    return effective_mode != "solo"


def _clean_hostname(host: str) -> str:
    if not isinstance(host, str):
        raise NetGuardError("Hostname must be a string.")
    cleaned = host.strip()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    if not cleaned:
        raise NetGuardError("Hostname must not be empty.")
    if any(ord(ch) <= 32 or ord(ch) == 127 for ch in cleaned):
        raise NetGuardError("Hostname contains invalid whitespace or control characters.")
    if any(ch in cleaned for ch in ("/", "\\", "@", "?", "#")):
        raise NetGuardError("Hostname contains disallowed delimiter characters.")
    return cleaned.lower()


def _format_host_header(host: str, port: int, scheme: str) -> str:
    host_part = f"[{host}]" if ":" in host else host
    default_port = 443 if scheme == "https" else 80
    return host_part if port == default_port else f"{host_part}:{port}"


def resolve_and_validate_host(
    host: str,
    port: int,
    *,
    mode: str | None = None,
    require_public: bool | None = None,
    resolver: Callable[..., list[Any]] | None = None,
) -> ResolvedHost:
    """Resolve ``host`` via DNS and enforce global-unicast IP rules when public-only applies.

    Rejects zero-address responses and rejects the host if **any** resolved IPv4,
    IPv6, or IPv4-mapped IPv6 address fails public-IP checks (preventing mixed
    public/private DNS bypasses).
    """
    clean_host = _clean_hostname(host)
    if not isinstance(port, int) or isinstance(port, bool) or not (1 <= port <= 65535):
        raise NetGuardError(f"Port must be an integer between 1 and 65535 (got {port!r}).")

    public_only = _should_enforce_public(mode=mode, require_public=require_public)

    # Check literal IP early so blocked IPv4-mapped or scoped addresses fail cleanly without DNS.
    try:
        literal = ipaddress.ip_address(clean_host.split("%", 1)[0])
    except ValueError:
        literal = None

    if literal is not None:
        if "%" in clean_host:
            if public_only:
                raise SSRFBlockedError("Zone-scoped IPv6 addresses are blocked.")
        if public_only and not is_public_ip(clean_host):
            raise SSRFBlockedError(f"Target IP address {clean_host!r} is not a public global-unicast address.")
        family = socket.AF_INET6 if isinstance(literal, ipaddress.IPv6Address) else socket.AF_INET
        ip_str = str(literal)
        return ResolvedHost(
            host=clean_host,
            port=port,
            pinned_ip=ip_str,
            resolved_ips=(ip_str,),
            family=family,
            public_only=public_only,
        )

    lookup = resolver or socket.getaddrinfo
    try:
        records = lookup(clean_host, port, 0, socket.SOCK_STREAM)
    except TypeError:
        # Support simplified test resolvers accepting (host, port) or (host, port, type=...).
        try:
            records = lookup(clean_host, port)
        except OSError as exc:
            raise NetGuardError(f"DNS resolution failed for host {clean_host!r}: {exc}") from exc
    except OSError as exc:
        raise NetGuardError(f"DNS resolution failed for host {clean_host!r}: {exc}") from exc

    if not records:
        raise NetGuardError(f"DNS resolution returned zero addresses for host {clean_host!r}.")

    seen: list[tuple[int, str]] = []
    seen_ips: set[str] = set()
    for rec in records:
        try:
            family = int(rec[0])
            sockaddr = rec[4]
            ip_raw = str(sockaddr[0]).strip()
        except (IndexError, TypeError, ValueError) as exc:
            raise NetGuardError(f"Malformed DNS record returned for host {clean_host!r}.") from exc
        if not ip_raw:
            continue
        if public_only and not is_public_ip(ip_raw):
            raise SSRFBlockedError(
                f"Host {clean_host!r} resolved to blocked non-public IP address {ip_raw!r}."
            )
        canonical_ip = str(ipaddress.ip_address(ip_raw.split("%", 1)[0]))
        if canonical_ip not in seen_ips:
            seen_ips.add(canonical_ip)
            seen.append((family, canonical_ip))

    if not seen:
        raise NetGuardError(f"DNS resolution returned no usable addresses for host {clean_host!r}.")

    first_family, first_ip = seen[0]
    return ResolvedHost(
        host=clean_host,
        port=port,
        pinned_ip=first_ip,
        resolved_ips=tuple(ip for _, ip in seen),
        family=first_family,
        public_only=public_only,
    )


def validate_outbound_url(
    url: str,
    *,
    mode: str | None = None,
    require_public: bool | None = None,
    resolve_dns: bool = True,
    resolver: Callable[..., list[Any]] | None = None,
) -> ValidatedEndpoint:
    """Validate an outbound HTTP(S) URL for scheme, credentials, mode policy, and DNS/IP safety."""
    if not isinstance(url, str) or not url.strip():
        raise NetGuardError("URL must be a non-empty string.")
    raw_url = url.strip()
    if any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in raw_url):
        raise NetGuardError("URL must not contain whitespace or control characters.")

    parsed = urlsplit(raw_url)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ALLOWED_HTTP_SCHEMES:
        raise NetGuardError(
            f"Unsupported URL scheme {scheme!r}; only http:// and https:// are permitted."
        )

    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise NetGuardError("URLs containing embedded credentials (user:pass@host) are forbidden.")

    public_only = _should_enforce_public(mode=mode, require_public=require_public)
    if public_only and scheme != "https":
        raise NetGuardError("Outbound URLs must use https:// when hosted/public validation is active.")

    if not parsed.hostname:
        raise NetGuardError("URL is missing a hostname.")

    try:
        port = parsed.port if parsed.port is not None else (443 if scheme == "https" else 80)
    except ValueError as exc:
        raise NetGuardError(f"URL contains an invalid port: {exc}") from exc

    clean_host = _clean_hostname(parsed.hostname)
    host_header = _format_host_header(clean_host, port, scheme)

    if resolve_dns:
        resolved = resolve_and_validate_host(
            clean_host,
            port,
            mode=mode,
            require_public=public_only,
            resolver=resolver,
        )
        pinned_ip = resolved.pinned_ip
        resolved_ips = resolved.resolved_ips
        family = resolved.family
    else:
        pinned_ip = ""
        resolved_ips = ()
        family = socket.AF_UNSPEC

    return ValidatedEndpoint(
        original_url=raw_url,
        scheme=scheme,
        host=clean_host,
        port=port,
        path=parsed.path or "/",
        query=parsed.query or "",
        pinned_ip=pinned_ip,
        resolved_ips=resolved_ips,
        family=family,
        host_header=host_header,
        sni_hostname=clean_host,
        public_only=public_only,
    )


class PinnedAsyncHTTPTransport(httpx.AsyncBaseTransport):
    """``httpx`` async transport that validates URLs, pins connections to validated IPs,
    preserves ``Host`` and TLS SNI, and rejects HTTP 3xx redirects.
    """

    def __init__(
        self,
        *,
        mode: str | None = None,
        require_public: bool | None = None,
        resolver: Callable[..., list[Any]] | None = None,
        inner_transport: httpx.AsyncBaseTransport | None = None,
        verify: bool | ssl.SSLContext = True,
    ) -> None:
        self._mode = mode
        self._require_public = require_public
        self._resolver = resolver
        self._owns_inner = inner_transport is None
        # Disable keep-alive pooling on the internal transport so httpcore never
        # reuses a pooled TLS socket across different SNI hostnames sharing one IP
        # or across DNS re-resolutions.
        self._inner: httpx.AsyncBaseTransport = inner_transport or httpx.AsyncHTTPTransport(
            verify=verify,
            limits=httpx.Limits(max_keepalive_connections=0),
        )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        endpoint = await asyncio.to_thread(
            validate_outbound_url,
            str(request.url),
            mode=self._mode,
            require_public=self._require_public,
            resolve_dns=True,
            resolver=self._resolver,
        )

        # Build a pinned request targeting the validated IP directly while preserving Host and SNI.
        headers = httpx.Headers(request.headers)
        headers["host"] = endpoint.host_header

        extensions = dict(request.extensions or {})
        if endpoint.scheme == "https":
            extensions["sni_hostname"] = endpoint.sni_hostname

        pinned_request = httpx.Request(
            method=request.method,
            url=endpoint.pinned_url,
            headers=headers,
            stream=request.stream,
            extensions=extensions,
        )

        response = await self._inner.handle_async_request(pinned_request)
        if 300 <= response.status_code < 400:
            await response.aclose()
            raise RedirectBlockedError(
                f"Outbound HTTP redirect (HTTP {response.status_code}) refused by net_guard."
            )
        return response

    async def aclose(self) -> None:
        if self._owns_inner:
            await self._inner.aclose()


def create_pinned_async_client(
    *,
    mode: str | None = None,
    require_public: bool | None = None,
    resolver: Callable[..., list[Any]] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    timeout: float | httpx.Timeout = 60.0,
    verify: bool | ssl.SSLContext = True,
) -> httpx.AsyncClient:
    """Create an ``httpx.AsyncClient`` enforcing ``follow_redirects=False`` and IP pinning."""
    pinned_transport = PinnedAsyncHTTPTransport(
        mode=mode,
        require_public=require_public,
        resolver=resolver,
        inner_transport=transport,
        verify=verify,
    )
    return httpx.AsyncClient(
        transport=pinned_transport,
        follow_redirects=False,
        timeout=timeout,
    )
