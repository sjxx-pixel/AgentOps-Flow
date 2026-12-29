import http.client
import socket

from .network_addrs import normalize_bind_address, probe_host_for


def probe(bind_address: str, port: int, spec: dict | None) -> str:
    normalized = normalize_bind_address(bind_address)
    if (
        not spec
        or normalized is None
        or type(port) is not int
        or not 1 <= port <= 65535
    ):
        return "UNKNOWN"
    target_host = probe_host_for(normalized)
    timeout = min(5, max(1, spec.get("timeout_seconds", 2)))
    try:
        if spec["kind"] == "TCP":
            with socket.create_connection((target_host, port), timeout):
                return "HEALTHY"
        path = spec.get("path", "/health")
        if (
            spec["kind"] != "HTTP"
            or not path
            or not path.startswith("/")
            or path.startswith("//")
            or "://" in path
            or "\\" in path
            or any(not 33 <= ord(c) <= 126 for c in path)
        ):
            return "UNKNOWN"
        client = http.client.HTTPConnection(target_host, port, timeout=timeout)
        try:
            client.request("GET", path)
            return (
                "HEALTHY" if 200 <= client.getresponse().status < 300 else "UNHEALTHY"
            )
        finally:
            client.close()
    except (OSError, http.client.HTTPException):
        return "UNHEALTHY"
