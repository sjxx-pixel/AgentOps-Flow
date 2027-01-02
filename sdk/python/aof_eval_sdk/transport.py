"""Zero-dependency Control Plane client over 127.0.0.1 HTTP or Desktop Named Pipe / UDS."""

from __future__ import annotations

import base64
from collections.abc import Mapping
import ctypes
from ctypes import wintypes
import getpass
import hashlib
import json
import os
from pathlib import Path
import socket
import struct
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen
import uuid

from .models import EvalCase, EvalSuiteResult
from .runner import is_loopback_host

_LENGTH_STRUCT = struct.Struct(">I")
_MAX_IPC_FRAME_BYTES = 16 * 1024 * 1024
_GENERIC_READ = 0x80000000
_GENERIC_WRITE = 0x40000000
_OPEN_EXISTING = 3
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
_ERROR_PIPE_BUSY = 231
_ERROR_FILE_NOT_FOUND = 2


class ControlPlaneError(RuntimeError):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(f"[{status} {code}] {message}")
        self.status = status
        self.code = code
        self.detail = message


def _default_desktop_data_dir() -> Path:
    override = (os.environ.get("AOF_DESKTOP_DATA_DIR") or "").strip()
    if override:
        return Path(override).expanduser()
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA")
        return (Path(local_app) if local_app else Path.home() / "AppData" / "Local") / "AgentOpsFlow"
    xdg = os.environ.get("XDG_DATA_HOME")
    return (Path(xdg) if xdg else Path.home() / ".local" / "share") / "agentopsflow"


def resolve_default_pipe_path() -> str:
    override = (os.environ.get("AOF_DESKTOP_PIPE") or "").strip()
    if override and override != "auto":
        return override
    base = _default_desktop_data_dir()
    for candidate in (base / "runtime" / "desktop_runtime.json", base / "desktop_runtime.json"):
        try:
            doc = json.loads(candidate.read_text(encoding="utf-8"))
            if isinstance(doc, Mapping) and isinstance(doc.get("pipe"), str) and doc["pipe"].strip():
                return doc["pipe"].strip()
        except (OSError, ValueError):
            continue
    user = os.environ.get("USERNAME") or os.environ.get("USER") or getpass.getuser() or "local"
    digest = hashlib.sha256(f"agentopsflow:{user.lower()}".encode("utf-8")).hexdigest()[:12]
    if os.name == "nt":
        return f"\\\\.\\pipe\\agentopsflow-{digest}"
    rt = os.environ.get("XDG_RUNTIME_DIR")
    sock_dir = Path(rt) / "agentopsflow" if rt else base / "run"
    return str(sock_dir / f"aof-{digest}.sock")


def _win32_pipe_call(pipe_path: str, payload_frame: bytes, timeout: float) -> dict[str, Any]:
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
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    deadline = time.monotonic() + timeout
    handle = _INVALID_HANDLE_VALUE
    while True:
        handle = kernel32.CreateFileW(
            pipe_path, _GENERIC_READ | _GENERIC_WRITE, 0, None, _OPEN_EXISTING, 0, None
        )
        if handle != _INVALID_HANDLE_VALUE:
            break
        err = ctypes.get_last_error()
        if err == _ERROR_PIPE_BUSY and time.monotonic() < deadline:
            kernel32.WaitNamedPipeW(pipe_path, 250)
            continue
        if err == _ERROR_FILE_NOT_FOUND:
            raise FileNotFoundError(f"Desktop Named Pipe not found: {pipe_path}")
        raise OSError(f"Failed to open Named Pipe '{pipe_path}' (winerr={err})")

    def _read_exact(size: int) -> bytes:
        buf = bytearray()
        while len(buf) < size:
            rem = size - len(buf)
            chunk = ctypes.create_string_buffer(rem)
            got = wintypes.DWORD(0)
            if not kernel32.ReadFile(handle, chunk, rem, ctypes.byref(got), None) or got.value == 0:
                raise OSError("Named Pipe closed unexpectedly")
            buf.extend(chunk.raw[: got.value])
        return bytes(buf)

    try:
        written_total = 0
        while written_total < len(payload_frame):
            seg = payload_frame[written_total:]
            put = wintypes.DWORD(0)
            if not kernel32.WriteFile(handle, seg, len(seg), ctypes.byref(put), None) or put.value == 0:
                raise OSError("Named Pipe write failed")
            written_total += put.value
        kernel32.FlushFileBuffers(handle)
        (resp_len,) = _LENGTH_STRUCT.unpack(_read_exact(4))
        if resp_len > _MAX_IPC_FRAME_BYTES:
            raise OSError("IPC response frame exceeds 16 MiB")
        return json.loads(_read_exact(resp_len).decode("utf-8"))
    finally:
        kernel32.CloseHandle(handle)


def _unix_pipe_call(sock_path: str, payload_frame: bytes, timeout: float) -> dict[str, Any]:
    af_unix = getattr(socket, "AF_UNIX", None)
    if af_unix is None:
        raise OSError("AF_UNIX not supported on this platform")
    conn = socket.socket(af_unix, socket.SOCK_STREAM)
    conn.settimeout(timeout)

    def _read_exact(size: int) -> bytes:
        buf = bytearray()
        while len(buf) < size:
            chunk = conn.recv(size - len(buf))
            if not chunk:
                raise OSError("Unix socket closed unexpectedly")
            buf.extend(chunk)
        return bytes(buf)

    try:
        conn.connect(sock_path)
        conn.sendall(payload_frame)
        (resp_len,) = _LENGTH_STRUCT.unpack(_read_exact(4))
        if resp_len > _MAX_IPC_FRAME_BYTES:
            raise OSError("IPC response frame exceeds 16 MiB")
        return json.loads(_read_exact(resp_len).decode("utf-8"))
    finally:
        conn.close()


def ipc_request(
    pipe_path: str,
    method: str,
    path: str,
    *,
    headers: Mapping[str, str],
    body: bytes = b"",
    timeout: float = 30.0,
) -> tuple[int, bytes]:
    frame_obj = {
        "method": method.upper(),
        "path": path,
        "headers": dict(headers),
        "body_b64": base64.b64encode(body).decode("ascii") if body else "",
        "stream": False,
    }
    raw = json.dumps(frame_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(raw) > _MAX_IPC_FRAME_BYTES:
        raise ValueError("Outgoing IPC frame exceeds 16 MiB")
    framed = _LENGTH_STRUCT.pack(len(raw)) + raw
    resp = (
        _win32_pipe_call(pipe_path, framed, timeout)
        if os.name == "nt"
        else _unix_pipe_call(pipe_path, framed, timeout)
    )
    status = int(resp.get("status", 500))
    resp_body = base64.b64decode(resp.get("body_b64") or "")
    return status, resp_body


class ControlPlaneClient:
    """Client pushing local SDK Wire v1 results over 127.0.0.1 HTTP or Desktop Named Pipe."""

    def __init__(
        self,
        *,
        api_url: str | None = None,
        pipe: str | None = None,
        token: str | None = None,
        workspace_id: str | None = None,
        allow_remote: bool = False,
        timeout: float = 30.0,
    ):
        self.timeout = timeout
        self.token = (
            token
            or os.environ.get("AOF_API_TOKEN")
            or os.environ.get("AOF_MCP_TOKEN")
            or ""
        ).strip()
        self.workspace_id = (
            workspace_id or os.environ.get("AOF_WORKSPACE_ID") or ""
        ).strip() or None
        raw_pipe = (pipe or "").strip()
        raw_url = (api_url or "").strip()

        if raw_pipe:
            self.pipe = resolve_default_pipe_path() if raw_pipe == "auto" else raw_pipe
            self.api_url = None
        elif raw_url:
            self.pipe = None
            self.api_url = self._validate_api_url(raw_url, allow_remote=allow_remote)
        else:
            env_pipe = (os.environ.get("AOF_DESKTOP_PIPE") or "").strip()
            env_url = (os.environ.get("AOF_API_URL") or "").strip()
            if env_pipe:
                self.pipe = resolve_default_pipe_path() if env_pipe == "auto" else env_pipe
                self.api_url = None
            elif env_url:
                self.pipe = None
                self.api_url = self._validate_api_url(env_url, allow_remote=allow_remote)
            else:
                self.pipe = None
                self.api_url = "http://127.0.0.1:18000"

    @staticmethod
    def _validate_api_url(url: str, *, allow_remote: bool) -> str:
        clean = url.rstrip("/")
        if clean.endswith("/api/v1"):
            clean = clean[: -len("/api/v1")]
        parsed = urlsplit(clean)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError("api_url must be a valid http:// or https:// URL")
        if not allow_remote and not is_loopback_host(parsed.hostname):
            raise ValueError(
                "ControlPlaneClient restricts api_url to loopback (127.0.0.1 / localhost / ::1) by default; pass allow_remote=True or --allow-remote-control-plane to opt in"
            )
        return clean

    def _request(
        self,
        method: str,
        api_path: str,
        *,
        body_obj: Any = None,
        extra_headers: Mapping[str, str] | None = None,
        require_workspace: bool = True,
    ) -> Any:
        if require_workspace and not self.workspace_id:
            self.workspace_id = self.discover_workspace_id()
        headers: dict[str, str] = {"Accept": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if self.workspace_id:
            headers["X-Workspace-Id"] = self.workspace_id
        if extra_headers:
            headers.update({str(k): str(v) for k, v in extra_headers.items()})

        raw_body = b""
        if body_obj is not None:
            headers["Content-Type"] = "application/json"
            raw_body = json.dumps(body_obj, ensure_ascii=False).encode("utf-8")

        full_path = f"/api/v1{api_path}"
        if self.pipe:
            status, resp_bytes = ipc_request(
                self.pipe,
                method,
                full_path,
                headers=headers,
                body=raw_body,
                timeout=self.timeout,
            )
        else:
            assert self.api_url is not None
            req = Request(  # noqa: S310
                f"{self.api_url}{full_path}",
                data=raw_body if method.upper() != "GET" else None,
                headers=headers,
                method=method.upper(),
            )
            try:
                with urlopen(req, timeout=self.timeout) as resp:  # noqa: S310
                    status = resp.status
                    resp_bytes = resp.read()
            except HTTPError as exc:
                status = exc.code
                resp_bytes = exc.read()
            except URLError as exc:
                raise ControlPlaneError(503, "UNREACHABLE", str(exc.reason)) from None

        doc = json.loads(resp_bytes.decode("utf-8")) if resp_bytes.strip() else {}
        if status >= 400:
            err = doc.get("error") if isinstance(doc, Mapping) else None
            code = str(err.get("code") if isinstance(err, Mapping) else "HTTP_ERROR")
            msg = str(err.get("message") if isinstance(err, Mapping) else resp_bytes.decode("utf-8", errors="replace"))
            raise ControlPlaneError(status, code, msg)
        return doc

    def discover_workspace_id(self) -> str:
        doc = self._request("GET", "/auth/bootstrap-context", require_workspace=False)
        wid = doc.get("single_workspace_id") if isinstance(doc, Mapping) else None
        if not wid:
            raise ValueError(
                "Multiple workspaces exist; specify --workspace-id or AOF_WORKSPACE_ID"
            )
        self.workspace_id = str(wid)
        return self.workspace_id

    def resolve_project_id(self, project_ref: str) -> str:
        ref = project_ref.strip()
        try:
            if str(uuid.UUID(ref)) == ref:
                return ref
        except ValueError:
            pass
        page = 1
        while True:
            doc = self._request("GET", f"/projects?{urlencode({'page': page, 'page_size': 100})}")
            items = doc.get("items") or []
            for item in items:
                if item.get("slug") == ref or item.get("id") == ref:
                    return str(item["id"])
            if len(items) < 100 or page * 100 >= int(doc.get("total") or 0):
                break
            page += 1
        raise ControlPlaneError(404, "PROJECT_NOT_FOUND", f"Project '{ref}' not found in workspace")

    def fetch_dataset_cases(
        self,
        *,
        project_ref: str | None,
        dataset_version_id: str | None = None,
        dataset_ref: str | None = None,
        version_tag: str | None = None,
    ) -> tuple[list[EvalCase], str, str]:
        if not project_ref:
            raise ValueError("project slug or ID is required to fetch a Control Plane dataset")
        project_id = self.resolve_project_id(project_ref)
        datasets_doc = self._request(
            "GET", f"/datasets?{urlencode({'project_id': project_id, 'page_size': 200})}"
        )
        for ds_item in datasets_doc.get("items") or ():
            if dataset_ref and ds_item.get("id") != dataset_ref and ds_item.get("name") != dataset_ref:
                continue
            vers_doc = self._request(
                "GET", f"/datasets/{ds_item['id']}/versions?page_size=200"
            )
            for ver in vers_doc.get("items") or ():
                if dataset_version_id and ver.get("id") != dataset_version_id:
                    continue
                if version_tag and ver.get("version_tag") != version_tag:
                    continue
                exp = self._request(
                    "GET", f"/datasets/{ds_item['id']}/versions/{ver['version_tag']}/export"
                )
                cases = [EvalCase.from_raw(c, i) for i, c in enumerate(exp.get("cases") or (), 1)]
                return cases, str(ver["id"]), str(ver["version_tag"])
        raise ControlPlaneError(404, "DATASET_VERSION_NOT_FOUND", "Requested Dataset Version not found")

    def resolve_dataset_id(self, *, project_ref: str, dataset_ref: str) -> str:
        ref = dataset_ref.strip()
        try:
            if str(uuid.UUID(ref)) == ref:
                return ref
        except ValueError:
            pass
        project_id = self.resolve_project_id(project_ref)
        datasets_doc = self._request(
            "GET", f"/datasets?{urlencode({'project_id': project_id, 'page_size': 200})}"
        )
        for ds_item in datasets_doc.get("items") or ():
            if ds_item.get("name") == ref or ds_item.get("id") == ref:
                return str(ds_item["id"])
        raise ControlPlaneError(
            404, "DATASET_NOT_FOUND", f"Dataset '{ref}' not found under project '{project_ref}'"
        )

    def parse_failure_logs(
        self,
        *,
        project_ref: str,
        dataset_ref: str,
        payload: str,
        format_hint: str = "auto",
        failed_only: bool = True,
        tag: str | None = None,
        max_score: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        dataset_id = self.resolve_dataset_id(project_ref=project_ref, dataset_ref=dataset_ref)
        body: dict[str, Any] = {
            "payload": payload,
            "format_hint": format_hint,
            "failed_only": failed_only,
            "limit": limit,
        }
        if tag:
            body["tag"] = tag
        if max_score is not None:
            body["max_score"] = max_score
        return dict(
            self._request("POST", f"/datasets/{dataset_id}/candidates/parse-failure-logs", body_obj=body)
        )

    def import_failure_logs(
        self,
        *,
        project_ref: str,
        dataset_ref: str,
        payload: str,
        format_hint: str = "auto",
        failed_only: bool = True,
        tag: str | None = None,
        max_score: str | None = None,
        limit: int = 100,
        selected_record_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        dataset_id = self.resolve_dataset_id(project_ref=project_ref, dataset_ref=dataset_ref)
        body: dict[str, Any] = {
            "payload": payload,
            "format_hint": format_hint,
            "failed_only": failed_only,
            "limit": limit,
        }
        if tag:
            body["tag"] = tag
        if max_score is not None:
            body["max_score"] = max_score
        if selected_record_ids is not None:
            body["selected_record_ids"] = selected_record_ids
        return dict(
            self._request("POST", f"/datasets/{dataset_id}/candidates/import-failure-logs", body_obj=body)
        )

    def submit_local_eval(
        self,
        result: EvalSuiteResult,
        *,
        project_ref: str | None = None,
        branch: str = "local",
        commit_sha: str | None = None,
        base_eval_run_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        target_proj = project_ref or result.project
        if not target_proj:
            raise ValueError(
                "Project slug or ID is required to push results (`Eval(project=...)`, `--project`, or `AOF_PROJECT`)"
            )
        project_id = self.resolve_project_id(target_proj)
        payload: dict[str, Any] = {
            "suite_name": result.suite_name,
            "branch": branch or "local",
            "commit_sha": commit_sha,
            "base_eval_run_id": base_eval_run_id,
            "report": result.report,
        }
        if result.dataset_version_id:
            payload["dataset_version_id"] = result.dataset_version_id
        else:
            ds_spec: dict[str, Any] = {
                "name": result.suite_name,
                "cases": [c.to_dataset_case() for c in result.cases],
            }
            if result.version_tag:
                ds_spec["version_tag"] = result.version_tag
            payload["dataset"] = ds_spec

        idem = idempotency_key or f"local-sdk-{uuid.uuid4()}"
        submission = self._request(
            "POST",
            f"/projects/{project_id}/local-eval-runs",
            body_obj=payload,
            extra_headers={"Idempotency-Key": idem},
        )
        result.submission = submission
        return submission
