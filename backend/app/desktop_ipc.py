"""Zero-port local Desktop IPC server & client for AgentOpsFlow.

Runs the FastAPI ASGI application strictly over a local per-user IPC endpoint
with ZERO TCP ports bound by default:
- Windows: Named Pipe `\\\\.\\pipe\\agentopsflow-<uid_hash>` created with
  `PIPE_REJECT_REMOTE_CLIENTS` and an owner-only DACL (`D:(A;;GA;;;OW)`).
- Linux/POSIX: Unix Domain Socket (`0o600`) under `$XDG_RUNTIME_DIR` or
  `~/.local/share/agentopsflow/run/aof.sock`.

Wire protocol (shared identically by Python, Rust Tauri shell, `app.mcp`, and `hostd`):
- Each frame is a 4-byte unsigned big-endian length prefix (`<= 16 MiB`) + UTF-8 JSON.
- Request frame:
    {"method": "GET", "path": "/api/v1/...", "headers": {...}, "body_b64": "", "stream": false}
- Non-streaming response frame:
    {"type": "response", "status": 200, "headers": {...}, "body_b64": "..."}
- Streaming (SSE) response frames:
    {"type": "headers", "status": 200, "headers": {...}}
    {"type": "chunk", "data_b64": "..."}   (0..N times)
    {"type": "end"}
"""

from __future__ import annotations

import argparse
import asyncio
import base64
from collections.abc import Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import AsyncExitStack
import ctypes
from ctypes import wintypes
import getpass
import hashlib
import hmac
import ipaddress
import json
import os
from pathlib import Path
import queue
import secrets
import select
import signal
import socket
import struct
import sys
import threading
import time
from typing import Any
from urllib.parse import unquote

import httpx

MAX_IPC_FRAME_BYTES = 16 * 1024 * 1024
_MAX_STREAM_CHUNK_RAW_BYTES = 8 * 1024 * 1024
_STREAM_QUEUE_MAXSIZE = 64
_LENGTH_STRUCT = struct.Struct(">I")

# Win32 Named Pipe constants (only used when os.name == "nt")
_PIPE_ACCESS_DUPLEX = 0x00000003
_FILE_FLAG_FIRST_PIPE_INSTANCE = 0x00080000
_PIPE_TYPE_BYTE = 0x00000000
_PIPE_READMODE_BYTE = 0x00000000
_PIPE_WAIT = 0x00000000
_PIPE_REJECT_REMOTE_CLIENTS = 0x00000008
_PIPE_UNLIMITED_INSTANCES = 255
_PIPE_BUFFER_SIZE = 65536
_GENERIC_READ = 0x80000000
_GENERIC_WRITE = 0x40000000
_OPEN_EXISTING = 3
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
_ERROR_PIPE_CONNECTED = 535
_ERROR_PIPE_BUSY = 231
_ERROR_FILE_NOT_FOUND = 2
_ERROR_BROKEN_PIPE = 109
_ERROR_NO_DATA = 232
_ERROR_PIPE_NOT_CONNECTED = 233
_SDDL_REVISION_1 = 1
_OWNER_ONLY_SDDL = "D:(A;;GA;;;OW)"


class IPCTransportError(OSError):
    """Raised when the local desktop IPC endpoint is unreachable or broken."""


class IPCFrameTooLargeError(IPCTransportError):
    """Raised when an outgoing IPC JSON frame exceeds MAX_IPC_FRAME_BYTES."""


class _StreamDisconnected(Exception):
    """Internal signal raised inside ASGI send() when the IPC peer disconnects."""


_WORKER_FETCH_CONTROL_HEADER = "x-aof-desktop-control-token"
_WORKER_FETCH_DEFAULT_PORT = 18099


def _validate_worker_fetch_bind_host(host: str) -> str:
    raw = (host or "").strip()
    if raw in ("127.0.0.1", "::1"):
        return raw
    try:
        addr = ipaddress.ip_address(raw)
    except ValueError:
        raise ValueError("Worker fetch listener host must be a valid IP literal") from None
    if addr.is_unspecified or addr.is_multicast or addr.is_link_local or addr.is_reserved:
        raise ValueError("Worker fetch listener refuses wildcard, link-local, or reserved bind host")
    if addr.is_loopback:
        return str(addr)
    if isinstance(addr, ipaddress.IPv4Address) and addr.is_private:
        return str(addr)
    raise ValueError("Worker fetch listener permits loopback or private Docker bridge IPv4 only")


class WorkerFetchListenerController:
    """Lifecycle manager for the narrow 2-route worker-fetch TCP micro-listener.

    Idle by default (0 open TCP ports). Started ONLY when Desktop Docker CI stack starts,
    and torn down cleanly as soon as Desktop Docker CI stack stops.
    """

    def __init__(self, main_app: Any) -> None:
        self._main_app = main_app
        self._lock = threading.Lock()
        self._server: Any = None
        self._thread: threading.Thread | None = None
        self._sock: socket.socket | None = None
        self._host: str | None = None
        self._port: int | None = None

    def status(self) -> dict[str, Any]:
        with self._lock:
            running = (
                self._server is not None
                and self._thread is not None
                and self._thread.is_alive()
            )
            host = self._host if running else None
            port = self._port if running else None
        url = (
            f"http://[{host}]:{port}"
            if host and ":" in host and port is not None
            else (f"http://{host}:{port}" if host and port is not None else None)
        )
        return {"running": running, "host": host, "port": port, "url": url}

    def start(self, host: str = "127.0.0.1", port: int = _WORKER_FETCH_DEFAULT_PORT) -> dict[str, Any]:
        clean_host = _validate_worker_fetch_bind_host(host)
        if type(port) is not int or not (0 <= port <= 65535):
            raise ValueError("Invalid worker fetch port")
        with self._lock:
            if (
                self._server is not None
                and self._thread is not None
                and self._thread.is_alive()
            ):
                if self._host == clean_host and (port == 0 or self._port == port):
                    return self._unlocked_status()
                self._stop_unlocked()

            import uvicorn

            from app.worker_fetch_app import create_worker_fetch_app

            family = socket.AF_INET6 if ":" in clean_host else socket.AF_INET
            sock = socket.socket(family, socket.SOCK_STREAM)
            if os.name != "nt":
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind((clean_host, port))
                sock.listen(64)
                actual_port = int(sock.getsockname()[1])
            except Exception:
                sock.close()
                raise

            fetch_app = create_worker_fetch_app(self._main_app)
            cfg = uvicorn.Config(
                fetch_app,
                host=clean_host,
                port=actual_port,
                log_level="warning",
                lifespan="off",
            )
            class _BackgroundUvicornServer(uvicorn.Server):
                def install_signal_handlers(self) -> None:
                    return

            server = _BackgroundUvicornServer(cfg)

            def _serve() -> None:
                try:
                    server.run(sockets=[sock])
                finally:
                    try:
                        sock.close()
                    except OSError:
                        pass

            thread = threading.Thread(
                target=_serve, name="aof-worker-fetch", daemon=True
            )
            thread.start()
            deadline = time.monotonic() + 5.0
            while not server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(0.02)
            if not server.started:
                server.should_exit = True
                thread.join(timeout=2.0)
                try:
                    sock.close()
                except OSError:
                    pass
                raise RuntimeError("Worker fetch listener failed to start")

            self._server = server
            self._thread = thread
            self._sock = sock
            self._host = clean_host
            self._port = actual_port
            return self._unlocked_status()

    def stop(self) -> dict[str, Any]:
        with self._lock:
            self._stop_unlocked()
            return self._unlocked_status()

    def _unlocked_status(self) -> dict[str, Any]:
        running = (
            self._server is not None
            and self._thread is not None
            and self._thread.is_alive()
        )
        host = self._host if running else None
        port = self._port if running else None
        url = (
            f"http://[{host}]:{port}"
            if host and ":" in host and port is not None
            else (f"http://{host}:{port}" if host and port is not None else None)
        )
        return {"running": running, "host": host, "port": port, "url": url}

    def _stop_unlocked(self) -> None:
        server = self._server
        thread = self._thread
        sock = self._sock
        self._server = None
        self._thread = None
        self._sock = None
        self._host = None
        self._port = None
        if server is not None:
            server.should_exit = True
        if thread is not None:
            thread.join(timeout=4.0)
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


class _StreamChannel:
    """Bounded async-to-thread frame queue with non-blocking event-loop backpressure."""

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        stop_event: threading.Event,
        *,
        maxsize: int = _STREAM_QUEUE_MAXSIZE,
    ) -> None:
        self._loop = loop
        self._stop = stop_event
        self.queue: queue.Queue[dict[str, Any] | None] = queue.Queue(maxsize=maxsize)
        self.disconnected = threading.Event()
        self._disconnect_async = asyncio.Event()
        self._space_async = asyncio.Event()

    def is_closed(self) -> bool:
        return self.disconnected.is_set() or self._stop.is_set()

    def signal_disconnect(self) -> None:
        if not self.disconnected.is_set():
            self.disconnected.set()
            self._set_async(self._disconnect_async)

    def signal_space(self) -> None:
        self._set_async(self._space_async)

    def _set_async(self, event: asyncio.Event) -> None:
        if not self._loop.is_closed():
            try:
                self._loop.call_soon_threadsafe(event.set)
            except RuntimeError:
                pass

    def drain(self) -> None:
        while True:
            try:
                self.queue.get_nowait()
                self.signal_space()
            except queue.Empty:
                break

    async def wait_disconnect(self) -> None:
        while not self.is_closed():
            try:
                await asyncio.wait_for(self._disconnect_async.wait(), timeout=0.5)
            except TimeoutError:
                continue

    async def enqueue(
        self, frame: dict[str, Any] | None, *, ignore_disconnect: bool = False
    ) -> None:
        while True:
            if not ignore_disconnect and self.is_closed():
                raise _StreamDisconnected()
            self._space_async.clear()
            try:
                self.queue.put_nowait(frame)
                return
            except queue.Full:
                if not self.queue.full():
                    continue
                if self.is_closed():
                    if ignore_disconnect:
                        return
                    raise _StreamDisconnected() from None
                await self._wait_space_or_disconnect()

    async def _wait_space_or_disconnect(self) -> None:
        wait_space = asyncio.create_task(self._space_async.wait())
        wait_disc = asyncio.create_task(self._disconnect_async.wait())
        try:
            await asyncio.wait(
                {wait_space, wait_disc},
                return_when=asyncio.FIRST_COMPLETED,
                timeout=0.5,
            )
        finally:
            for task in (wait_space, wait_disc):
                if not task.done():
                    task.cancel()
            await asyncio.gather(wait_space, wait_disc, return_exceptions=True)


def _decode_asgi_headers(raw_headers: Any) -> dict[str, str]:
    headers: dict[str, str] = {}
    for raw_k, raw_v in raw_headers or ():
        key = raw_k.decode("latin-1").lower()
        val = raw_v.decode("latin-1")
        headers[key] = f"{headers[key]}, {val}" if key in headers else val
    return headers


class _SecurityAttributes(ctypes.Structure):
    _fields_ = [
        ("nLength", wintypes.DWORD),
        ("lpSecurityDescriptor", ctypes.c_void_p),
        ("bInheritHandle", wintypes.BOOL),
    ]


def _win32_libs() -> tuple[Any, Any]:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32.CreateNamedPipeW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
    ]
    kernel32.CreateNamedPipeW.restype = wintypes.HANDLE
    kernel32.ConnectNamedPipe.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    kernel32.ConnectNamedPipe.restype = wintypes.BOOL
    kernel32.DisconnectNamedPipe.argtypes = [wintypes.HANDLE]
    kernel32.DisconnectNamedPipe.restype = wintypes.BOOL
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
    kernel32.ReadFile.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    ]
    kernel32.ReadFile.restype = wintypes.BOOL
    kernel32.WriteFile.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    ]
    kernel32.WriteFile.restype = wintypes.BOOL
    kernel32.FlushFileBuffers.argtypes = [wintypes.HANDLE]
    kernel32.FlushFileBuffers.restype = wintypes.BOOL
    kernel32.PeekNamedPipe.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.PeekNamedPipe.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.ULONG),
    ]
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
    return kernel32, advapi32


def default_desktop_data_dir() -> Path:
    override = (os.environ.get("AOF_DESKTOP_DATA_DIR") or "").strip()
    if override:
        return Path(override).expanduser()
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA")
        if local_app:
            return Path(local_app) / "AgentOpsFlow"
        return Path.home() / "AppData" / "Local" / "AgentOpsFlow"
    xdg = os.environ.get("XDG_DATA_HOME")
    if xdg:
        return Path(xdg) / "agentopsflow"
    return Path.home() / ".local" / "share" / "agentopsflow"


def desktop_runtime_info_path(data_dir: Path | None = None) -> Path:
    base = data_dir or default_desktop_data_dir()
    return base / "runtime" / "desktop_runtime.json"


def _legacy_desktop_runtime_info_path(data_dir: Path | None = None) -> Path:
    return (data_dir or default_desktop_data_dir()) / "desktop_runtime.json"


def default_pipe_path(data_dir: Path | None = None) -> str:
    override = (os.environ.get("AOF_DESKTOP_PIPE") or "").strip()
    if override:
        return override
    user = os.environ.get("USERNAME") or os.environ.get("USER") or getpass.getuser() or "local"
    digest = hashlib.sha256(f"agentopsflow:{user.lower()}".encode()).hexdigest()[:12]
    if os.name == "nt":
        return f"\\\\.\\pipe\\agentopsflow-{digest}"
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    base = Path(runtime_dir) / "agentopsflow" if runtime_dir else (data_dir or default_desktop_data_dir()) / "run"
    return str(base / f"aof-{digest}.sock")


def read_desktop_runtime_info(data_dir: Path | None = None) -> dict[str, Any] | None:
    for path in (desktop_runtime_info_path(data_dir), _legacy_desktop_runtime_info_path(data_dir)):
        try:
            raw = path.read_text(encoding="utf-8")
            data = json.loads(raw)
            if isinstance(data, dict):
                return data
        except (OSError, ValueError):
            continue
    return None


def write_desktop_runtime_info(info: Mapping[str, Any], data_dir: Path | None = None) -> Path:
    path = desktop_runtime_info_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(dict(info), indent=2), encoding="utf-8")
    os.replace(tmp, path)
    if os.name != "nt":
        os.chmod(path, 0o600)
    return path


def _win32_read_exact(kernel32: Any, handle: Any, size: int) -> bytes:
    buf = bytearray()
    while len(buf) < size:
        remaining = size - len(buf)
        chunk = ctypes.create_string_buffer(remaining)
        read_bytes = wintypes.DWORD(0)
        ok = kernel32.ReadFile(handle, chunk, remaining, ctypes.byref(read_bytes), None)
        if not ok or read_bytes.value == 0:
            raise IPCTransportError("Named pipe closed unexpectedly")
        buf.extend(chunk.raw[: read_bytes.value])
    return bytes(buf)


def _win32_write_all(kernel32: Any, handle: Any, data: bytes) -> None:
    view = memoryview(data)
    written_total = 0
    while written_total < len(data):
        segment = view[written_total:].tobytes()
        written = wintypes.DWORD(0)
        ok = kernel32.WriteFile(handle, segment, len(segment), ctypes.byref(written), None)
        if not ok or written.value == 0:
            raise IPCTransportError("Named pipe write failed")
        written_total += written.value


def _sock_read_exact(conn: socket.socket, size: int) -> bytes:
    buf = bytearray()
    while len(buf) < size:
        chunk = conn.recv(size - len(buf))
        if not chunk:
            raise IPCTransportError("Unix socket closed unexpectedly")
        buf.extend(chunk)
    return bytes(buf)


def _read_json_frame(read_exact: Any) -> dict[str, Any]:
    header = read_exact(4)
    (length,) = _LENGTH_STRUCT.unpack(header)
    if length == 0:
        return {}
    if length > MAX_IPC_FRAME_BYTES:
        raise IPCTransportError(f"IPC frame exceeds maximum size ({length} bytes)")
    payload = read_exact(length)
    parsed = json.loads(payload.decode("utf-8"))
    if not isinstance(parsed, dict):
        raise IPCTransportError("IPC frame payload must be a JSON object")
    return parsed


def _write_json_frame(write_all: Any, obj: Mapping[str, Any]) -> None:
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(raw) > MAX_IPC_FRAME_BYTES:
        raise IPCFrameTooLargeError(
            f"Outgoing IPC frame exceeds maximum size ({len(raw)} bytes)"
        )
    write_all(_LENGTH_STRUCT.pack(len(raw)) + raw)


def _error_response_frame(status: int, code: str, message: str) -> dict[str, Any]:
    payload = json.dumps(
        {"error": {"code": code, "message": message, "details": {}}},
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return {
        "type": "response",
        "status": status,
        "headers": {"content-type": "application/json"},
        "body_b64": base64.b64encode(payload).decode("ascii"),
    }


def _open_win32_client_handle(pipe_path: str, timeout: float) -> tuple[Any, Any]:
    kernel32, _ = _win32_libs()
    deadline = time.monotonic() + timeout
    while True:
        handle = kernel32.CreateFileW(
            pipe_path,
            _GENERIC_READ | _GENERIC_WRITE,
            0,
            None,
            _OPEN_EXISTING,
            0,
            None,
        )
        if handle != _INVALID_HANDLE_VALUE:
            return kernel32, handle
        err = ctypes.get_last_error()
        if err == _ERROR_PIPE_BUSY and time.monotonic() < deadline:
            wait_ms = max(50, int((deadline - time.monotonic()) * 1000))
            kernel32.WaitNamedPipeW(pipe_path, min(wait_ms, 500))
            continue
        if err == _ERROR_FILE_NOT_FOUND:
            raise FileNotFoundError(f"Desktop IPC pipe not found: {pipe_path}")
        raise IPCTransportError(f"Failed to open Named Pipe '{pipe_path}' (winerr={err})")


def pipe_request(
    pipe_path: str,
    *,
    method: str,
    path: str,
    headers: Mapping[str, str] | None = None,
    body: bytes = b"",
    timeout: float = 30.0,
) -> tuple[int, dict[str, str], bytes]:
    """Send a single non-streaming HTTP-equivalent request over local Named Pipe or UDS."""
    frame = {
        "method": method.upper(),
        "path": path,
        "headers": dict(headers or {}),
        "body_b64": base64.b64encode(body).decode("ascii") if body else "",
        "stream": False,
    }
    if os.name == "nt":
        kernel32, handle = _open_win32_client_handle(pipe_path, timeout)
        try:
            _write_json_frame(lambda b: _win32_write_all(kernel32, handle, b), frame)
            kernel32.FlushFileBuffers(handle)
            resp = _read_json_frame(lambda n: _win32_read_exact(kernel32, handle, n))
        finally:
            kernel32.CloseHandle(handle)
    else:
        af_unix = getattr(socket, "AF_UNIX", None)
        if af_unix is None:
            raise IPCTransportError("AF_UNIX not supported on this platform")
        conn = socket.socket(af_unix, socket.SOCK_STREAM)
        conn.settimeout(timeout)
        try:
            conn.connect(pipe_path)
            _write_json_frame(conn.sendall, frame)
            resp = _read_json_frame(lambda n: _sock_read_exact(conn, n))
        finally:
            conn.close()
    status = int(resp.get("status", 500))
    resp_headers = {str(k): str(v) for k, v in (resp.get("headers") or {}).items()}
    raw_body = base64.b64decode(resp.get("body_b64") or "")
    return status, resp_headers, raw_body


def pipe_stream_request(
    pipe_path: str,
    *,
    method: str,
    path: str,
    headers: Mapping[str, str] | None = None,
    body: bytes = b"",
    timeout: float = 30.0,
) -> Iterator[dict[str, Any]]:
    """Send a streaming (SSE) request over local Named Pipe or UDS and yield frames."""
    frame = {
        "method": method.upper(),
        "path": path,
        "headers": dict(headers or {}),
        "body_b64": base64.b64encode(body).decode("ascii") if body else "",
        "stream": True,
    }
    if os.name == "nt":
        kernel32, handle = _open_win32_client_handle(pipe_path, timeout)
        try:
            _write_json_frame(lambda b: _win32_write_all(kernel32, handle, b), frame)
            kernel32.FlushFileBuffers(handle)
            while True:
                msg = _read_json_frame(lambda n: _win32_read_exact(kernel32, handle, n))
                if not msg or msg.get("type") == "end":
                    break
                yield msg
                if msg.get("type") == "error":
                    break
        finally:
            kernel32.CloseHandle(handle)
    else:
        af_unix = getattr(socket, "AF_UNIX", None)
        if af_unix is None:
            raise IPCTransportError("AF_UNIX not supported on this platform")
        conn = socket.socket(af_unix, socket.SOCK_STREAM)
        conn.settimeout(timeout)
        try:
            conn.connect(pipe_path)
            _write_json_frame(conn.sendall, frame)
            while True:
                msg = _read_json_frame(lambda n: _sock_read_exact(conn, n))
                if not msg or msg.get("type") == "end":
                    break
                yield msg
                if msg.get("type") == "error":
                    break
        finally:
            conn.close()


class DesktopIPCServer:
    """Hosts a FastAPI ASGI app over Windows Named Pipe or POSIX UDS (0 TCP ports)."""

    def __init__(
        self,
        app: Any,
        pipe_path: str,
        *,
        max_workers: int = 32,
        worker_fetch_control_token: str | None = None,
    ):
        self.app = app
        self.pipe_path = pipe_path
        self._max_workers = max_workers
        self.worker_fetch_control_token = (
            worker_fetch_control_token or secrets.token_hex(32)
        )
        self.worker_fetch = WorkerFetchListenerController(app)
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._loop_thread: threading.Thread | None = None
        self._accept_thread: threading.Thread | None = None
        self._client: httpx.AsyncClient | None = None
        self._lifespan_stack: AsyncExitStack | None = None
        self._executor: ThreadPoolExecutor | None = None
        self._unix_server: socket.socket | None = None
        self._startup_error: BaseException | None = None

    def _run_event_loop(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            loop.run_until_complete(self._async_startup())
            self._ready.set()
            loop.run_forever()
        except BaseException as exc:
            self._startup_error = exc
            self._ready.set()
        finally:
            try:
                loop.run_until_complete(self._async_shutdown())
            finally:
                loop.close()

    async def _async_startup(self) -> None:
        stack = AsyncExitStack()
        await stack.enter_async_context(self.app.router.lifespan_context(self.app))
        transport = httpx.ASGITransport(app=self.app)
        client = httpx.AsyncClient(
            transport=transport,
            base_url="http://127.0.0.1",
            follow_redirects=False,
        )
        await stack.enter_async_context(client)
        self._lifespan_stack = stack
        self._client = client

    async def _async_shutdown(self) -> None:
        if self._lifespan_stack is not None:
            await self._lifespan_stack.aclose()
            self._lifespan_stack = None
            self._client = None

    def _handle_worker_fetch_control(
        self, method: str, path: str, headers: Mapping[str, str], body: bytes
    ) -> dict[str, Any]:
        lower_headers = {str(k).lower(): str(v) for k, v in headers.items()}
        provided = lower_headers.get(_WORKER_FETCH_CONTROL_HEADER, "")
        if not provided or not hmac.compare_digest(
            provided, self.worker_fetch_control_token
        ):
            return _error_response_frame(
                403, "FORBIDDEN", "Invalid Desktop worker-fetch control token"
            )
        try:
            if method == "GET" and path == "/_desktop/worker-fetch/status":
                payload = self.worker_fetch.status()
            elif method == "POST" and path == "/_desktop/worker-fetch/start":
                req_doc = json.loads(body.decode("utf-8")) if body else {}
                if not isinstance(req_doc, dict):
                    raise ValueError("Expected JSON object")
                host = str(req_doc.get("host") or "127.0.0.1")
                port_raw = req_doc.get("port", _WORKER_FETCH_DEFAULT_PORT)
                if type(port_raw) is not int:
                    raise ValueError("port must be an integer")
                payload = self.worker_fetch.start(host=host, port=port_raw)
            elif method == "POST" and path == "/_desktop/worker-fetch/stop":
                payload = self.worker_fetch.stop()
            else:
                return _error_response_frame(
                    404, "NOT_FOUND", "Unknown Desktop control route"
                )
        except ValueError as exc:
            return _error_response_frame(422, "VALIDATION_ERROR", str(exc))
        except OSError as exc:
            return _error_response_frame(503, "BIND_FAILED", str(exc))
        raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        return {
            "type": "response",
            "status": 200,
            "headers": {"content-type": "application/json", "cache-control": "no-store"},
            "body_b64": base64.b64encode(raw).decode("ascii"),
        }

    async def _dispatch_once(self, req: Mapping[str, Any]) -> dict[str, Any]:
        assert self._client is not None
        method = str(req.get("method") or "GET").upper()
        path = str(req.get("path") or "/")
        if not path.startswith("/"):
            path = "/" + path
        headers = {str(k): str(v) for k, v in (req.get("headers") or {}).items()}
        body = base64.b64decode(req.get("body_b64") or "")
        if path.startswith("/_desktop/worker-fetch/"):
            return await asyncio.to_thread(
                self._handle_worker_fetch_control, method, path, headers, body
            )
        resp = await self._client.request(method, path, headers=headers, content=body)
        return {
            "type": "response",
            "status": resp.status_code,
            "headers": dict(resp.headers),
            "body_b64": base64.b64encode(resp.content).decode("ascii"),
        }

    def _build_asgi_scope(self, req: Mapping[str, Any]) -> tuple[dict[str, Any], bytes]:
        method = str(req.get("method") or "GET").upper()
        raw_target = str(req.get("path") or "/").split("#", 1)[0]
        if not raw_target.startswith("/"):
            raw_target = "/" + raw_target
        raw_path_str, _, query_str = raw_target.partition("?")
        body = base64.b64decode(req.get("body_b64") or "")

        raw_headers: list[tuple[bytes, bytes]] = []
        has_host = False
        has_content_length = False
        for k, v in (req.get("headers") or {}).items():
            name_b = str(k).lower().encode("latin-1")
            val_b = str(v).encode("latin-1")
            if name_b == b"host":
                has_host = True
            elif name_b == b"content-length":
                has_content_length = True
            raw_headers.append((name_b, val_b))
        if not has_host:
            raw_headers.append((b"host", b"127.0.0.1"))
        if body and not has_content_length:
            raw_headers.append((b"content-length", str(len(body)).encode("ascii")))

        scope: dict[str, Any] = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": unquote(raw_path_str),
            "raw_path": raw_path_str.encode("utf-8"),
            "query_string": query_str.encode("utf-8"),
            "root_path": "",
            "headers": raw_headers,
            "client": ("127.0.0.1", 0),
            "server": ("127.0.0.1", 80),
        }
        return scope, body

    async def _dispatch_stream(
        self, req: Mapping[str, Any], channel: _StreamChannel
    ) -> None:
        body_sent = False
        response_completed = False

        try:
            scope, body = self._build_asgi_scope(req)

            async def receive() -> dict[str, Any]:
                nonlocal body_sent
                if not body_sent:
                    body_sent = True
                    return {"type": "http.request", "body": body, "more_body": False}
                await channel.wait_disconnect()
                return {"type": "http.disconnect"}

            async def send(message: Mapping[str, Any]) -> None:
                nonlocal response_completed
                msg_type = message.get("type")
                if msg_type == "http.response.start":
                    await channel.enqueue(
                        {
                            "type": "headers",
                            "status": int(message.get("status", 200)),
                            "headers": _decode_asgi_headers(message.get("headers")),
                        }
                    )
                elif msg_type == "http.response.body":
                    await self._enqueue_body_chunks(
                        channel, bytes(message.get("body") or b"")
                    )
                    if not message.get("more_body", False):
                        response_completed = True

            await self.app(scope, receive, send)
            if not channel.is_closed():
                await channel.enqueue({"type": "end"})
        except (_StreamDisconnected, asyncio.CancelledError):
            pass
        except Exception as exc:
            await self._enqueue_stream_error(channel, response_completed, exc)
        finally:
            await channel.enqueue(None, ignore_disconnect=True)

    async def _enqueue_body_chunks(self, channel: _StreamChannel, chunk: bytes) -> None:
        for offset in range(0, len(chunk), _MAX_STREAM_CHUNK_RAW_BYTES):
            piece = chunk[offset : offset + _MAX_STREAM_CHUNK_RAW_BYTES]
            await channel.enqueue(
                {"type": "chunk", "data_b64": base64.b64encode(piece).decode("ascii")}
            )

    async def _enqueue_stream_error(
        self, channel: _StreamChannel, response_completed: bool, exc: Exception
    ) -> None:
        if channel.is_closed():
            return
        frame: dict[str, Any] = (
            {"type": "end"}
            if response_completed
            else {"type": "error", "message": f"Stream dispatch failed: {type(exc).__name__}"}
        )
        try:
            await channel.enqueue(frame)
        except _StreamDisconnected:
            pass

    def _write_stream_frame(
        self, write_all: Any, frame: Mapping[str, Any]
    ) -> bool:
        """Write one streaming frame; return False if the stream must abort."""
        try:
            _write_json_frame(write_all, frame)
            return True
        except IPCFrameTooLargeError as exc:
            try:
                _write_json_frame(
                    write_all,
                    {
                        "type": "error",
                        "message": f"Stream frame exceeds maximum size: {exc}",
                    },
                )
            except (IPCTransportError, OSError):
                pass
            return False
        except (IPCTransportError, OSError):
            return False

    def _handle_stream_io(
        self,
        req: Mapping[str, Any],
        write_all: Any,
        flush: Any,
        is_peer_closed: Any = None,
    ) -> None:
        assert self._loop is not None
        channel = _StreamChannel(self._loop, self._stop)
        fut = asyncio.run_coroutine_threadsafe(
            self._dispatch_stream(req, channel), self._loop
        )
        write_failed = False
        try:
            while not self._stop.is_set():
                try:
                    frame = channel.queue.get(timeout=0.5)
                except queue.Empty:
                    if fut.done() and channel.queue.empty():
                        break
                    if is_peer_closed is not None and is_peer_closed():
                        write_failed = True
                        break
                    continue
                channel.signal_space()
                if frame is None:
                    break
                if not self._write_stream_frame(write_all, frame):
                    write_failed = True
                    break
            if not write_failed and not self._stop.is_set():
                try:
                    flush()
                except OSError:
                    pass
        finally:
            if write_failed or self._stop.is_set():
                channel.signal_disconnect()
            channel.drain()
            try:
                fut.result(timeout=5.0)
            except Exception:
                fut.cancel()

    def _try_write_frame(
        self, write_all: Any, flush: Any, frame: Mapping[str, Any]
    ) -> None:
        try:
            _write_json_frame(write_all, frame)
            flush()
        except (IPCTransportError, OSError):
            pass

    def _handle_io(
        self,
        read_exact: Any,
        write_all: Any,
        flush: Any,
        is_peer_closed: Any = None,
    ) -> None:
        assert self._loop is not None
        try:
            req = _read_json_frame(read_exact)
        except (IPCTransportError, OSError, ValueError):
            return
        if not req:
            return
        if req.get("stream"):
            self._handle_stream_io(req, write_all, flush, is_peer_closed=is_peer_closed)
            return

        try:
            fut_resp = asyncio.run_coroutine_threadsafe(
                self._dispatch_once(req), self._loop
            )
            resp = fut_resp.result()
        except Exception as exc:
            err_frame = _error_response_frame(
                500,
                "INTERNAL_ERROR",
                f"Desktop IPC dispatch failed: {type(exc).__name__}",
            )
            self._try_write_frame(write_all, flush, err_frame)
            return

        try:
            _write_json_frame(write_all, resp)
            flush()
        except IPCFrameTooLargeError:
            err_frame = _error_response_frame(
                413,
                "PAYLOAD_TOO_LARGE",
                "Response exceeds Desktop IPC maximum frame size (16 MiB).",
            )
            self._try_write_frame(write_all, flush, err_frame)
        except (IPCTransportError, OSError):
            return

    def _create_win32_pipe_instance(
        self, kernel32: Any, advapi32: Any, *, first_instance: bool = False
    ) -> Any:
        sd_ptr = ctypes.c_void_p()
        ok = advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            _OWNER_ONLY_SDDL, _SDDL_REVISION_1, ctypes.byref(sd_ptr), None
        )
        sa = _SecurityAttributes(
            ctypes.sizeof(_SecurityAttributes),
            sd_ptr.value if ok else None,
            False,
        )
        open_mode = _PIPE_ACCESS_DUPLEX | (
            _FILE_FLAG_FIRST_PIPE_INSTANCE if first_instance else 0
        )
        try:
            handle = kernel32.CreateNamedPipeW(
                self.pipe_path,
                open_mode,
                _PIPE_TYPE_BYTE | _PIPE_READMODE_BYTE | _PIPE_WAIT | _PIPE_REJECT_REMOTE_CLIENTS,
                _PIPE_UNLIMITED_INSTANCES,
                _PIPE_BUFFER_SIZE,
                _PIPE_BUFFER_SIZE,
                0,
                ctypes.byref(sa) if ok else None,
            )
        finally:
            if ok and sd_ptr.value:
                kernel32.LocalFree(sd_ptr)
        if handle == _INVALID_HANDLE_VALUE:
            raise OSError(
                f"CreateNamedPipeW failed for '{self.pipe_path}' (winerr={ctypes.get_last_error()})"
            )
        return handle

    def _accept_loop_win32(self, initial_handle: Any) -> None:
        kernel32, advapi32 = _win32_libs()
        assert self._executor is not None
        handle = initial_handle
        while not self._stop.is_set():
            connected = kernel32.ConnectNamedPipe(handle, None)
            if not connected and ctypes.get_last_error() != _ERROR_PIPE_CONNECTED:
                if self._stop.is_set():
                    kernel32.CloseHandle(handle)
                    handle = None
                    break
                # Create replacement instance BEFORE closing the failed handle so the pipe name never disappears.
                try:
                    next_handle = self._create_win32_pipe_instance(kernel32, advapi32)
                finally:
                    kernel32.CloseHandle(handle)
                handle = next_handle
                continue
            if self._stop.is_set():
                kernel32.DisconnectNamedPipe(handle)
                kernel32.CloseHandle(handle)
                handle = None
                break
            # Immediately create the next listening instance BEFORE dispatching so a live pipe always exists.
            next_handle = self._create_win32_pipe_instance(kernel32, advapi32)
            self._executor.submit(self._serve_win32_handle, kernel32, handle)
            handle = next_handle
        if handle and handle != _INVALID_HANDLE_VALUE:
            kernel32.CloseHandle(handle)

    def _serve_win32_handle(self, kernel32: Any, handle: Any) -> None:
        def _peer_closed() -> bool:
            ok = kernel32.PeekNamedPipe(handle, None, 0, None, None, None)
            if ok:
                return False
            return ctypes.get_last_error() in (
                _ERROR_BROKEN_PIPE,
                _ERROR_NO_DATA,
                _ERROR_PIPE_NOT_CONNECTED,
            )

        try:
            self._handle_io(
                lambda n: _win32_read_exact(kernel32, handle, n),
                lambda b: _win32_write_all(kernel32, handle, b),
                lambda: kernel32.FlushFileBuffers(handle),
                is_peer_closed=_peer_closed,
            )
        finally:
            kernel32.DisconnectNamedPipe(handle)
            kernel32.CloseHandle(handle)

    def _accept_loop_unix(self) -> None:
        assert self._unix_server is not None and self._executor is not None
        while not self._stop.is_set():
            try:
                conn, _ = self._unix_server.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            self._executor.submit(self._serve_unix_conn, conn)

    def _serve_unix_conn(self, conn: socket.socket) -> None:
        def _peer_closed() -> bool:
            try:
                readable, _, _ = select.select([conn], [], [], 0)
                if not readable:
                    return False
                return conn.recv(1, socket.MSG_PEEK) == b""
            except OSError:
                return True

        try:
            self._handle_io(
                lambda n: _sock_read_exact(conn, n),
                conn.sendall,
                lambda: None,
                is_peer_closed=_peer_closed,
            )
        finally:
            conn.close()

    def start(self) -> None:
        self._loop_thread = threading.Thread(
            target=self._run_event_loop, name="aof-ipc-asgi", daemon=True
        )
        self._loop_thread.start()
        self._ready.wait(timeout=30.0)
        if self._startup_error is not None:
            raise self._startup_error
        self._executor = ThreadPoolExecutor(
            max_workers=self._max_workers, thread_name_prefix="aof-ipc-worker"
        )
        if os.name == "nt":
            kernel32, advapi32 = _win32_libs()
            initial_handle = self._create_win32_pipe_instance(
                kernel32, advapi32, first_instance=True
            )
            self._accept_thread = threading.Thread(
                target=self._accept_loop_win32,
                args=(initial_handle,),
                name="aof-ipc-accept",
                daemon=True,
            )
        else:
            af_unix = getattr(socket, "AF_UNIX", None)
            if af_unix is None:
                raise IPCTransportError("AF_UNIX not supported on this platform")
            sock_path = Path(self.pipe_path)
            sock_path.parent.mkdir(parents=True, exist_ok=True)
            sock_path.unlink(missing_ok=True)
            srv = socket.socket(af_unix, socket.SOCK_STREAM)
            srv.bind(str(sock_path))
            os.chmod(sock_path, 0o600)
            srv.listen(64)
            srv.settimeout(0.5)
            self._unix_server = srv
            self._accept_thread = threading.Thread(
                target=self._accept_loop_unix, name="aof-ipc-accept", daemon=True
            )
        self._accept_thread.start()

    def stop(self) -> None:
        if self._stop.is_set():
            return
        self._stop.set()
        self.worker_fetch.stop()
        if os.name == "nt":
            # Wake blocked ConnectNamedPipe cleanly with a 0-length wakeup frame.
            try:
                kernel32, handle = _open_win32_client_handle(self.pipe_path, timeout=0.5)
                try:
                    _win32_write_all(kernel32, handle, _LENGTH_STRUCT.pack(0))
                finally:
                    kernel32.CloseHandle(handle)
            except OSError:
                pass
        elif self._unix_server is not None:
            try:
                self._unix_server.close()
            except OSError:
                pass
            Path(self.pipe_path).unlink(missing_ok=True)
        if self._accept_thread is not None:
            self._accept_thread.join(timeout=3.0)
        if self._executor is not None:
            self._executor.shutdown(wait=True, cancel_futures=True)
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self._loop.stop)
        if self._loop_thread is not None:
            self._loop_thread.join(timeout=5.0)


def _build_desktop_settings(data_dir: Path) -> Any:
    from pydantic import SecretStr

    from app.core.config import Settings, installation_secret

    db_dir = data_dir / "db"
    keys_dir = data_dir / "keys"
    artifacts_dir = data_dir / "artifacts"
    workspaces_dir = data_dir / "workspaces"
    for subdir in (db_dir, keys_dir, artifacts_dir, workspaces_dir):
        subdir.mkdir(parents=True, exist_ok=True)
    db_file = (db_dir / "agentopsflow.db").resolve()
    db_url = f"sqlite:///{db_file.as_posix()}"
    desktop_pw = (
        installation_secret(
            keys_dir / "bootstrap_admin_secret.txt",
            lambda: secrets.token_urlsafe(24).encode(),
        )
        .decode("ascii")
        .strip()
    )
    return Settings(
        _env_file=None,  # type: ignore[call-arg]
        database_url=db_url,
        artifacts_dir=artifacts_dir,
        remediation_repos_dir=workspaces_dir / "remediation-repos",
        git_mirrors_dir=workspaces_dir / "git-mirrors",
        git_ca_bundles_dir=workspaces_dir / "ca-bundles",
        secret_key_file=keys_dir / "master.key",
        agentopsflow_master_key=None,
        jwt_secret_key=None,
        session_ttl_minutes=720,
        bootstrap_admin_subject="admin",
        bootstrap_admin_password=SecretStr(desktop_pw),
        local_git_roots=(workspaces_dir / "repos",),
        local_knowledge_roots=(workspaces_dir / "knowledge-roots",),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.desktop_ipc",
        description="AgentOpsFlow zero-port Desktop IPC backend (Named Pipe / Unix Socket)",
    )
    parser.add_argument("--data-dir", default=str(default_desktop_data_dir()))
    parser.add_argument("--pipe", default=None)
    parser.add_argument("--desktop-exe", default=None)
    parser.add_argument(
        "--also-http",
        default=None,
        help="Optional loopback HTTP listen address (e.g. 127.0.0.1:18000); default OFF (0 TCP ports).",
    )
    args = parser.parse_args(argv)

    data_dir = Path(args.data_dir).expanduser().resolve()
    pipe_path = args.pipe or default_pipe_path(data_dir)
    settings = _build_desktop_settings(data_dir)

    from app.main import create_app

    # Alembic migrations run once inside create_app()'s ASGI lifespan during server.start().
    app = create_app(settings)
    server = DesktopIPCServer(app, pipe_path)
    server.start()

    http_url: str | None = None
    http_server: Any = None
    http_thread: threading.Thread | None = None
    if args.also_http:
        import uvicorn

        host, _, port_str = args.also_http.rpartition(":")
        host = host or "127.0.0.1"
        if host not in ("127.0.0.1", "localhost", "::1"):
            sys.stderr.write("[agentopsflow-desktop] --also-http must bind strictly to loopback.\n")
            server.stop()
            return 2
        port = int(port_str)
        uv_cfg = uvicorn.Config(app, host=host, port=port, log_level="warning")
        http_server = uvicorn.Server(uv_cfg)
        http_thread = threading.Thread(target=http_server.run, daemon=True)
        http_thread.start()
        http_url = f"http://{host}:{port}"

    workspace_id = getattr(app.state, "bootstrap_workspace_id", None)
    runtime_info = {
        "pipe": pipe_path,
        "data_dir": str(data_dir),
        "workspace_id": workspace_id,
        "desktop_exe": args.desktop_exe,
        "http_url": http_url,
        "pid": os.getpid(),
    }
    write_desktop_runtime_info(runtime_info, data_dir)

    # Emit single ready JSON line on stdout for Tauri shell handshake.
    # worker_fetch_control_token stays in Tauri memory only (never written to desktop_runtime.json).
    sys.stdout.write(
        json.dumps(
            {
                "status": "ready",
                **runtime_info,
                "worker_fetch_control_token": server.worker_fetch_control_token,
            }
        )
        + "\n"
    )
    sys.stdout.flush()

    stop_event = threading.Event()

    def _on_signal(_signum: int, _frame: Any) -> None:
        stop_event.set()

    signal.signal(signal.SIGINT, _on_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _on_signal)

    try:
        while not stop_event.is_set():
            stop_event.wait(0.5)
    finally:
        if http_server is not None:
            http_server.should_exit = True
        if http_thread is not None:
            http_thread.join(timeout=3.0)
        server.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
