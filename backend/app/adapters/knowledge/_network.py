"""Shared DNS-pinned SSRF guards and bounded streaming HTTP helpers for knowledge connectors."""

from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urlsplit

import httpx

from app.core.errors import ServiceError
from app.core.security_guards import resolve_endpoint


def validate_and_pin_http_url(
    url: str, *, allow_local_or_private: bool
) -> tuple[str, str]:
    """Validate an HTTP(S) base URL and return (normalized_base_url, pinned_ip).

    - When allow_local_or_private is False: only global public IPs are permitted.
    - When allow_local_or_private is True: loopback & RFC1918 private IPs are also
      permitted for authorized local/intranet development services, while link-local
      (169.254.0.0/16 cloud metadata, fe80::/10), multicast, unspecified, reserved,
      and URL-embedded credentials remain strictly blocked.
    """
    cleaned = url.strip().rstrip("/")
    try:
        pinned_ip = resolve_endpoint(
            cleaned,
            allow_operator_local=allow_local_or_private,
            allow_benchmark_fakeip=False,
        )
    except ValueError as exc:
        raise ServiceError(
            422,
            "DISALLOWED_KNOWLEDGE_ENDPOINT",
            f"Knowledge endpoint rejected by SSRF/network policy: {exc}",
        ) from None
    return cleaned, pinned_ip


def validate_and_pin_tcp_host(
    host: str, port: int, *, allow_local_or_private: bool
) -> str:
    """Resolve and validate a TCP host:port (e.g. MySQL) and return the pinned IP."""
    cleaned = host.strip()
    if (
        not cleaned
        or any(ch.isspace() or ch in "/\\:@?#" for ch in cleaned)
        or not (1 <= port <= 65535)
    ):
        raise ServiceError(
            422, "DISALLOWED_KNOWLEDGE_ENDPOINT", "Invalid knowledge host or port"
        )
    try:
        addresses = socket.getaddrinfo(cleaned, port, type=socket.SOCK_STREAM)
    except OSError:
        raise ServiceError(
            502, "KNOWLEDGE_UNREACHABLE", "Knowledge host could not be resolved"
        ) from None
    if not addresses:
        raise ServiceError(
            502, "KNOWLEDGE_UNREACHABLE", "Knowledge host returned no addresses"
        )
    for addr in addresses:
        ip = ipaddress.ip_address(addr[4][0])
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        if (
            ip.is_link_local
            or ip.is_multicast
            or ip.is_unspecified
            or (ip.is_reserved and not ip.is_loopback)
            or not (
                ip.is_global
                or (allow_local_or_private and (ip.is_private or ip.is_loopback))
            )
        ):
            raise ServiceError(
                422,
                "DISALLOWED_KNOWLEDGE_ENDPOINT",
                "Destination IP is disallowed by SSRF policy (authorize allow_local_or_private_network for local/intranet services)",
            )
    return str(addresses[0][4][0])


class PinnedKnowledgeTransport(httpx.HTTPTransport):
    """Connect directly to a pre-validated IP while preserving Host header and TLS SNI."""

    def __init__(self, pinned_ip: str):
        super().__init__(trust_env=False)
        self.pinned_ip = pinned_ip

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        headers = request.headers.copy()
        headers["Host"] = request.url.netloc.decode("ascii")
        if "User-Agent" not in headers or headers["User-Agent"].startswith("python-httpx/"):
            headers["User-Agent"] = "AgentOpsFlow-Knowledge/1.6"
        pinned = httpx.Request(
            method=request.method,
            url=request.url.copy_with(host=self.pinned_ip),
            headers=headers,
            stream=request.stream,
            extensions={**request.extensions, "sni_hostname": request.url.host},
        )
        return super().handle_request(pinned)


def make_pinned_client(
    pinned_ip: str, timeout_seconds: float
) -> httpx.Client:
    return httpx.Client(
        transport=PinnedKnowledgeTransport(pinned_ip),
        timeout=httpx.Timeout(timeout_seconds),
        follow_redirects=False,
    )


def read_bounded_bytes(response: httpx.Response, max_bytes: int) -> tuple[bytes, bool]:
    """Stream response bytes up to max_bytes without buffering unbounded payloads."""
    buf = bytearray()
    truncated = False
    for chunk in response.iter_bytes(chunk_size=16384):
        if len(buf) + len(chunk) > max_bytes:
            remaining = max(0, max_bytes - len(buf))
            if remaining:
                buf.extend(chunk[:remaining])
            truncated = True
            break
        buf.extend(chunk)
    return bytes(buf), truncated


def safe_endpoint_label(url: str) -> str:
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    port = f":{parsed.port}" if parsed.port else ""
    return f"{parsed.scheme}://{host}{port}{parsed.path}"
