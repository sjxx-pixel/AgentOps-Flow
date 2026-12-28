from base64 import b64decode
from dataclasses import dataclass
import hashlib
import ipaddress
import json
import os
from pathlib import Path, PureWindowsPath
import re
import socket
from urllib.parse import urlsplit

from cryptography import x509
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    load_pem_private_key,
    load_ssh_private_key,
)


GIT_FAKEIP_HOSTS = frozenset({"github.com", "api.github.com", "gitee.com"})
BENCHMARK_FAKEIP = ipaddress.IPv4Network("198.18.0.0/15")

HOST_NOT_ALLOWED = "HOST_NOT_ALLOWED"
UNRESOLVABLE_ENDPOINT = "UNRESOLVABLE_ENDPOINT"
INVALID_ENDPOINT = "INVALID_ENDPOINT"
SECRET_FILE_DETECTED = "SECRET_FILE_DETECTED"

IPV4_THIS_NETWORK = ipaddress.IPv4Network("0.0.0.0/8")
IPV4_BROADCAST = ipaddress.IPv4Address("255.255.255.255")
ALIBABA_METADATA_IP = ipaddress.IPv4Address("100.100.100.200")

PRIVATE_ALLOWLISTABLE_NETWORKS: tuple[
    ipaddress.IPv4Network | ipaddress.IPv6Network, ...
] = (
    ipaddress.IPv4Network("10.0.0.0/8"),
    ipaddress.IPv4Network("172.16.0.0/12"),
    ipaddress.IPv4Network("192.168.0.0/16"),
    ipaddress.IPv6Network("fc00::/7"),
)

UNCONDITIONALLY_DENIED_NETWORKS: tuple[
    ipaddress.IPv4Network | ipaddress.IPv6Network, ...
] = (
    ipaddress.IPv4Network("127.0.0.0/8"),
    ipaddress.IPv4Network("169.254.0.0/16"),
    ipaddress.IPv4Network("100.100.100.200/32"),
    ipaddress.IPv4Network("0.0.0.0/8"),
    ipaddress.IPv4Network("224.0.0.0/4"),
    ipaddress.IPv4Network("240.0.0.0/4"),
    ipaddress.IPv4Network("255.255.255.255/32"),
    ipaddress.IPv6Network("::1/128"),
    ipaddress.IPv6Network("fe80::/10"),
    ipaddress.IPv6Network("ff00::/8"),
    ipaddress.IPv6Network("::/128"),
)

UNCONDITIONALLY_DENIED_HOSTS = frozenset(
    {
        "localhost",
        "metadata.google.internal",
        "metadata.goog",
        "backend",
        "frontend",
        "jenkins-controller",
        "worker-fetch-proxy",
        "host.docker.internal",
        "gateway.docker.internal",
    }
)
UNCONDITIONALLY_DENIED_HOST_PREFIXES = ("jenkins-agent-",)
UNCONDITIONALLY_DENIED_HOST_SUFFIXES = (".localhost",)

INFRA_DENIED_PORTS = frozenset(
    {2375, 2376, 5432, 3306, 6379, 27017, 11211, 6443, 2379, 2380}
)
CONTROL_PLANE_DENIED_PORTS = frozenset({18000, 18080, 15173, 19000, 18099})
DENIED_PRIVATE_PORTS = INFRA_DENIED_PORTS | CONTROL_PLANE_DENIED_PORTS
DEFAULT_GIT_PORTS: dict[str, int] = {"https": 443, "http": 80, "ssh": 22}

MAX_KNOWN_HOSTS_BYTES = 64 * 1024
MAX_CA_BUNDLE_BYTES = 128 * 1024
MAX_CA_CERT_COUNT = 64
MAX_SSH_KEY_BYTES = 64 * 1024

_DNS_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_SSH_USERNAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,63}$")
_SCP_GIT_RE = re.compile(
    r"^(?P<user>[A-Za-z0-9_][A-Za-z0-9._-]{0,63})@"
    r"(?P<host>(?:\[[0-9A-Fa-f:]+\]|[A-Za-z0-9](?:[A-Za-z0-9.-]{0,252}[A-Za-z0-9])?)):"
    r"(?P<path>[^:\s]+)$"
)
_BRACKETED_IPV6_RE = re.compile(r"^\[(?P<ip>[0-9a-fA-F:]+)\](?::(?P<port>\d{1,5}))?$")
_UNSAFE_URL_CHARS = frozenset("\"'`$;&|<>(){}\\")
_KNOWN_HOST_KEY_TYPES = frozenset(
    {
        "ssh-ed25519",
        "ssh-rsa",
        "ssh-dss",
        "ecdsa-sha2-nistp256",
        "ecdsa-sha2-nistp384",
        "ecdsa-sha2-nistp521",
        "sk-ssh-ed25519@openssh.com",
        "sk-ecdsa-sha2-nistp256@openssh.com",
    }
)


class GitEndpointError(ValueError):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


@dataclass(frozen=True)
class GitNetworkPolicy:
    allowed_hosts: tuple[str, ...] = ()
    allow_insecure_http_hosts: tuple[str, ...] = ()
    ssh_known_hosts: str | None = None
    ca_bundle_pem: str | None = None
    allow_private_networks: bool = True
    blocked_endpoints: tuple[tuple[str, int], ...] = ()


def validate_outbound_url(
    url: str,
    allow_operator_local: bool = False,
    *,
    allow_benchmark_fakeip: bool = False,
    model_endpoint: bool = False,
) -> str:
    resolve_endpoint(
        url,
        allow_operator_local,
        allow_benchmark_fakeip=allow_benchmark_fakeip,
        model_endpoint=model_endpoint,
    )
    return url


def resolve_endpoint(
    url: str,
    allow_operator_local: bool = False,
    *,
    allow_benchmark_fakeip: bool = False,
    model_endpoint: bool = False,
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
    # Only operator-selected HTTPS model hosts may use a TUN mapping.
    trusted_model = (
        model_endpoint
        and parsed.scheme == "https"
        and parsed.port in (None, 443)
        and re.fullmatch(r"[a-z0-9.-]+[.][a-z][a-z0-9-]*", parsed.hostname) is not None
        and parsed.hostname
        in {
            host.strip().lower() for host in os.getenv("LLM_FAKEIP_HOSTS", "").split(",")
        }
    )
    for addr in addresses:
        ip = _unwrap_ip(ipaddress.ip_address(addr[4][0]))
        if ip in BENCHMARK_FAKEIP:
            if trusted_model:
                continue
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
                and not trusted_model
                and not allow_benchmark_fakeip
                and (ip.is_private or ip.is_loopback)
            )
        ):
            raise ValueError("Disallowed destination")
    if not addresses:
        raise ValueError("Unresolvable endpoint")
    return str(addresses[0][4][0])


def _unwrap_ip(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def _is_unconditionally_denied_ip(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> bool:
    unwrapped = _unwrap_ip(ip)
    if (
        unwrapped.is_loopback
        or unwrapped.is_link_local
        or unwrapped.is_multicast
        or unwrapped.is_unspecified
        or unwrapped.is_reserved
    ):
        return True
    if isinstance(unwrapped, ipaddress.IPv4Address):
        return (
            unwrapped in IPV4_THIS_NETWORK
            or unwrapped == IPV4_BROADCAST
            or unwrapped == ALIBABA_METADATA_IP
        )
    return False


def _is_private_allowlistable_ip(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> bool:
    unwrapped = _unwrap_ip(ip)
    return any(
        unwrapped in net
        for net in PRIVATE_ALLOWLISTABLE_NETWORKS
        if unwrapped.version == net.version
    )


def _is_unconditionally_denied_host(host: str) -> bool:
    cleaned = host.strip().lower().rstrip(".")
    if not cleaned:
        return True
    if cleaned in UNCONDITIONALLY_DENIED_HOSTS:
        return True
    if any(cleaned.startswith(prefix) for prefix in UNCONDITIONALLY_DENIED_HOST_PREFIXES):
        return True
    if any(cleaned.endswith(suffix) for suffix in UNCONDITIONALLY_DENIED_HOST_SUFFIXES):
        return True
    try:
        parsed_ip = ipaddress.ip_address(cleaned)
    except ValueError:
        return False
    return _is_unconditionally_denied_ip(parsed_ip)


def _is_valid_hostname(host: str) -> bool:
    if not host or len(host) > 253 or host.endswith(".") or host.startswith("-"):
        return False
    return all(_DNS_LABEL_RE.fullmatch(label) is not None for label in host.split("."))


def _validate_git_path(raw_path: str) -> str:
    if "//" in raw_path:
        raise GitEndpointError(INVALID_ENDPOINT, "Invalid Git repository path")
    trimmed = raw_path.rstrip("/")
    if not trimmed or not trimmed.startswith("/") or len(trimmed) < 2:
        raise GitEndpointError(INVALID_ENDPOINT, "Git repository path is required")
    segments = trimmed.lstrip("/").split("/")
    if any(seg in {"", ".", ".."} for seg in segments):
        raise GitEndpointError(INVALID_ENDPOINT, "Invalid Git repository path")
    return trimmed


def _normalize_scp_git_url(url: str) -> str:
    if url.startswith(("/", "-")) or "ext::" in url.lower():
        raise GitEndpointError(INVALID_ENDPOINT, "Invalid Git repository URL")
    match = _SCP_GIT_RE.fullmatch(url)
    if match is None:
        raise GitEndpointError(INVALID_ENDPOINT, "Invalid Git repository URL")
    user = match.group("user")
    raw_host = match.group("host").lower()
    raw_path = match.group("path")
    if "//" in raw_path:
        raise GitEndpointError(INVALID_ENDPOINT, "Invalid Git repository path")
    if raw_host.startswith("["):
        try:
            ip = ipaddress.IPv6Address(raw_host[1:-1])
        except ValueError:
            raise GitEndpointError(INVALID_ENDPOINT, "Invalid Git host") from None
        host_part = f"[{ip}]"
    else:
        if not _is_valid_hostname(raw_host):
            raise GitEndpointError(INVALID_ENDPOINT, "Invalid Git host")
        host_part = raw_host
    rel_path = _validate_git_path("/" + raw_path.lstrip("/"))
    return f"ssh://{user}@{host_part}{rel_path}"


def normalize_git_url(url: str) -> str:
    if (
        not isinstance(url, str)
        or not url
        or len(url) > 2048
        or url.startswith("-")
        or any(ord(c) < 33 or ord(c) == 127 or c in _UNSAFE_URL_CHARS for c in url)
    ):
        raise GitEndpointError(INVALID_ENDPOINT, "Invalid Git repository URL")
    if "://" not in url:
        return _normalize_scp_git_url(url)
    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    if scheme not in DEFAULT_GIT_PORTS or not parsed.hostname or parsed.query or parsed.fragment:
        raise GitEndpointError(INVALID_ENDPOINT, "Unsupported or malformed Git URL")
    try:
        port = parsed.port
    except ValueError:
        raise GitEndpointError(INVALID_ENDPOINT, "Invalid Git URL port") from None
    if port is not None and not 1 <= port <= 65535:
        raise GitEndpointError(INVALID_ENDPOINT, "Invalid Git URL port")
    host = parsed.hostname.lower()
    if host.endswith(".") or host.startswith("-"):
        raise GitEndpointError(INVALID_ENDPOINT, "Invalid Git host")
    if ":" in host:
        try:
            host = str(ipaddress.IPv6Address(host))
        except ValueError:
            raise GitEndpointError(INVALID_ENDPOINT, "Invalid IPv6 host") from None
        host_part = f"[{host}]"
    else:
        if not _is_valid_hostname(host):
            raise GitEndpointError(INVALID_ENDPOINT, "Invalid Git host")
        host_part = host
    if scheme in {"http", "https"}:
        if parsed.username is not None or parsed.password is not None:
            raise GitEndpointError(
                INVALID_ENDPOINT, "Embedded credentials are not allowed in Git URLs"
            )
        user_part = ""
    else:
        if parsed.password is not None:
            raise GitEndpointError(
                INVALID_ENDPOINT, "Embedded passwords are not allowed in SSH Git URLs"
            )
        if parsed.username is not None:
            if not _SSH_USERNAME_RE.fullmatch(parsed.username):
                raise GitEndpointError(INVALID_ENDPOINT, "Invalid SSH username")
            user_part = f"{parsed.username}@"
        else:
            user_part = ""
    path = _validate_git_path(parsed.path)
    port_part = f":{port}" if (port is not None and port != DEFAULT_GIT_PORTS[scheme]) else ""
    return f"{scheme}://{user_part}{host_part}{port_part}{path}"


def _parse_port(port_str: str) -> int:
    if not port_str.isdigit():
        raise ValueError("Invalid port")
    port = int(port_str)
    if not 1 <= port <= 65535:
        raise ValueError("Port out of range")
    if port in DENIED_PRIVATE_PORTS:
        raise ValueError(f"Port {port} is unconditionally denied")
    return port


def _is_subnet_of_private(
    network: ipaddress.IPv4Network | ipaddress.IPv6Network,
) -> bool:
    if isinstance(network, ipaddress.IPv4Network):
        return any(
            isinstance(priv, ipaddress.IPv4Network) and network.subnet_of(priv)
            for priv in PRIVATE_ALLOWLISTABLE_NETWORKS
        )
    return any(
        isinstance(priv, ipaddress.IPv6Network) and network.subnet_of(priv)
        for priv in PRIVATE_ALLOWLISTABLE_NETWORKS
    )


def _validate_cidr_entry(entry: str) -> str:
    try:
        network = ipaddress.ip_network(entry, strict=True)
    except ValueError:
        raise ValueError(f"Invalid CIDR allowlist entry: {entry}") from None
    if network.prefixlen == 0:
        raise ValueError("Wildcard CIDR /0 is forbidden")
    for denied in UNCONDITIONALLY_DENIED_NETWORKS:
        if denied.version == network.version and network.overlaps(denied):
            raise ValueError(f"CIDR overlaps unconditionally denied network: {entry}")
    if not _is_subnet_of_private(network):
        raise ValueError("CIDR entries must be within RFC1918 or RFC4193 private ranges")
    return str(network)


def _split_allowlist_host_port(entry: str) -> tuple[str, int | None, bool]:
    if entry.startswith("["):
        match = _BRACKETED_IPV6_RE.fullmatch(entry)
        if match is None:
            raise ValueError(f"Invalid IPv6 allowlist entry: {entry}")
        ip = _unwrap_ip(ipaddress.IPv6Address(match.group("ip")))
        port = _parse_port(match.group("port")) if match.group("port") else None
        return str(ip), port, isinstance(ip, ipaddress.IPv6Address)
    if entry.count(":") > 1:
        ip = _unwrap_ip(ipaddress.IPv6Address(entry))
        return str(ip), None, isinstance(ip, ipaddress.IPv6Address)
    if ":" in entry:
        host_part, port_str = entry.rsplit(":", 1)
        return host_part, _parse_port(port_str), False
    return entry, None, False


def validate_git_allowlist_entry(raw: str) -> str:
    if not isinstance(raw, str):
        raise ValueError("Allowlist entry must be a string")
    entry = raw.strip().lower()
    if (
        not entry
        or len(entry) > 260
        or "://" in entry
        or any(ord(c) < 33 or ord(c) == 127 for c in entry)
    ):
        raise ValueError(f"Invalid allowlist entry: {raw!r}")
    if "/" in entry:
        return _validate_cidr_entry(entry)
    host_part, port, is_ipv6 = _split_allowlist_host_port(entry)
    if not host_part or host_part in {"*", "*.*"}:
        raise ValueError("Unbounded wildcard host is forbidden")
    if host_part.startswith("*."):
        suffix = host_part[2:]
        if (
            "*" in suffix
            or "." not in suffix
            or not _is_valid_hostname(suffix)
            or _is_unconditionally_denied_host(suffix)
            or _is_unconditionally_denied_host(f"probe.{suffix}")
        ):
            raise ValueError(f"Invalid wildcard allowlist entry: {raw!r}")
        return f"{host_part}:{port}" if port is not None else host_part
    if "*" in host_part:
        raise ValueError(f"Invalid wildcard allowlist entry: {raw!r}")
    if _is_unconditionally_denied_host(host_part):
        raise ValueError(f"Host is unconditionally denied: {raw!r}")
    if not is_ipv6:
        try:
            ip = ipaddress.IPv4Address(host_part)
        except ValueError:
            if not _is_valid_hostname(host_part):
                raise ValueError(f"Invalid hostname in allowlist: {raw!r}") from None
        else:
            if _is_unconditionally_denied_ip(ip):
                raise ValueError(f"IP is unconditionally denied: {raw!r}")
            host_part = str(ip)
    if is_ipv6 and port is not None:
        return f"[{host_part}]:{port}"
    return f"{host_part}:{port}" if port is not None else host_part


def _entry_matches_target(
    entry: str,
    host: str,
    port: int,
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
    default_port: int,
) -> bool:
    if "/" in entry:
        network = ipaddress.ip_network(entry, strict=True)
        return ip.version == network.version and ip in network and port == default_port
    entry_host, entry_port, _ = _split_allowlist_host_port(entry)
    expected_port = entry_port if entry_port is not None else default_port
    if port != expected_port:
        return False
    if entry_host.startswith("*."):
        suffix = entry_host[2:]
        return host.endswith(f".{suffix}") and host != suffix
    try:
        entry_ip = _unwrap_ip(ipaddress.ip_address(entry_host))
    except ValueError:
        return host == entry_host
    return host == entry_host or ip == entry_ip


def _check_git_ip(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
    host: str,
    port: int,
    scheme: str,
    policy: GitNetworkPolicy,
    *,
    allow_benchmark_fakeip: bool,
) -> str:
    unwrapped = _unwrap_ip(ip)
    default_port = DEFAULT_GIT_PORTS[scheme]
    if _is_unconditionally_denied_ip(unwrapped):
        raise GitEndpointError(HOST_NOT_ALLOWED, "Destination IP is unconditionally denied")
    if isinstance(unwrapped, ipaddress.IPv4Address) and unwrapped in BENCHMARK_FAKEIP:
        if (
            allow_benchmark_fakeip
            and scheme == "https"
            and host in GIT_FAKEIP_HOSTS
            and port == 443
        ):
            return str(unwrapped)
        raise GitEndpointError(HOST_NOT_ALLOWED, "Disallowed destination")
    if _is_private_allowlistable_ip(unwrapped):
        if not policy.allow_private_networks:
            raise GitEndpointError(HOST_NOT_ALLOWED, "Private Git networks are disabled")
        if port in DENIED_PRIVATE_PORTS:
            raise GitEndpointError(HOST_NOT_ALLOWED, "Destination port is denied on private networks")
        if not any(
            _entry_matches_target(entry, host, port, unwrapped, default_port)
            for entry in policy.allowed_hosts
        ):
            raise GitEndpointError(
                HOST_NOT_ALLOWED,
                "Private Git host is not in workspace allowed_hosts",
            )
        if scheme == "http" and not any(
            _entry_matches_target(entry, host, port, unwrapped, default_port)
            for entry in policy.allow_insecure_http_hosts
        ):
            raise GitEndpointError(
                HOST_NOT_ALLOWED,
                "Plaintext HTTP is not allowed for this host",
            )
        return str(unwrapped)
    if unwrapped.is_global:
        if scheme == "http":
            raise GitEndpointError(
                HOST_NOT_ALLOWED,
                "Plaintext HTTP is forbidden on public networks",
            )
        return str(unwrapped)
    raise GitEndpointError(HOST_NOT_ALLOWED, "Disallowed destination")


def _normalize_blocked_endpoints(
    endpoints: tuple[tuple[str, int], ...],
) -> frozenset[tuple[str, int]]:
    normalized: set[tuple[str, int]] = set()
    for raw_host, port in endpoints:
        cleaned = raw_host.strip().lower().strip("[]")
        try:
            cleaned = str(_unwrap_ip(ipaddress.ip_address(cleaned)))
        except ValueError:
            pass
        normalized.add((cleaned, port))
    return frozenset(normalized)


def resolve_git_endpoint(
    url: str,
    policy: GitNetworkPolicy | None = None,
    *,
    allow_benchmark_fakeip: bool = False,
) -> str:
    effective = policy or GitNetworkPolicy()
    normalized = normalize_git_url(url)
    parsed = urlsplit(normalized)
    scheme = parsed.scheme
    host = (parsed.hostname or "").lower()
    port = parsed.port or DEFAULT_GIT_PORTS[scheme]
    if _is_unconditionally_denied_host(host):
        raise GitEndpointError(HOST_NOT_ALLOWED, "Destination host is unconditionally denied")
    blocked_endpoints = _normalize_blocked_endpoints(effective.blocked_endpoints)
    if (host, port) in blocked_endpoints:
        raise GitEndpointError(HOST_NOT_ALLOWED, "Destination conflicts with a blocked service")
    try:
        addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        raise GitEndpointError(UNRESOLVABLE_ENDPOINT, "Unresolvable endpoint") from None
    if not addresses:
        raise GitEndpointError(UNRESOLVABLE_ENDPOINT, "Unresolvable endpoint")
    pinned: str | None = None
    for addr in addresses:
        raw_ip = str(addr[4][0]).split("%", 1)[0]
        checked = _check_git_ip(
            ipaddress.ip_address(raw_ip),
            host,
            port,
            scheme,
            effective,
            allow_benchmark_fakeip=allow_benchmark_fakeip,
        )
        if (checked.lower(), port) in blocked_endpoints:
            raise GitEndpointError(
                HOST_NOT_ALLOWED, "Destination conflicts with a blocked service"
            )
        if pinned is None:
            pinned = checked
    if pinned is None:
        raise GitEndpointError(UNRESOLVABLE_ENDPOINT, "Unresolvable endpoint")
    return pinned


def validate_ssh_known_hosts(raw: str) -> str:
    if not isinstance(raw, str) or "\x00" in raw:
        raise ValueError("Invalid ssh_known_hosts content")
    if len(raw.encode("utf-8")) > MAX_KNOWN_HOSTS_BYTES:
        raise ValueError("ssh_known_hosts exceeds 64 KiB limit")
    if any(ord(c) < 32 and c not in "\r\n\t" or ord(c) == 127 for c in raw):
        raise ValueError("ssh_known_hosts contains invalid control characters")
    cleaned_lines: list[str] = []
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = stripped.split()
        if len(parts) < 3:
            raise ValueError("Each ssh_known_hosts line must have host, key type, and base64 key")
        host_pattern, key_type, key_b64 = parts[0], parts[1], parts[2]
        if host_pattern.startswith(("@", "-")):
            raise ValueError("ssh_known_hosts markers (@cert-authority/@revoked) and leading '-' are forbidden")
        if key_type not in _KNOWN_HOST_KEY_TYPES:
            raise ValueError(f"Unsupported ssh_known_hosts key type: {key_type}")
        try:
            decoded = b64decode(key_b64.encode("ascii"), validate=True)
        except ValueError:
            raise ValueError("Invalid base64 key in ssh_known_hosts") from None
        if len(decoded) < 16:
            raise ValueError("Truncated key in ssh_known_hosts")
        cleaned_lines.append(" ".join(parts))
    if not cleaned_lines:
        raise ValueError("ssh_known_hosts must contain at least one valid host key entry")
    return "\n".join(cleaned_lines) + "\n"


def validate_ca_bundle_pem(raw: str) -> str:
    if not isinstance(raw, str) or "\x00" in raw:
        raise ValueError("Invalid ca_bundle_pem content")
    encoded = raw.encode("utf-8")
    if len(encoded) > MAX_CA_BUNDLE_BYTES:
        raise ValueError("ca_bundle_pem exceeds 128 KiB limit")
    if "PRIVATE KEY" in raw.upper():
        raise ValueError("ca_bundle_pem must contain X.509 certificates only, never private keys")
    try:
        certs = x509.load_pem_x509_certificates(encoded)
    except ValueError:
        raise ValueError("Invalid PEM X.509 certificate bundle") from None
    if not certs:
        raise ValueError("ca_bundle_pem must contain at least one X.509 certificate")
    if len(certs) > MAX_CA_CERT_COUNT:
        raise ValueError(f"ca_bundle_pem exceeds maximum of {MAX_CA_CERT_COUNT} certificates")
    return b"".join(cert.public_bytes(Encoding.PEM) for cert in certs).decode("ascii")


def validate_git_ssh_private_key(raw: str) -> str:
    if not isinstance(raw, str) or "\x00" in raw:
        raise ValueError("Invalid SSH private key")
    normalized = raw.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalized:
        raise ValueError("SSH private key cannot be empty")
    encoded = (normalized + "\n").encode("utf-8")
    if len(encoded) > MAX_SSH_KEY_BYTES:
        raise ValueError("SSH private key exceeds 64 KiB limit")
    try:
        if "BEGIN OPENSSH PRIVATE KEY" in normalized:
            load_ssh_private_key(encoded, password=None)
        else:
            load_pem_private_key(encoded, password=None)
    except TypeError:
        raise ValueError(
            "Passphrase-protected SSH keys are not supported for unattended Git checkout"
        ) from None
    except (ValueError, UnsupportedAlgorithm):
        raise ValueError("Invalid unencrypted OpenSSH/PEM private key") from None
    return normalized + "\n"


def extract_endpoint_host_port(url: str | None) -> tuple[str, int] | None:
    if not url or not isinstance(url, str):
        return None
    try:
        parsed = urlsplit(url.strip())
        if not parsed.hostname or parsed.scheme.lower() not in {"http", "https"}:
            return None
        default_port = 443 if parsed.scheme.lower() == "https" else 80
        port = parsed.port or default_port
    except ValueError:
        return None
    return parsed.hostname.lower(), port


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
