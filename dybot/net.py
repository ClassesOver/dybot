"""Shared IP-address classification helpers for outbound URL and SSRF checks."""

from __future__ import annotations

import ipaddress

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


def unwrap_ip(address: IPAddress | str) -> IPAddress:
    """Parse an IP literal and unwrap IPv4-mapped IPv6 addresses to IPv4."""
    parsed = ipaddress.ip_address(address) if isinstance(address, str) else address
    if isinstance(parsed, ipaddress.IPv6Address) and parsed.ipv4_mapped is not None:
        return parsed.ipv4_mapped
    return parsed


def is_non_routable_blocked_ip(address: IPAddress | str) -> bool:
    """Return True for link-local (cloud metadata), unspecified, or multicast IPs."""
    addr = unwrap_ip(address)
    return addr.is_link_local or addr.is_unspecified or addr.is_multicast


def is_allowed_private_http_ip(host: str) -> bool:
    """Return True only for private/loopback IP literals safe for local HTTP."""
    try:
        addr = unwrap_ip(host)
    except ValueError:
        return False
    return addr.is_private and not is_non_routable_blocked_ip(addr)


def parse_bearer_token(headers) -> str | None:
    """Extract the non-empty Bearer token from an HTTP Authorization header."""
    scheme, _, token = headers.get("authorization", "").partition(" ")
    return token if scheme.lower() == "bearer" and token else None
