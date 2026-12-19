import http.client
import socket


def probe(bind_address: str, port: int, spec: dict | None) -> str:
    if (
        not spec
        or bind_address not in ("127.0.0.1", "::1")
        or type(port) is not int
        or not 1 <= port <= 65535
    ):
        return "UNKNOWN"
    timeout = min(5, max(1, spec.get("timeout_seconds", 2)))
    try:
        if spec["kind"] == "TCP":
            with socket.create_connection((bind_address, port), timeout):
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
        client = http.client.HTTPConnection(bind_address, port, timeout=timeout)
        try:
            client.request("GET", path)
            return (
                "HEALTHY" if 200 <= client.getresponse().status < 300 else "UNHEALTHY"
            )
        finally:
            client.close()
    except (OSError, http.client.HTTPException):
        return "UNHEALTHY"
