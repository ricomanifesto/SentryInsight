"""Hardened outbound HTTP/HTTPS fetcher for public web resources.

Enforces URL shape validation, public-unicast IP filtering across all DNS
answers, per-hop redirect re-validation, ambient-proxy isolation, and bounded
streaming reads with truncation detection.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
import ipaddress
import math
import socket
from typing import Any

import httpx

ALLOWED_SCHEMES = frozenset({"http", "https"})
DEFAULT_PORTS = {"http": 80, "https": 443}
REDIRECT_STATUS_CODES = frozenset({301, 302, 303, 307, 308})

_IPV4_NON_GLOBAL_NETWORKS: tuple[ipaddress.IPv4Network, ...] = (
    ipaddress.IPv4Network("0.0.0.0/8"),
    ipaddress.IPv4Network("10.0.0.0/8"),
    ipaddress.IPv4Network("100.64.0.0/10"),
    ipaddress.IPv4Network("127.0.0.0/8"),
    ipaddress.IPv4Network("169.254.0.0/16"),
    ipaddress.IPv4Network("172.16.0.0/12"),
    ipaddress.IPv4Network("192.0.0.0/24"),
    ipaddress.IPv4Network("192.0.2.0/24"),
    ipaddress.IPv4Network("192.88.99.0/24"),
    ipaddress.IPv4Network("192.168.0.0/16"),
    ipaddress.IPv4Network("198.18.0.0/15"),
    ipaddress.IPv4Network("198.51.100.0/24"),
    ipaddress.IPv4Network("203.0.113.0/24"),
    ipaddress.IPv4Network("224.0.0.0/4"),
    ipaddress.IPv4Network("240.0.0.0/4"),
)

_IPV6_GLOBAL_UNICAST = ipaddress.IPv6Network("2000::/3")
_IPV6_NON_GLOBAL_NETWORKS: tuple[ipaddress.IPv6Network, ...] = (
    ipaddress.IPv6Network("2001::/32"),
    ipaddress.IPv6Network("2001:2::/48"),
    ipaddress.IPv6Network("2001:10::/28"),
    ipaddress.IPv6Network("2001:20::/28"),
    ipaddress.IPv6Network("2001:db8::/32"),
    ipaddress.IPv6Network("2002::/16"),
    ipaddress.IPv6Network("3fff::/20"),
)

Resolver = Callable[[str, int], Awaitable[Sequence[Any]]]


class PublicFetchStatusError(ValueError):
    """HTTP non-200 status error preserving status code and Retry-After headers."""

    def __init__(self, status_code: int, *, retry_after: Sequence[str] = ()) -> None:
        super().__init__(f"Unexpected HTTP status {status_code}")
        self.status_code = status_code
        self.retry_after = retry_after


def _parse_ip_literal(value: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    if not isinstance(value, str) or not value or "%" in value:
        raise ValueError(f"Invalid IP literal: {value!r}")
    text = value.strip()
    if not text or text != value:
        raise ValueError(f"Invalid IP literal: {value!r}")
    return ipaddress.ip_address(text)


def _public_address(value: str) -> str:
    """Validate that ``value`` is a globally routable unicast IP and return it."""
    address = _parse_ip_literal(value)
    if isinstance(address, ipaddress.IPv4Address):
        if (
            not address.is_global
            or address.is_private
            or address.is_loopback
            or address.is_link_local
            or address.is_multicast
            or address.is_reserved
            or address.is_unspecified
            or any(address in network for network in _IPV4_NON_GLOBAL_NETWORKS)
        ):
            raise ValueError(f"Non-public IPv4 address refused: {address}")
        return str(address)

    if (
        address not in _IPV6_GLOBAL_UNICAST
        or not address.is_global
        or address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_multicast
        or address.is_reserved
        or address.is_unspecified
        or address.is_site_local
        or address.ipv4_mapped is not None
        or address.sixtofour is not None
        or address.teredo is not None
        or any(address in network for network in _IPV6_NON_GLOBAL_NETWORKS)
    ):
        raise ValueError(f"Non-public IPv6 address refused: {address}")
    return str(address)


def is_public_unicast_ip(value: str) -> bool:
    """Return True only when ``value`` is a globally routable unicast IP."""
    try:
        _public_address(value)
    except ValueError:
        return False
    return True


def _try_ip_literal(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


def validate_public_url(url: str | httpx.URL) -> httpx.URL:
    """Validate URL scheme, default port, host shape, and absence of credentials."""
    if isinstance(url, str):
        if not url or any(ord(ch) < 32 or ord(ch) == 127 for ch in url):
            raise ValueError(
                "URL must be a non-empty string without control characters"
            )
        try:
            parsed = httpx.URL(url)
        except httpx.InvalidURL as error:
            raise ValueError(f"Invalid URL: {error}") from error
    elif isinstance(url, httpx.URL):
        parsed = url
    else:
        raise ValueError("URL must be a string or httpx.URL")

    if not parsed.is_absolute_url:
        raise ValueError("URL must be absolute")
    if parsed.scheme not in ALLOWED_SCHEMES:
        raise ValueError(f"Unsupported URL scheme: {parsed.scheme!r}")
    if parsed.userinfo or b"@" in parsed.netloc:
        raise ValueError("URL userinfo is forbidden")

    host = parsed.host
    if not host or "%" in host or b"%" in parsed.raw_host:
        raise ValueError(
            "URL must have a non-empty host without zone or percent encoding"
        )

    expected_port = DEFAULT_PORTS[parsed.scheme]
    if parsed.port is not None and parsed.port != expected_port:
        raise ValueError(
            f"Non-default port {parsed.port} is forbidden for {parsed.scheme}"
        )

    normalized_host = host.rstrip(".").lower()
    if normalized_host == "localhost" or normalized_host.endswith(".localhost"):
        raise ValueError("Loopback hostname is forbidden")

    if _try_ip_literal(host) is not None:
        _public_address(host)

    return parsed


def _extract_resolved_address(entry: Any) -> str:
    if isinstance(entry, str):
        return entry
    if isinstance(entry, tuple) and len(entry) >= 5:
        sockaddr = entry[4]
        if isinstance(sockaddr, tuple) and sockaddr and isinstance(sockaddr[0], str):
            return sockaddr[0]
    raise ValueError(f"Unsupported DNS answer format: {entry!r}")


async def resolve_public_destination(
    url: httpx.URL, *, resolver: Resolver | None = None
) -> str:
    """Resolve ``url.host`` and require every answer to be a public unicast IP."""
    host = url.host
    if not host or "%" in host or b"%" in url.raw_host:
        raise ValueError("URL host is missing or invalid")

    if _try_ip_literal(host) is not None:
        return _public_address(host)

    port = url.port or DEFAULT_PORTS[url.scheme]
    if resolver is not None:
        answers = await resolver(host, port)
    else:
        loop = asyncio.get_running_loop()
        answers = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)

    if not answers:
        raise ValueError(f"DNS lookup returned no addresses for {host!r}")

    ipv4_candidates: list[str] = []
    ipv6_candidates: list[str] = []
    seen: set[str] = set()
    for entry in answers:
        raw_address = _extract_resolved_address(entry)
        canonical = _public_address(raw_address)
        if canonical in seen:
            continue
        seen.add(canonical)
        parsed = ipaddress.ip_address(canonical)
        if isinstance(parsed, ipaddress.IPv4Address):
            ipv4_candidates.append(canonical)
        else:
            ipv6_candidates.append(canonical)

    if ipv4_candidates:
        return ipv4_candidates[0]
    if ipv6_candidates:
        return ipv6_candidates[0]
    raise ValueError(f"No public unicast addresses resolved for {host!r}")


async def fetch_public_text(
    url: str,
    *,
    max_bytes: int,
    timeout: float,
    max_redirects: int = 3,
    resolver: Resolver | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> tuple[str, bool]:
    """Fetch UTF-8/declared-charset text from a public HTTP(S) URL safely.

    Returns ``(decoded_text, truncated)`` where ``truncated`` is True when the
    response body exceeded ``max_bytes`` bytes.
    """
    if type(max_bytes) is not int or max_bytes < 0:
        raise ValueError("max_bytes must be a non-negative integer")
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout must be a positive finite number")
    if type(max_redirects) is not int or max_redirects < 0:
        raise ValueError("max_redirects must be a non-negative integer")

    current = validate_public_url(url)

    async with asyncio.timeout(timeout):
        for hop in range(max_redirects + 1):
            current = validate_public_url(current)
            if transport is None:
                destination_ip = await resolve_public_destination(
                    current, resolver=resolver
                )
                ip_host = (
                    f"[{destination_ip}]" if ":" in destination_ip else destination_ip
                )
                request_url = current.copy_with(host=ip_host, fragment=None)
                raw_host = current.raw_host.decode("ascii")
                host_header = f"[{raw_host}]" if ":" in raw_host else raw_host
                headers = {"Host": host_header}
                extensions: dict[str, Any] = {"sni_hostname": raw_host}
            else:
                if resolver is not None:
                    await resolve_public_destination(current, resolver=resolver)
                request_url = current.copy_with(fragment=None)
                headers = {}
                extensions = {}

            async with httpx.AsyncClient(
                follow_redirects=False,
                trust_env=False,
                timeout=timeout,
                transport=transport,
                limits=httpx.Limits(max_keepalive_connections=0),
            ) as client:
                async with client.stream(
                    "GET",
                    request_url,
                    headers=headers,
                    extensions=extensions,
                ) as response:
                    if response.status_code in REDIRECT_STATUS_CODES:
                        location = response.headers.get("location")
                        if not location:
                            raise ValueError(
                                f"Redirect HTTP {response.status_code} missing Location header"
                            )
                        if hop == max_redirects:
                            raise ValueError("Too many redirects")
                        current = validate_public_url(current.join(location))
                        continue

                    if response.status_code != 200:
                        raise PublicFetchStatusError(
                            response.status_code,
                            retry_after=response.headers.get_list("retry-after"),
                        )

                    body = bytearray()
                    truncated = False
                    limit = max_bytes + 1
                    async for chunk in response.aiter_bytes():
                        remaining = limit - len(body)
                        if remaining <= 0:
                            truncated = True
                            break
                        if len(chunk) >= remaining:
                            body.extend(chunk[:remaining])
                            if len(body) > max_bytes:
                                truncated = True
                                break
                        else:
                            body.extend(chunk)

                    if len(body) > max_bytes:
                        truncated = True
                        del body[max_bytes:]

                    encoding = response.charset_encoding or "utf-8"
                    try:
                        decoded = bytes(body).decode(encoding, errors="replace")
                    except LookupError:
                        decoded = bytes(body).decode("utf-8", errors="replace")
                    return decoded, truncated

    raise ValueError("Too many redirects")
