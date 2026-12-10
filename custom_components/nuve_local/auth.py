"""Small authentication primitives with no Home Assistant dependency."""

from __future__ import annotations

import hashlib
import ipaddress
import re
from collections.abc import Collection

from .const import EXPECTED_HOSTS, TOKEN_PATTERN


def extract_bearer_token(authorization: str) -> str | None:
    """Return a strictly formed device token without retaining the header."""

    scheme, separator, token = authorization.partition(" ")
    if separator != " " or scheme.lower() != "bearer" or not re.fullmatch(TOKEN_PATTERN, token):
        return None
    return token


def token_sha256(token: str) -> str:
    """Return the persisted verifier for a device token."""

    return hashlib.sha256(token.encode()).hexdigest()


def is_expected_host(host: str, expected_hosts: Collection[str] = EXPECTED_HOSTS) -> bool:
    """Validate the host used by the thermostat, allowing a numeric port.

    One trailing root dot (``host.example.``) names the same DNS host and is
    accepted; empty labels such as ``host..`` are not.
    """

    if not host or host != host.strip():
        return False
    hostname, separator, port = host.rpartition(":")
    if separator:
        if not hostname or not port.isdecimal():
            return False
        port_number = int(port)
        if not 1 <= port_number <= 65535:
            return False
    else:
        hostname = host
    if ":" in hostname:
        return False
    hostname = hostname.lower().removesuffix(".")
    if not hostname or hostname.endswith("."):
        return False
    return hostname in expected_hosts


type _Address = ipaddress.IPv4Address | ipaddress.IPv6Address


def _address(value: str) -> _Address:
    """Parse an address, folding IPv4-mapped IPv6 (``::ffff:a.b.c.d``) to IPv4.

    A dual-stack listener reports IPv4 peers in mapped form; comparing that
    with a configured IPv4 address must not depend on the socket family.
    """

    address = ipaddress.ip_address(value)
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped
    return address


def is_allowed_source(
    *,
    peer_ip: str | None,
    thermostat_ip: str,
    trusted_proxy_ip: str | None,
    forwarded_for: Collection[str],
) -> bool:
    """Validate a direct peer, or exactly one hop through the trusted proxy.

    When a trusted proxy is configured, reverse-proxy mode is authoritative:
    the thermostat must arrive through that proxy, and a direct connection
    from the thermostat address is rejected rather than silently accepted.
    """

    try:
        peer = _address(peer_ip) if peer_ip is not None else None
        thermostat = _address(thermostat_ip)
    except ValueError:
        return False

    if not trusted_proxy_ip:
        return peer == thermostat
    try:
        trusted_proxy = _address(trusted_proxy_ip)
    except ValueError:
        return False
    if peer != trusted_proxy:
        return False

    values = tuple(forwarded_for)
    if len(values) != 1 or "," in values[0]:
        return False
    try:
        forwarded = _address(values[0].strip())
    except ValueError:
        return False
    return forwarded == thermostat
