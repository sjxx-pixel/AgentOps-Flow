"""Live zero-port Desktop IPC tests (Windows Named Pipe / POSIX Unix Socket) & MCP auto-wake."""

from __future__ import annotations

from io import StringIO
import json
import os
from pathlib import Path
import threading
import uuid

from fastapi import FastAPI
from fastapi.responses import StreamingResponse

from app.core.config import Settings
from app.desktop_ipc import (
    DesktopIPCServer,
    pipe_request,
    pipe_stream_request,
)
from app.main import create_app
from app.mcp.__main__ import run_stdio_bridge


def _test_pipe_path(tmp_path: Path, label: str) -> str:
    suffix = uuid.uuid4().hex[:10]
    if os.name == "nt":
        return f"\\\\.\\pipe\\aof-test-{label}-{suffix}"
    return str(tmp_path / f"aof-test-{label}-{suffix}.sock")


def _make_settings(tmp_path: Path) -> Settings:
    return Settings(
        database_url=f"sqlite:///{(tmp_path / 'desktop.db').as_posix()}",
        artifacts_dir=tmp_path / "artifacts",
        secret_key_file=tmp_path / "master.key",
        local_git_roots=(tmp_path / "repos",),
        bootstrap_admin_password=None,
        jwt_secret_key=None,
        agentopsflow_master_key=None,
        enable_background_reconciler=False,
    )


def test_desktop_ipc_zero_port_api_mcp_and_auto_wake(tmp_path):
    settings = _make_settings(tmp_path)
    app = create_app(settings)
    pipe_path = _test_pipe_path(tmp_path, "full")
    server = DesktopIPCServer(app, pipe_path)
    server.start()
    try:
        # 1. Zero-port health & bootstrap-context
        status, _, body = pipe_request(pipe_path, method="GET", path="/api/v1/system/health")
        assert status == 200 and json.loads(body) == {"status": "ok"}

        status, _, bctx = pipe_request(
            pipe_path, method="GET", path="/api/v1/auth/bootstrap-context"
        )
        assert status == 200
        ws_id = json.loads(bctx)["single_workspace_id"]
        assert ws_id

        # 2. Login + mint AgentApiToken over Named Pipe (0 TCP ports!)
        password = (settings.secret_key_file.parent / "bootstrap_admin_secret.txt").read_text()
        status, _, login_body = pipe_request(
            pipe_path,
            method="POST",
            path="/api/v1/auth/login",
            headers={"Content-Type": "application/json", "X-Workspace-Id": ws_id},
            body=json.dumps({"subject": "admin", "password": password}).encode(),
        )
        assert status == 200, login_body
        jwt_token = json.loads(login_body)["access_token"]

        auth_headers = {
            "Authorization": f"Bearer {jwt_token}",
            "X-Workspace-Id": ws_id,
            "Content-Type": "application/json",
        }
        status, _, tok_body = pipe_request(
            pipe_path,
            method="POST",
            path="/api/v1/agent-tokens",
            headers=auth_headers,
            body=json.dumps({"name": "Desktop MCP", "role": "operator"}).encode(),
        )
        assert status == 201, tok_body
        mcp_token = json.loads(tok_body)["token"]

        # Verify aof_tok_ is STILL blocked from normal REST even over desktop Named Pipe!
        status, _, _ = pipe_request(
            pipe_path,
            method="GET",
            path="/api/v1/credentials",
            headers={"Authorization": f"Bearer {mcp_token}", "X-Workspace-Id": ws_id},
        )
        assert status == 401

        # 3. MCP stdio bridge over zero-port Named Pipe (initialize + tools/list = 16 tools)
        stdin_buf = StringIO(
            "\n".join(
                [
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": 1,
                            "method": "initialize",
                            "params": {"protocolVersion": "2025-03-26"},
                        }
                    ),
                    json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                    json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
                ]
            )
            + "\n"
        )
        stdout_buf = StringIO()
        stderr_buf = StringIO()
        rc = run_stdio_bridge(
            pipe=pipe_path,
            token=mcp_token,
            stdin=stdin_buf,
            stdout=stdout_buf,
            stderr=stderr_buf,
        )
        assert rc == 0
        frames = [json.loads(line) for line in stdout_buf.getvalue().splitlines() if line.strip()]
        assert len(frames) == 2
        assert frames[0]["result"]["serverInfo"]["name"] == "agentopsflow"
        assert len(frames[1]["result"]["tools"]) == 18
        assert any(t["name"] == "capture_local_snapshot" for t in frames[1]["result"]["tools"])
        assert any(t["name"] == "get_host_command" for t in frames[1]["result"]["tools"])
        assert any(t["name"] == "list_source_snapshots" for t in frames[1]["result"]["tools"])
        assert mcp_token not in stdout_buf.getvalue()
        assert mcp_token not in stderr_buf.getvalue()
    finally:
        server.stop()

    # 4. Auto-wake test: pipe is now OFFLINE; launcher starts a fresh DesktopIPCServer on demand!
    wake_pipe = _test_pipe_path(tmp_path, "wake")
    fake_exe = tmp_path / "AgentOpsFlow.exe"
    fake_exe.write_bytes(b"stub")
    woken_server: list[DesktopIPCServer] = []

    def _simulate_desktop_launch(_exe: Path) -> None:
        srv = DesktopIPCServer(create_app(settings), wake_pipe)
        woken_server.append(srv)
        threading.Thread(target=srv.start, daemon=True).start()

    try:
        # First with auto_wake=False -> clean JSON-RPC -32000 error
        out_off = StringIO()
        err_off = StringIO()
        run_stdio_bridge(
            pipe=wake_pipe,
            token=mcp_token,
            auto_wake=False,
            desktop_exe=fake_exe,
            stdin=StringIO(json.dumps({"jsonrpc": "2.0", "id": 9, "method": "ping"}) + "\n"),
            stdout=out_off,
            stderr=err_off,
        )
        assert json.loads(out_off.getvalue().strip())["error"]["code"] == -32000

        # Now with auto_wake=True -> seamlessly launches backend to tray & succeeds!
        out_on = StringIO()
        err_on = StringIO()
        run_stdio_bridge(
            pipe=wake_pipe,
            token=mcp_token,
            auto_wake=True,
            desktop_exe=fake_exe,
            launcher=_simulate_desktop_launch,
            stdin=StringIO(json.dumps({"jsonrpc": "2.0", "id": 10, "method": "ping"}) + "\n"),
            stdout=out_on,
            stderr=err_on,
        )
        assert json.loads(out_on.getvalue().strip())["result"] == {}
        assert "waking silently to tray" in err_on.getvalue().lower()
    finally:
        for srv in woken_server:
            srv.stop()


def test_desktop_ipc_streaming_sse_over_pipe(tmp_path):
    mini = FastAPI()

    @mini.get("/sse")
    async def sse():
        async def _gen():
            yield b"id: 1\nevent: log\ndata: {\"msg\":\"alpha\"}\n\n"
            yield b"id: 2\nevent: log\ndata: {\"msg\":\"beta\"}\n\n"

        return StreamingResponse(_gen(), media_type="text/event-stream")

    pipe_path = _test_pipe_path(tmp_path, "sse")
    srv = DesktopIPCServer(mini, pipe_path)
    srv.start()
    try:
        frames = list(pipe_stream_request(pipe_path, method="GET", path="/sse"))
        assert frames[0]["type"] == "headers" and frames[0]["status"] == 200
        chunks = [f for f in frames if f["type"] == "chunk"]
        assert len(chunks) >= 1
        import base64

        joined = b"".join(base64.b64decode(c["data_b64"]) for c in chunks).decode("utf-8")
        assert "alpha" in joined and "beta" in joined
    finally:
        srv.stop()


def test_hostd_client_zero_port_pipe_transport(tmp_path):
    """Verify hostd Client speaks to DesktopIPCServer strictly over pipe:// / unix:// (0 TCP ports)."""
    import sys

    hostd_root = str(Path(__file__).resolve().parents[2] / "hostd")
    if hostd_root not in sys.path:
        sys.path.insert(0, hostd_root)
    from aof_hostd.client import Client, RequestError
    from aof_hostd.config import loopback

    pipe_path = _test_pipe_path(tmp_path, "hostd")
    endpoint = f"pipe://{pipe_path}" if os.name == "nt" else f"unix://{pipe_path}"
    assert loopback(endpoint) == endpoint

    mini = FastAPI()

    @mini.post("/api/v1/local-workspace/companion/pair")
    async def pair_stub(payload: dict):
        return {"paired": True, "echo": payload.get("token")}

    srv = DesktopIPCServer(mini, pipe_path)
    srv.start()
    try:
        class _FakeConfig:
            data = {
                "control_plane_url": endpoint,
                "device_key_id": "dk-1",
                "device_secret": "sec-1",
            }

        client = Client(_FakeConfig())  # type: ignore[arg-type]
        res = client.request("/pair", {"token": "pair-ok"})
        assert res == {"paired": True, "echo": "pair-ok"}

        # Non-2xx returns structured RequestError cleanly
        try:
            client.request("/pair/missing", {"token": "x"})
            raise AssertionError("Expected RequestError")
        except RequestError as exc:
            assert exc.status == 404
    finally:
        srv.stop()


def test_desktop_settings_auto_login_persists_across_restarts(tmp_path):
    """Desktop nested layout + persistent auto-login + custom password change."""
    from app.desktop_ipc import (
        _build_desktop_settings,
        desktop_runtime_info_path,
        read_desktop_runtime_info,
        write_desktop_runtime_info,
    )

    settings = _build_desktop_settings(tmp_path)
    settings.enable_background_reconciler = False
    assert (tmp_path / "db").is_dir()
    assert (tmp_path / "keys").is_dir()
    assert (tmp_path / "artifacts").is_dir()
    assert (tmp_path / "workspaces").is_dir()
    write_desktop_runtime_info({"pipe": "p1"}, tmp_path)
    assert desktop_runtime_info_path(tmp_path) == tmp_path / "runtime" / "desktop_runtime.json"
    assert read_desktop_runtime_info(tmp_path) == {"pipe": "p1"}

    pipe_path = _test_pipe_path(tmp_path, "relogin")
    pw = (tmp_path / "keys" / "bootstrap_admin_secret.txt").read_text(encoding="utf-8").strip()
    assert len(pw) >= 20

    ws_id = ""
    jwt_token = ""
    for _attempt in range(2):
        srv = DesktopIPCServer(create_app(settings), pipe_path)
        srv.start()
        try:
            status, _, bctx = pipe_request(
                pipe_path, method="GET", path="/api/v1/auth/bootstrap-context"
            )
            assert status == 200
            ws_id = json.loads(bctx)["single_workspace_id"]
            status, _, login_body = pipe_request(
                pipe_path,
                method="POST",
                path="/api/v1/auth/login",
                headers={"Content-Type": "application/json", "X-Workspace-Id": ws_id},
                body=json.dumps({"subject": "admin", "password": pw}).encode(),
            )
            assert status == 200, login_body
            jwt_token = json.loads(login_body)["access_token"]
            assert jwt_token
        finally:
            srv.stop()

    # Set a custom password from the installation session (without current_password), then verify restart persistence
    srv = DesktopIPCServer(create_app(settings), pipe_path)
    srv.start()
    try:
        auth = {
            "Authorization": f"Bearer {jwt_token}",
            "X-Workspace-Id": ws_id,
            "Content-Type": "application/json",
        }
        st_pw, _, body_pw = pipe_request(
            pipe_path,
            method="POST",
            path="/api/v1/auth/password",
            headers=auth,
            body=json.dumps({"new_password": "MyCustomPassword!2026"}).encode(),
        )
        assert st_pw == 200 and json.loads(body_pw) == {"updated": True}

        # Subsequent password change without current_password must be rejected (400)
        st_req, _, body_req = pipe_request(
            pipe_path,
            method="POST",
            path="/api/v1/auth/password",
            headers=auth,
            body=json.dumps({"new_password": "AnotherPassword!2026"}).encode(),
        )
        assert st_req == 400 and json.loads(body_req)["error"]["code"] == "CURRENT_PASSWORD_REQUIRED"

        # Old installation secret no longer logs in; custom password logs in
        st_old, _, _ = pipe_request(
            pipe_path,
            method="POST",
            path="/api/v1/auth/login",
            headers={"Content-Type": "application/json", "X-Workspace-Id": ws_id},
            body=json.dumps({"subject": "admin", "password": pw}).encode(),
        )
        assert st_old == 401
        st_new, _, _ = pipe_request(
            pipe_path,
            method="POST",
            path="/api/v1/auth/login",
            headers={"Content-Type": "application/json", "X-Workspace-Id": ws_id},
            body=json.dumps({"subject": "admin", "password": "MyCustomPassword!2026"}).encode(),
        )
        assert st_new == 200
    finally:
        srv.stop()

    # Restarting backend with _build_desktop_settings preserves the user's custom password
    srv2 = DesktopIPCServer(create_app(_build_desktop_settings(tmp_path)), pipe_path)
    srv2.start()
    try:
        st_persist, _, _ = pipe_request(
            pipe_path,
            method="POST",
            path="/api/v1/auth/login",
            headers={"Content-Type": "application/json", "X-Workspace-Id": ws_id},
            body=json.dumps({"subject": "admin", "password": "MyCustomPassword!2026"}).encode(),
        )
        assert st_persist == 200
    finally:
        srv2.stop()


def test_desktop_ipc_incremental_sse_nonblocking_and_disconnect(tmp_path):
    """Verify SSE streams incrementally (chunk 1 arrives BEFORE chunk 2 is emitted),
    never blocks the ASGI event loop for concurrent requests, and signals http.disconnect."""
    import asyncio
    import base64
    import socket

    from fastapi import Response

    from app.desktop_ipc import (
        _LENGTH_STRUCT,
        _open_win32_client_handle,
        _read_json_frame,
        _sock_read_exact,
        _win32_read_exact,
        _win32_write_all,
        _write_json_frame,
    )

    mini = FastAPI()

    # Exercise BaseHTTPMiddleware (same pattern as app.main.create_app) to verify no buffering!
    @mini.middleware("http")
    async def add_header(request, call_next):
        resp = await call_next(request)
        resp.headers["X-Test-Middleware"] = "1"
        return resp

    release_chunk2_holder: list[asyncio.Event] = []
    disconnected_evt = threading.Event()

    @mini.get("/ping")
    async def ping():
        return {"ok": True}

    @mini.get("/sse-204")
    async def sse_204():
        return Response(status_code=204, headers={"Cache-Control": "no-cache"})

    @mini.get("/sse-incremental")
    async def sse_incremental():
        gate = asyncio.Event()
        release_chunk2_holder.append(gate)

        async def _gen():
            yield b'id: 1\nevent: log\ndata: {"seq":1}\n\n'
            await gate.wait()
            yield b'id: 2\nevent: log\ndata: {"seq":2}\n\n'

        return StreamingResponse(_gen(), media_type="text/event-stream")

    @mini.get("/sse-disconnect")
    async def sse_disconnect():
        async def _gen():
            try:
                yield b'id: 1\nevent: log\ndata: {"seq":1}\n\n'
                while True:
                    await asyncio.sleep(0.05)
                    yield b'id: 2\nevent: log\ndata: {"seq":2}\n\n'
            finally:
                disconnected_evt.set()

        return StreamingResponse(_gen(), media_type="text/event-stream")

    pipe_path = _test_pipe_path(tmp_path, "sse-inc")
    srv = DesktopIPCServer(mini, pipe_path)
    srv.start()
    try:
        # 1. Incremental delivery: chunk 1 MUST arrive BEFORE release_chunk2 is ever set!
        stream_iter = pipe_stream_request(pipe_path, method="GET", path="/sse-incremental")
        hdr = next(stream_iter)
        assert hdr["type"] == "headers" and hdr["status"] == 200
        chunk1 = next(stream_iter)
        assert chunk1["type"] == "chunk"
        assert '"seq":1' in base64.b64decode(chunk1["data_b64"]).decode("utf-8")
        assert len(release_chunk2_holder) == 1
        assert not release_chunk2_holder[0].is_set()

        # Concurrent non-streaming request succeeds immediately while SSE stream is paused!
        st_ping, _, ping_body = pipe_request(pipe_path, method="GET", path="/ping")
        assert st_ping == 200 and json.loads(ping_body) == {"ok": True}

        # Now release chunk 2 and verify clean completion.
        assert srv._loop is not None
        srv._loop.call_soon_threadsafe(release_chunk2_holder[0].set)
        chunk2 = next(stream_iter)
        assert chunk2["type"] == "chunk"
        assert '"seq":2' in base64.b64decode(chunk2["data_b64"]).decode("utf-8")
        assert list(stream_iter) == []

        # 2. HTTP 204 returns headers(204) and ends cleanly with zero chunks.
        frames_204 = list(pipe_stream_request(pipe_path, method="GET", path="/sse-204"))
        assert len(frames_204) == 1
        assert frames_204[0]["type"] == "headers" and frames_204[0]["status"] == 204

        # 3. Client closing pipe mid-stream triggers ASGI http.disconnect cleanly!
        req_frame = {
            "method": "GET",
            "path": "/sse-disconnect",
            "headers": {},
            "body_b64": "",
            "stream": True,
        }
        if os.name == "nt":
            kernel32, handle = _open_win32_client_handle(pipe_path, timeout=5.0)
            try:
                _write_json_frame(lambda b: _win32_write_all(kernel32, handle, b), req_frame)
                kernel32.FlushFileBuffers(handle)
                h_frame = _read_json_frame(lambda n: _win32_read_exact(kernel32, handle, n))
                c_frame = _read_json_frame(lambda n: _win32_read_exact(kernel32, handle, n))
                assert h_frame["type"] == "headers" and c_frame["type"] == "chunk"
            finally:
                kernel32.CloseHandle(handle)
        else:
            af_unix = getattr(socket, "AF_UNIX", None)
            assert af_unix is not None
            conn = socket.socket(af_unix, socket.SOCK_STREAM)
            conn.settimeout(5.0)
            try:
                conn.connect(pipe_path)
                _write_json_frame(conn.sendall, req_frame)
                h_frame = _read_json_frame(lambda n: _sock_read_exact(conn, n))
                c_frame = _read_json_frame(lambda n: _sock_read_exact(conn, n))
                assert h_frame["type"] == "headers" and c_frame["type"] == "chunk"
            finally:
                conn.close()
        assert _LENGTH_STRUCT.size == 4
        assert disconnected_evt.wait(timeout=3.0), "ASGI generator did not receive http.disconnect"
    finally:
        srv.stop()


def test_mcp_stdio_bridge_utf8_chinese_under_cp936_locale(tmp_path, monkeypatch):
    """Simulate Windows cp936 (GBK) TextIOWrapper stdio and verify Chinese + emoji/checkmarks roundtrip."""
    import io
    import sys

    mini = FastAPI()

    @mini.post("/mcp")
    async def mcp_echo(payload: dict):
        name = payload.get("params", {}).get("name", "")
        return {
            "jsonrpc": "2.0",
            "id": payload.get("id"),
            "result": {"echo": name, "project": "中文项目 ✓ 🚀"},
        }

    pipe_path = _test_pipe_path(tmp_path, "mcp-utf8")
    srv = DesktopIPCServer(mini, pipe_path)
    srv.start()
    try:
        req_line = (
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 42,
                    "method": "tools/call",
                    "params": {"name": "中文工具", "note": "测试参数 ✓"},
                },
                ensure_ascii=False,
            )
            + "\n"
        )
        raw_in = io.BytesIO(req_line.encode("utf-8"))
        raw_out = io.BytesIO()
        raw_err = io.BytesIO()

        # Simulate Windows cp936 (GBK) stdio handles (with surrogateescape on stdin as CPython does on Windows)
        gbk_in = io.TextIOWrapper(raw_in, encoding="cp936", errors="surrogateescape")
        gbk_out = io.TextIOWrapper(raw_out, encoding="cp936")
        gbk_err = io.TextIOWrapper(raw_err, encoding="cp936")

        rc = run_stdio_bridge(
            pipe=pipe_path,
            token="aof_tok_test_utf8",
            stdin=gbk_in,
            stdout=gbk_out,
            stderr=gbk_err,
        )
        assert rc == 0
        out_text = raw_out.getvalue().decode("utf-8")
        parsed = json.loads(out_text.strip())
        assert parsed["id"] == 42
        assert parsed["result"]["echo"] == "中文工具"
        assert parsed["result"]["project"] == "中文项目 ✓ 🚀"
    finally:
        srv.stop()

    # Also verify aof_sidecar._configure_utf8_stdio() reconfigures cp936 sys.stdin/stdout/stderr
    sidecar_dir = str(Path(__file__).resolve().parents[2] / "desktop" / "sidecar")
    if sidecar_dir not in sys.path:
        sys.path.insert(0, sidecar_dir)
    import aof_sidecar

    sim_in = io.TextIOWrapper(io.BytesIO(), encoding="cp936")
    sim_out = io.TextIOWrapper(io.BytesIO(), encoding="cp936")
    sim_err = io.TextIOWrapper(io.BytesIO(), encoding="cp936")
    monkeypatch.setattr(sys, "stdin", sim_in)
    monkeypatch.setattr(sys, "stdout", sim_out)
    monkeypatch.setattr(sys, "stderr", sim_err)
    aof_sidecar._configure_utf8_stdio()
    assert sim_in.encoding.lower() == "utf-8"
    assert sim_out.encoding.lower() == "utf-8"
    assert sim_err.encoding.lower() == "utf-8"
    assert sim_err.errors == "replace"


def test_desktop_ipc_error_frames_and_first_pipe_instance(tmp_path):
    """Oversized responses (>16 MiB framed) and unhandled ASGI exceptions return structured JSON error frames."""
    from fastapi import Response
    import pytest

    mini = FastAPI()

    @mini.get("/huge")
    async def huge():
        # 13 MiB raw -> ~17.3 MiB base64 JSON frame (> 16 MiB MAX_IPC_FRAME_BYTES)
        return Response(content=b"A" * (13 * 1024 * 1024), media_type="application/octet-stream")

    @mini.get("/crash")
    async def crash():
        raise RuntimeError("boom-unhandled")

    @mini.get("/sse-crash")
    async def sse_crash():
        async def _gen():
            yield b"data: part1\n\n"
            raise RuntimeError("mid-stream-boom")

        return StreamingResponse(_gen(), media_type="text/event-stream")

    pipe_path = _test_pipe_path(tmp_path, "errframes")
    srv = DesktopIPCServer(mini, pipe_path)
    srv.start()
    try:
        # 1. Oversized non-streaming response -> structured 413 JSON error frame (not dropped pipe)
        st_huge, hdr_huge, body_huge = pipe_request(pipe_path, method="GET", path="/huge")
        assert st_huge == 413
        assert "application/json" in hdr_huge.get("content-type", "")
        assert json.loads(body_huge)["error"]["code"] == "PAYLOAD_TOO_LARGE"

        # 2. Unhandled ASGI exception -> structured 500 JSON error frame (not dropped pipe)
        st_err, _, body_err = pipe_request(pipe_path, method="GET", path="/crash")
        assert st_err == 500
        assert json.loads(body_err)["error"]["code"] == "INTERNAL_ERROR"

        # 3. Mid-stream exception -> headers + chunk + structured error frame (no transport exception)
        frames = list(pipe_stream_request(pipe_path, method="GET", path="/sse-crash"))
        assert frames[0]["type"] == "headers" and frames[0]["status"] == 200
        assert any(f["type"] == "chunk" for f in frames)
        assert frames[-1]["type"] == "error"
        assert "RuntimeError" in (frames[-1].get("message") or "")

        # 4. On Windows, FILE_FLAG_FIRST_PIPE_INSTANCE blocks a duplicate server from binding the same pipe
        if os.name == "nt":
            dup = DesktopIPCServer(mini, pipe_path)
            with pytest.raises(OSError):
                dup.start()
            dup.stop()
    finally:
        srv.stop()


def test_desktop_session_ttl_12h_and_auth_refresh(tmp_path: Path):
    """Desktop 0-port mode grants 12-hour JWTs and supports authenticated human POST /auth/refresh."""
    from datetime import datetime, timezone

    from app.desktop_ipc import _build_desktop_settings
    from app.main import create_app

    data_dir = tmp_path / "desktop-ttl"
    settings = _build_desktop_settings(data_dir)
    assert settings.session_ttl_minutes == 720
    app = create_app(settings)
    pipe_path = _test_pipe_path(tmp_path, "ttl-refresh")
    server = DesktopIPCServer(app, pipe_path)
    server.start()
    try:
        st, _, bctx_raw = pipe_request(pipe_path, method="GET", path="/api/v1/auth/bootstrap-context")
        assert st == 200
        ws_id = json.loads(bctx_raw)["single_workspace_id"]
        pw = (data_dir / "keys" / "bootstrap_admin_secret.txt").read_text(encoding="utf-8").strip()

        st, hdrs, login_raw = pipe_request(
            pipe_path,
            method="POST",
            path="/api/v1/auth/login",
            headers={"Content-Type": "application/json", "X-Workspace-Id": ws_id},
            body=json.dumps({"subject": "admin", "password": pw}).encode("utf-8"),
        )
        assert st == 200, login_raw
        grant = json.loads(login_raw)
        exp = datetime.fromisoformat(grant["expires_at"].replace("Z", "+00:00"))
        remaining_hours = (exp - datetime.now(timezone.utc)).total_seconds() / 3600.0
        assert 11.5 <= remaining_hours <= 12.1

        # Authenticated human session can silently refresh via POST /api/v1/auth/refresh
        st_ref, hdr_ref, ref_raw = pipe_request(
            pipe_path,
            method="POST",
            path="/api/v1/auth/refresh",
            headers={
                "Authorization": f"Bearer {grant['access_token']}",
                "X-Workspace-Id": ws_id,
            },
        )
        assert st_ref == 200, ref_raw
        assert "no-store" in hdr_ref.get("cache-control", "")
        refreshed = json.loads(ref_raw)
        assert refreshed["access_token"]
        assert refreshed["expires_at"]

        # Unauthenticated refresh is rejected with 401
        st_unauth, _, _ = pipe_request(
            pipe_path,
            method="POST",
            path="/api/v1/auth/refresh",
            headers={"X-Workspace-Id": ws_id},
        )
        assert st_unauth == 401
    finally:
        server.stop()


def test_desktop_ipc_worker_fetch_lifecycle_and_zero_port_when_idle(tmp_path: Path):
    """Verify narrow 2-route worker-fetch listener starts ONLY on authorized control toggle,
    blocks all non-allowlisted endpoints (403), and returns strictly to 0 TCP ports when stopped."""
    import socket
    import httpx

    settings = _make_settings(tmp_path)
    app = create_app(settings)
    pipe_path = _test_pipe_path(tmp_path, "worker-fetch")
    server = DesktopIPCServer(app, pipe_path)
    server.start()
    try:
        ctl_headers = {
            "X-AOF-Desktop-Control-Token": server.worker_fetch_control_token,
            "Content-Type": "application/json",
        }
        # 1. Idle by default: 0 TCP ports open
        st0, _, body0 = pipe_request(
            pipe_path,
            method="GET",
            path="/_desktop/worker-fetch/status",
            headers=ctl_headers,
        )
        assert st0 == 200 and json.loads(body0)["running"] is False

        # 2. Unauthorized control toggle (missing or wrong token) is rejected with 403
        st_no_tok, _, _ = pipe_request(
            pipe_path,
            method="POST",
            path="/_desktop/worker-fetch/start",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"host": "127.0.0.1", "port": 0}).encode(),
        )
        assert st_no_tok == 403

        # 3. Wildcard / link-local / public bind hosts are strictly rejected (422)
        for bad_host in ("0.0.0.0", "169.254.169.254", "8.8.8.8"):
            st_bad, _, _ = pipe_request(
                pipe_path,
                method="POST",
                path="/_desktop/worker-fetch/start",
                headers=ctl_headers,
                body=json.dumps({"host": bad_host, "port": 0}).encode(),
            )
            assert st_bad == 422

        # 4. Authorized start binds strictly 127.0.0.1:<ephemeral>
        st_start, _, body_start = pipe_request(
            pipe_path,
            method="POST",
            path="/_desktop/worker-fetch/start",
            headers=ctl_headers,
            body=json.dumps({"host": "127.0.0.1", "port": 0}).encode(),
        )
        assert st_start == 200, body_start
        info = json.loads(body_start)
        assert info["running"] is True
        assert info["host"] == "127.0.0.1"
        bound_port = int(info["port"])
        assert bound_port > 0
        base_url = f"http://127.0.0.1:{bound_port}"

        with httpx.Client(base_url=base_url, trust_env=False, timeout=5.0) as hc:
            # Non-allowlisted routes & non-GET methods MUST return 403
            for method, path in (
                ("GET", "/api/v1/system/health"),
                ("GET", "/api/v1/credentials"),
                ("POST", "/api/v1/auth/login"),
                ("GET", "/openapi.json"),
                ("GET", "/docs"),
                ("POST", f"/api/v1/eval-executions/{uuid.uuid4()}/dataset-inputs"),
            ):
                resp = hc.request(method, path)
                assert resp.status_code == 403, f"Expected 403 for {method} {path}, got {resp.status_code}"

            # Allowlisted dataset-inputs and source-snapshots routes reach real handlers (401/404, NOT 403)
            r_eval = hc.get(
                f"/api/v1/eval-executions/{uuid.uuid4()}/dataset-inputs",
                headers={
                    "X-Workspace-Id": str(uuid.uuid4()),
                    "X-AOF-Execution-Token": "invalid-token",
                },
            )
            assert r_eval.status_code in (401, 404), r_eval.text

            r_snap = hc.get(
                f"/api/v1/source-snapshots/{uuid.uuid4()}/download",
                headers={
                    "X-Workspace-Id": str(uuid.uuid4()),
                    "X-AOF-Snapshot-Token": "invalid-token",
                },
            )
            assert r_snap.status_code in (401, 403, 404), r_snap.text
            assert (
                r_snap.json()["error"]["message"]
                != "Endpoint not permitted on worker fetch listener"
            )

        # 5. Stop closes TCP listener completely -> 0 open TCP ports again
        st_stop, _, body_stop = pipe_request(
            pipe_path,
            method="POST",
            path="/_desktop/worker-fetch/stop",
            headers=ctl_headers,
        )
        assert st_stop == 200 and json.loads(body_stop)["running"] is False

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.settimeout(1.0)
            assert probe.connect_ex(("127.0.0.1", bound_port)) != 0
    finally:
        server.stop()
