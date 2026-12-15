import hashlib
import ipaddress
import json
import re
import socket
from pathlib import Path, PureWindowsPath
from urllib.parse import urlsplit


GIT_FAKEIP_HOSTS = frozenset({"github.com", "api.github.com", "gitee.com"})
BENCHMARK_FAKEIP = ipaddress.IPv4Network("198.18.0.0/15")


def validate_outbound_url(
    url: str, allow_operator_local: bool = False, *, allow_benchmark_fakeip: bool = False
) -> str:
    resolve_endpoint(
        url, allow_operator_local, allow_benchmark_fakeip=allow_benchmark_fakeip
    )
    return url


def resolve_endpoint(
    url: str, allow_operator_local: bool = False, *, allow_benchmark_fakeip: bool = False
) -> str:
    parsed = urlsplit(url)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
        or parsed.query
        or "\\" in url
        or any(ord(c) < 33 or ord(c) == 127 for c in url)
    ):
        raise ValueError("Invalid endpoint")
    try:
        addresses = socket.getaddrinfo(
            parsed.hostname,
            parsed.port or (443 if parsed.scheme == "https" else 80),
            type=socket.SOCK_STREAM,
        )
    except OSError:
        raise ValueError("Unresolvable endpoint") from None
    for addr in addresses:
        ip = ipaddress.ip_address(addr[4][0])
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        if ip in BENCHMARK_FAKEIP:
            if (
                allow_benchmark_fakeip
                and parsed.scheme == "https"
                and parsed.hostname in GIT_FAKEIP_HOSTS
            ):
                continue
            raise ValueError("Disallowed destination")
        if (
            ip.is_link_local
            or ip.is_multicast
            or ip.is_unspecified
            or (ip.is_reserved and not ip.is_loopback)
            or not (
                ip.is_global
                or allow_operator_local
                and not allow_benchmark_fakeip
                and (ip.is_private or ip.is_loopback)
            )
        ):
            raise ValueError("Disallowed destination")
    if not addresses:
        raise ValueError("Unresolvable endpoint")
    return str(addresses[0][4][0])


def jail_path(root: Path, relative: str) -> Path:
    parts = PureWindowsPath(relative)
    if (
        not parts.parts
        or parts.anchor
        or any(
            part == ".."
            or part.endswith((" ", "."))
            or re.search(r'[:*?"<>|\x00-\x1f]', part)
            or re.fullmatch(
                r"(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|COM[1-9¹²³]|LPT[1-9¹²³])(?:\..*)?",
                part,
                re.I,
            )
            for part in parts.parts
        )
    ):
        raise ValueError("Invalid relative path")
    target = root.joinpath(*parts.parts).resolve()
    if not target.is_relative_to(root.resolve()):
        raise ValueError("Path escapes storage root")
    return target


def canonical_digest(payload: object) -> str:
    raw = json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
        allow_nan=False,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def controller_identity(url: str) -> str:
    """Normalize scheme/hostname while preserving case-sensitive context paths."""
    raw = url.strip()
    parts = urlsplit(raw)
    if not parts.scheme or not parts.hostname:
        return hashlib.sha256(raw.rstrip("/").encode("utf-8")).hexdigest()
    scheme = parts.scheme.lower()
    host = parts.hostname.lower()
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    port = parts.port
    default_port = 80 if scheme == "http" else (443 if scheme == "https" else None)
    netloc = f"{host}:{port}" if port is not None and port != default_port else host
    path = parts.path.rstrip("/")
    canonical = f"{scheme}://{netloc}{path}"
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
