"""Bind-address validation, conflict matching, and local interface IP discovery (stdlib only)."""

from __future__ import annotations

import ipaddress
import socket
from typing import Any

_TAILSCALE_NET = ipaddress.ip_network("100.64.0.0/10")
_BENCHMARK_NET = ipaddress.ip_network("198.18.0.0/15")
_RFC1918_NETS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
)


def normalize_bind_address(raw: Any) -> str | None:
    """Validate and canonicalize an IPv4/IPv6 bind address literal (no hostnames or zone IDs)."""
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned or len(cleaned) > 64 or "%" in cleaned or "/" in cleaned:
        return None
    try:
        addr = ipaddress.ip_address(cleaned)
    except ValueError:
        return None
    if addr.is_multicast:
        return None
    return str(addr)


def is_ipv6_address(bind_address: str) -> bool:
    try:
        return isinstance(ipaddress.ip_address(bind_address), ipaddress.IPv6Address)
    except ValueError:
        return False


def probe_host_for(bind_address: str) -> str:
    """Resolve the local connection target for health probing a bound listener."""
    normalized = normalize_bind_address(bind_address)
    if normalized == "0.0.0.0":
        return "127.0.0.1"
    if normalized == "::":
        return "::1"
    return normalized or "127.0.0.1"


def _canonical_v4_or_v6(
    raw: str,
) -> tuple[int, str] | None:
    try:
        ip = ipaddress.ip_address(raw)
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return 4, str(ip.ipv4_mapped)
    return ip.version, str(ip)


def addrs_conflict(target_addr: str, listen_addr: str) -> bool:
    """Return True when a socket listening on listen_addr conflicts with binding target_addr."""
    tgt = _canonical_v4_or_v6(target_addr)
    lst = _canonical_v4_or_v6(listen_addr)
    if tgt is None or lst is None:
        return False
    t_ver, t_ip = tgt
    l_ver, l_ip = lst
    if t_ver == 4 and l_ver == 4:
        return t_ip == "0.0.0.0" or l_ip == "0.0.0.0" or t_ip == l_ip
    if t_ver == 6 and l_ver == 6:
        return t_ip == "::" or l_ip == "::" or t_ip == l_ip
    # Dual-stack IPv6 wildcard (`::`) may also cover IPv4 listeners on some OSes.
    if l_ver == 6 and l_ip == "::":
        return True
    return t_ver == 6 and t_ip == "::" and l_ver == 4 and l_ip == "0.0.0.0"


def _primary_route_ipv4() -> str | None:
    for probe_ip in ("192.0.2.1", "10.255.255.255"):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.connect((probe_ip, 80))
                local_ip = sock.getsockname()[0]
                if local_ip and not local_ip.startswith("127."):
                    return local_ip
        except OSError:
            continue
    return None


def detect_host_network_addresses() -> dict[str, list[str]]:
    """Return opaque local Tailscale and LAN IPv4 addresses without leaking host paths."""
    raw_ips: set[str] = set()
    primary = _primary_route_ipv4()
    if primary:
        raw_ips.add(primary)
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip_str = info[4][0]
            if isinstance(ip_str, str):
                raw_ips.add(ip_str)
    except OSError:
        pass

    tailscale: list[str] = []
    lan: list[str] = []
    for ip_str in sorted(raw_ips):
        try:
            addr = ipaddress.IPv4Address(ip_str)
        except ValueError:
            continue
        if addr.is_loopback or addr.is_link_local or addr.is_multicast or addr.is_unspecified:
            continue
        if addr in _BENCHMARK_NET:
            continue
        if addr in _TAILSCALE_NET:
            tailscale.append(str(addr))
        elif any(addr in net for net in _RFC1918_NETS):
            lan.append(str(addr))

    # Prefer real host IPs over `.1` virtual adapter gateways (VMware/WSL/Hyper-V).
    lan.sort(key=lambda ip: (ip.endswith(".1"), ip))
    if primary and primary in lan:
        lan.remove(primary)
        lan.insert(0, primary)
    return {
        "tailscale_ips": tailscale[:8],
        "lan_ips": lan[:8],
    }
