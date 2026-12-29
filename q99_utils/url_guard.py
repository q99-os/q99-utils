import ipaddress
import os
import socket
from typing import Iterable, Optional, Tuple
from urllib.parse import urlparse

ALLOWED_PRIVATE_RANGES_VAR = "SSRF_ALLOWED_PRIVATE_RANGES"

METADATA_ADDRESSES = frozenset(
    ipaddress.ip_address(address) for address in (
        "169.254.169.254",
        "168.63.129.16",
        "100.100.100.200",
        "fd00:ec2::254",
    )
)

NAT64_PREFIXES = (
    ipaddress.ip_network("64:ff9b::/96"),
    ipaddress.ip_network("64:ff9b:1::/48"),
)

def _embedded(ip: ipaddress._BaseAddress) -> Optional[ipaddress.IPv4Address]:
    if ip.version != 6:
        return None
    if ip.ipv4_mapped:
        return ip.ipv4_mapped
    if any(ip in prefix for prefix in NAT64_PREFIXES):
        return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    packed = int(ip)
    if 0 < packed <= 0xFFFFFFFF:
        return ipaddress.IPv4Address(packed)
    return None


def _refusal(ip: ipaddress._BaseAddress, on_an_allowed_network: bool) -> str:
    if ip in METADATA_ADDRESSES:
        return f"Blocked metadata address: {ip}"
    if (ip.is_unspecified or ip.is_loopback or ip.is_link_local or ip.is_multicast
            or getattr(ip, "is_site_local", False)):
        return f"Blocked non-routable address: {ip}"
    if not ip.is_global and not on_an_allowed_network:
        return f"Blocked non-public address: {ip}"
    return ""


def checked_address(
    url: str, *, allowed_private_ranges: Optional[Iterable[str]] = None,
) -> Tuple[Optional[str], str]:
    if allowed_private_ranges is None:
        allowed_private_ranges = [
            piece.strip()
            for piece in os.getenv(ALLOWED_PRIVATE_RANGES_VAR, "").split(",")
            if piece.strip()
        ]

    try:
        parsed = urlparse(url)
    except ValueError as error:
        return None, f"Malformed URL: {error}"

    if parsed.scheme not in ("http", "https"):
        return None, f"Blocked scheme: {parsed.scheme!r}"

    hostname = parsed.hostname
    if not hostname:
        return None, "No hostname in URL"

    try:
        results = socket.getaddrinfo(hostname, None, socket.AF_UNSPEC, socket.SOCK_STREAM)
        ips = list(dict.fromkeys(ipaddress.ip_address(result[4][0]) for result in results))
    except Exception as error:
        return None, f"DNS resolution failed for {hostname!r}: {error}"
    if not ips:
        return None, f"No address for {hostname!r}"

    allowed = []
    for network in allowed_private_ranges:
        try:
            allowed.append(ipaddress.ip_network(network, strict=False))
        except ValueError as error:
            return None, f"Malformed allowed range {network!r}: {error}"

    for ip in ips:
        candidates = [ip]
        embedded = _embedded(ip)
        if embedded is not None:
            candidates.append(embedded)
        on_an_allowed_network = any(
            candidate in network for candidate in candidates for network in allowed
        )
        for candidate in candidates:
            refusal = _refusal(candidate, on_an_allowed_network)
            if refusal:
                return None, refusal

    return str(next((ip for ip in ips if ip.version == 4), ips[0])), ""


def is_url_safe(url: str, *, allowed_private_ranges: Optional[Iterable[str]] = None) -> Tuple[bool, str]:
    address, reason = checked_address(url, allowed_private_ranges=allowed_private_ranges)
    return address is not None, reason
