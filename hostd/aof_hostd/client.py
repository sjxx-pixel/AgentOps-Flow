import base64
import ctypes
from ctypes import wintypes
import http.client
import json
import secrets
import socket
import struct
import time
from urllib.parse import urlsplit

from .config import Config, loopback

_LEN_STRUCT = struct.Struct(">I")
_MAX_FRAME = 16 * 1024 * 1024
_GENERIC_RW = 0x80000000 | 0x40000000
_OPEN_EXISTING = 3
_INVALID_HANDLE = ctypes.c_void_p(-1).value
_ERROR_PIPE_BUSY = 231


class RequestError(Exception):
    def __init__(self, status, message: str = ""):
        self.status = status
        self.message = message
        detail = f": {message}" if message else ""
        super().__init__(f"Control Plane HTTP {status}{detail}")


def _win32_kernel32():
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.WaitNamedPipeW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD]
    kernel32.WaitNamedPipeW.restype = wintypes.BOOL
    kernel32.WriteFile.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    ]
    kernel32.WriteFile.restype = wintypes.BOOL
    kernel32.ReadFile.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    ]
    kernel32.ReadFile.restype = wintypes.BOOL
    kernel32.FlushFileBuffers.argtypes = [wintypes.HANDLE]
    kernel32.FlushFileBuffers.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    return kernel32


def _decode_ipc_frame(raw_body: bytes) -> dict:
    if not raw_body:
        raise OSError("Empty IPC response frame")
    try:
        parsed = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise OSError(f"Malformed IPC response frame: {exc}") from exc
    if not isinstance(parsed, dict):
        raise OSError("Unexpected IPC response frame type")
    return parsed


def _win32_pipe_exchange(pipe_name: str, packet: bytes, timeout: float) -> dict:
    kernel32 = _win32_kernel32()
    deadline = time.monotonic() + timeout
    while True:
        handle = kernel32.CreateFileW(
            pipe_name, _GENERIC_RW, 0, None, _OPEN_EXISTING, 0, None
        )
        if handle != _INVALID_HANDLE:
            break
        err = ctypes.get_last_error()
        if err == _ERROR_PIPE_BUSY and time.monotonic() < deadline:
            kernel32.WaitNamedPipeW(pipe_name, 250)
            continue
        raise OSError(f"Cannot connect to desktop pipe '{pipe_name}' (winerr={err})")
    try:
        written = wintypes.DWORD(0)
        view = memoryview(packet)
        sent = 0
        while sent < len(packet):
            seg = view[sent:].tobytes()
            if not kernel32.WriteFile(handle, seg, len(seg), ctypes.byref(written), None) or not written.value:
                raise OSError("Named pipe write failed")
            sent += written.value
        kernel32.FlushFileBuffers(handle)

        def _read_exact(n: int) -> bytes:
            out = bytearray()
            while len(out) < n:
                rem = n - len(out)
                buf = ctypes.create_string_buffer(rem)
                rd = wintypes.DWORD(0)
                if not kernel32.ReadFile(handle, buf, rem, ctypes.byref(rd), None) or not rd.value:
                    raise OSError("Named pipe closed")
                out.extend(buf.raw[: rd.value])
            return bytes(out)

        (length,) = _LEN_STRUCT.unpack(_read_exact(4))
        if length == 0:
            raise OSError("Empty IPC response frame")
        if length > _MAX_FRAME:
            raise OSError("IPC response frame too large")
        return _decode_ipc_frame(_read_exact(length))
    finally:
        kernel32.CloseHandle(handle)


def _unix_sock_exchange(sock_path: str, packet: bytes, timeout: float) -> dict:
    af_unix = getattr(socket, "AF_UNIX", None)
    if af_unix is None:
        raise OSError("AF_UNIX not available")
    conn = socket.socket(af_unix, socket.SOCK_STREAM)
    conn.settimeout(timeout)
    try:
        conn.connect(sock_path)
        conn.sendall(packet)
        header = bytearray()
        while len(header) < 4:
            chunk = conn.recv(4 - len(header))
            if not chunk:
                raise OSError("Unix socket closed")
            header.extend(chunk)
        (length,) = _LEN_STRUCT.unpack(bytes(header))
        if length == 0:
            raise OSError("Empty IPC response frame")
        if length > _MAX_FRAME:
            raise OSError("IPC response frame too large")
        body = bytearray()
        while len(body) < length:
            chunk = conn.recv(length - len(body))
            if not chunk:
                raise OSError("Unix socket closed")
            body.extend(chunk)
        return _decode_ipc_frame(bytes(body))
    finally:
        conn.close()


def _ipc_request(
    endpoint: str,
    method: str,
    full_path: str,
    headers: dict[str, str],
    body_bytes: bytes | None,
    timeout: float = 5.0,
) -> tuple[int, bytes]:
    frame = {
        "method": method,
        "path": full_path,
        "headers": headers,
        "body_b64": base64.b64encode(body_bytes).decode("ascii") if body_bytes else "",
        "stream": False,
    }
    raw_out = json.dumps(frame, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    packet = _LEN_STRUCT.pack(len(raw_out)) + raw_out
    resp = (
        _win32_pipe_exchange(endpoint[len("pipe://") :], packet, timeout)
        if endpoint.startswith("pipe://")
        else _unix_sock_exchange(endpoint[len("unix://") :], packet, timeout)
    )
    try:
        status = int(resp.get("status", 500))
        payload = base64.b64decode(resp.get("body_b64") or "")
    except (TypeError, ValueError) as exc:
        raise OSError(f"Malformed IPC response payload: {exc}") from exc
    return status, payload


def _parse_error_message(raw: bytes) -> str:
    try:
        parsed = json.loads(raw[:2048]) if raw else {}
        if isinstance(parsed, dict) and isinstance(parsed.get("error"), dict):
            return str(parsed["error"].get("message", ""))
    except ValueError:
        pass
    return ""


class Client:
    def __init__(self, config: Config):
        self.config = config

    def _auth_headers(self, path: str, content_type: str) -> dict[str, str]:
        data = self.config.data
        headers = {"Content-Type": content_type}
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
        return headers

    def _send(
        self,
        method: str,
        path: str,
        body_bytes: bytes | None,
        headers: dict[str, str],
        *,
        timeout: float = 5.0,
    ):
        endpoint = loopback(self.config.data["control_plane_url"])
        full_path = "/api/v1/local-workspace/companion" + path
        if endpoint.startswith(("pipe://", "unix://")):
            status, raw = _ipc_request(
                endpoint, method, full_path, headers, body_bytes, timeout=timeout
            )
            if not 200 <= status < 300:
                raise RequestError(status, _parse_error_message(raw))
            return json.loads(raw) if raw else None

        origin = urlsplit(endpoint)
        client = http.client.HTTPConnection(origin.hostname, origin.port, timeout=timeout)
        try:
            client.request(method, full_path, body_bytes, headers)
            response = client.getresponse()
            if not 200 <= response.status < 300:
                raise RequestError(response.status, _parse_error_message(response.read(2048)))
            raw = response.read()
            return json.loads(raw) if raw else None
        finally:
            client.close()

    def request(self, path: str, body: dict | None = None, *, timeout: float = 5.0):
        headers = self._auth_headers(path, "application/json")
        method = "GET" if body is None else "POST"
        body_bytes = json.dumps(body).encode() if body is not None else None
        return self._send(method, path, body_bytes, headers, timeout=timeout)

    def upload_bytes(
        self,
        path: str,
        data: bytes,
        *,
        extra_headers: dict[str, str] | None = None,
        timeout: float = 30.0,
    ):
        headers = self._auth_headers(path, "application/octet-stream")
        if extra_headers:
            headers.update(extra_headers)
        return self._send("POST", path, data, headers, timeout=timeout)
