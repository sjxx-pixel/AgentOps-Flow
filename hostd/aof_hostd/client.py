import http.client
import json
import secrets
import time
from urllib.parse import urlsplit

from .config import Config, loopback


class RequestError(Exception):
    def __init__(self, status, message: str = ""):
        self.status = status
        self.message = message
        detail = f": {message}" if message else ""
        super().__init__(f"Control Plane HTTP {status}{detail}")


class Client:
    def __init__(self, config: Config):
        self.config = config

    def request(self, path: str, body: dict | None = None):
        data = self.config.data
        origin = urlsplit(loopback(data["control_plane_url"]))
        headers = {"Content-Type": "application/json"}
        if path != "/pair":
            if not data["device_key_id"] or not data["device_secret"]:
                raise ValueError("PAIR_FIRST")
            headers.update(
                {
                    "Authorization": f"Bearer {data['device_key_id']}.{data['device_secret']}",
                    "X-AOF-Timestamp": str(int(time.time())),
                    "X-AOF-Nonce": secrets.token_urlsafe(24),
                }
            )
        client = http.client.HTTPConnection(origin.hostname, origin.port, timeout=5)
        try:
            client.request(
                "GET" if body is None else "POST",
                "/api/v1/local-workspace/companion" + path,
                json.dumps(body).encode() if body is not None else None,
                headers,
            )
            response = client.getresponse()
            if not 200 <= response.status < 300:
                err_raw = response.read(2048)
                err_msg = ""
                try:
                    parsed = json.loads(err_raw) if err_raw else {}
                    if isinstance(parsed, dict) and isinstance(parsed.get("error"), dict):
                        err_msg = str(parsed["error"].get("message", ""))
                except ValueError:
                    pass
                raise RequestError(response.status, err_msg)
            raw = response.read()
            return json.loads(raw) if raw else None
        finally:
            client.close()
