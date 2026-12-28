"""Regression tests for hostd audit fixes (#7 items #1, #4, #5, #6a/b, #7, #8, #11)."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from datetime import UTC, datetime, timedelta
import json
import locale
import os
from pathlib import Path
import shutil
import socket
import struct
import sys
import threading
import time
from uuid import uuid4

import pytest

from aof_hostd import cli
from aof_hostd import client as hostd_client
from aof_hostd import process as hostd_process
from aof_hostd.agent import HostAgent
from aof_hostd.config import Config, state_lock
from aof_hostd.log_buffer import PipeCollector
from aof_hostd.process import ManagedProcessIdentity, launch
from aof_hostd.process_win32 import Win32ProcessManager
from aof_hostd.project_discovery import _venv_python_exists, inspect_project

windows = pytest.mark.skipif(sys.platform != "win32", reason="Windows-only runtime test")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _make_venv(project_dir: Path, name: str = ".venv") -> Path:
    py = (
        project_dir / name / "Scripts" / "python.exe"
        if os.name == "nt"
        else project_dir / name / "bin" / "python"
    )
    py.parent.mkdir(parents=True, exist_ok=True)
    py.write_bytes(b"")
    return py


def _base_py_spec(args: list[str] | None = None, port: int = 8000) -> dict:
    return {
        "executable": "python",
        "args": args or ["main.py"],
        "shell": False,
        "port": port,
        "bind_address": "127.0.0.1",
        "relative_path": ".",
        "relative_root": ".",
    }


def test_frozen_host_default_resolves_system_python_not_sidecar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "main.py").write_text("app = object()\n", encoding="utf-8")
    fake_sidecar = str((tmp_path / "aof-sidecar.exe").resolve())
    fake_python = str((tmp_path / "Python312" / "python.exe").resolve())

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", fake_sidecar)

    # 1. Resolves system Python instead of sys.executable (aof-sidecar.exe)
    monkeypatch.setattr(
        shutil,
        "which",
        lambda name: fake_python if name in ("python.exe", "python", "python3") else None,
    )
    _, argv_script, _ = launch(tmp_path, _base_py_spec(["main.py"]))
    assert argv_script[0] == fake_python
    assert argv_script[0] != fake_sidecar

    _, argv_uv, _ = launch(tmp_path, _base_py_spec(["-m", "uvicorn", "main:app"]))
    assert argv_uv[0] == fake_python
    assert argv_uv[1:4] == ["-m", "uvicorn", "main:app"]

    # 2. Excludes sys.executable if shutil.which returns it first, falls back to next name
    def _which_sidecar_first(name: str) -> str | None:
        if name in ("python.exe", "python3"):
            return fake_sidecar
        if name == "python":
            return fake_python
        return None

    monkeypatch.setattr(shutil, "which", _which_sidecar_first)
    _, argv_fallback, _ = launch(tmp_path, _base_py_spec(["main.py"]))
    assert argv_fallback[0] == fake_python

    # 3. Missing system Python fails cleanly with PYTHON_ENV_UNAVAILABLE
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    with pytest.raises(ValueError, match="PYTHON_ENV_UNAVAILABLE"):
        launch(tmp_path, _base_py_spec(["main.py"]))

    # 4. Only sys.executable found -> also PYTHON_ENV_UNAVAILABLE
    monkeypatch.setattr(shutil, "which", lambda _name: fake_sidecar)
    with pytest.raises(ValueError, match="PYTHON_ENV_UNAVAILABLE"):
        launch(tmp_path, _base_py_spec(["main.py"]))


@windows
def test_live_root_hot_reload_without_killing_hostd_or_losing_runtimes(
    tmp_path: Path,
) -> None:
    root_a = tmp_path / "root_a"
    root_b = tmp_path / "root_b"
    root_a.mkdir()
    root_b.mkdir()
    (root_a / "main.py").write_text(
        "import http.server, os\n"
        "s = http.server.HTTPServer(('127.0.0.1', int(os.environ['PORT'])), http.server.BaseHTTPRequestHandler)\n"
        "s.serve_forever()\n",
        encoding="utf-8",
    )
    (root_b / "app.py").write_text("print('root b')\n", encoding="utf-8")

    state_dir = tmp_path / "state"
    cfg = Config(state_dir)
    cfg.data.update(host_id="host-live", workspace_id="ws-1", roots={"ra": str(root_a)})
    cfg.save()

    class _DummyClient:
        def request(self, path: str, body=None):
            if path == "/runtimes/active":
                return []
            if path == "/poll":
                return {"commands": []}
            return {}

    mgr = Win32ProcessManager()
    agent = HostAgent(cfg, mgr, _DummyClient())
    port = _free_port()
    rt_id = str(uuid4())
    tok = str(uuid4())
    exp = (datetime.now(UTC) + timedelta(seconds=60)).isoformat()

    # Hold hostd.lock exactly as a live `aof-hostd run` companion does
    with (state_dir / "hostd.lock").open("a+b") as hostd_lock:
        cli._acquire_writer_lock(hostd_lock)
        try:
            start_res = agent._execute(
                {
                    "id": "cmd-start-a",
                    "host_id": "host-live",
                    "target_id": rt_id,
                    "command_type": "START",
                    "client_run_token": tok,
                    "expires_at": exp,
                    "payload_json": {
                        **_base_py_spec(["main.py"], port=port),
                        "host_id": "host-live",
                        "opaque_root_key": "ra",
                        "service_version": 1,
                    },
                }
            )
            assert start_res["observation"]["status"] == "RUNNING"
            ident = ManagedProcessIdentity(
                cfg.data["active_runtimes"][rt_id]["pid"],
                cfg.data["active_runtimes"][rt_id]["process_started_at"],
                cfg.data["active_runtimes"][rt_id]["job_name"],
            )

            # 1. Invoke `root add` while hostd.lock is held and a runtime is live
            cli.main(["--state-dir", str(state_dir), "root", "add", "rb", str(root_b)])

            # Live managed runtime stays alive & persisted alongside new root
            assert mgr.inspect(ident) == "RUNNING"
            disk_after_add = Config(state_dir)
            assert "rb" in disk_after_add.data["roots"]
            assert rt_id in disk_after_add.data["active_runtimes"]

            # 2. HostAgent saving active_runtimes MUST preserve concurrent `rb` root
            agent.active[rt_id]["health"] = "HEALTHY"
            agent.config.save()
            assert "rb" in Config(state_dir).data["roots"]

            # 3. HostAgent hot-reloads `rb` on DISCOVER without restarting
            disc_res = agent._execute(
                {
                    "id": "cmd-disc-b",
                    "host_id": "host-live",
                    "target_id": "root-b",
                    "command_type": "DISCOVER",
                    "client_run_token": str(uuid4()),
                    "expires_at": exp,
                    "payload_json": {"opaque_root_key": "rb", "max_depth": 2},
                }
            )
            assert disc_res["result_json"]["candidates"][0]["relative_path"] == "."

            # 4. Invoke `root remove` while hostd.lock is held
            cli.main(["--state-dir", str(state_dir), "root", "remove", "rb"])
            assert mgr.inspect(ident) == "RUNNING"
            disk_after_rm = Config(state_dir)
            assert "rb" not in disk_after_rm.data["roots"]
            assert rt_id in disk_after_rm.data["active_runtimes"]

            # 5. HostAgent immediately sees removal on next DISCOVER
            with pytest.raises(ValueError, match="ROOT_UNAVAILABLE"):
                agent._execute(
                    {
                        "id": "cmd-disc-b-removed",
                        "host_id": "host-live",
                        "target_id": "root-b",
                        "command_type": "DISCOVER",
                        "client_run_token": str(uuid4()),
                        "expires_at": exp,
                        "payload_json": {"opaque_root_key": "rb", "max_depth": 2},
                    }
                )
        finally:
            for owned_id in list(mgr.owned):
                mgr.terminate(owned_id)


def test_state_lock_retries_and_times_out(tmp_path: Path) -> None:
    state_dir = tmp_path / "lock_state"
    entered = threading.Event()
    release = threading.Event()

    def _holder() -> None:
        with state_lock(state_dir, timeout=1.0):
            entered.set()
            release.wait(timeout=2.0)

    t = threading.Thread(target=_holder, daemon=True)
    t.start()
    assert entered.wait(timeout=2.0)
    try:
        # Holding past short timeout raises TimeoutError (subclass of OSError)
        with pytest.raises(TimeoutError):
            with state_lock(state_dir, timeout=0.08):
                pass

        # Releasing during bounded retry lets waiter succeed cleanly
        threading.Timer(0.1, release.set).start()
        with state_lock(state_dir, timeout=1.5):
            acquired = True
        assert acquired is True
    finally:
        release.set()
        t.join(timeout=2.0)


@windows
def test_win32_check_port_available_detects_wildcard_listeners(tmp_path: Path) -> None:
    mgr = Win32ProcessManager()
    (tmp_path / "main.py").write_text("import time\ntime.sleep(5)\n", encoding="utf-8")

    # 1. IPv4 wildcard 0.0.0.0 listener must make 127.0.0.1 unavailable
    sock4 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock4.bind(("0.0.0.0", 0))
    sock4.listen(1)
    port4 = int(sock4.getsockname()[1])
    try:
        assert mgr.check_port_available("127.0.0.1", port4) is False
        with pytest.raises(ValueError, match="PORT_IN_USE_EXTERNAL"):
            mgr.spawn(tmp_path, _base_py_spec(["main.py"], port=port4))
    finally:
        sock4.close()
    assert mgr.check_port_available("127.0.0.1", port4) is True

    # 2. Dual-stack [::] listener must make BOTH 127.0.0.1 and ::1 unavailable
    sock6 = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
    sock6.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
    sock6.bind(("::", 0))
    sock6.listen(1)
    port6 = int(sock6.getsockname()[1])
    try:
        assert mgr.check_port_available("127.0.0.1", port6) is False
        assert mgr.check_port_available("::1", port6) is False
    finally:
        sock6.close()
    assert mgr.check_port_available("127.0.0.1", port6) is True
    assert mgr.check_port_available("::1", port6) is True


def test_cli_pair_prunes_dead_runtimes_and_clears_roots_on_host_id_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    state_dir = tmp_path / "pair_state"
    root_dir = tmp_path / "work"
    root_dir.mkdir()
    cfg = Config(state_dir)
    cfg.data.update(
        host_id="host-old",
        workspace_id="ws-same",
        device_key_id="dk-old",
        device_secret="sec-old",
        roots={"work": str(root_dir)},
        active_runtimes={
            "dead-rt": {
                "pid": 999999,
                "process_started_at": "2001-01-01T00:00:00.000000+00:00",
                "job_name": "Local\\aof-" + "a" * 32,
                "client_run_token": "tok-dead",
            }
        },
    )
    cfg.save()

    class _FakePairClient:
        def __init__(self, _cfg: Config) -> None:
            pass

        def request(self, path: str, body=None):
            assert path == "/pair"
            return {
                "host_id": "host-new",
                "workspace_id": "ws-same",
                "device_key_id": "dk-new",
                "device_secret": "sec-new",
            }

    monkeypatch.setattr(cli, "Client", _FakePairClient)

    # 1. Dead active_runtime is pruned and roots are cleared on same-workspace host_id change
    cli.main(
        [
            "--state-dir",
            str(state_dir),
            "pair",
            "--url",
            "http://127.0.0.1:18000",
            "--token",
            "pair-tok",
        ]
    )
    assert capsys.readouterr().out.strip() == "host-new"
    reloaded = Config(state_dir)
    assert reloaded.data["host_id"] == "host-new"
    assert reloaded.data["workspace_id"] == "ws-same"
    assert reloaded.data["active_runtimes"] == {}
    assert reloaded.data["roots"] == {}

    # 2. Genuinely RUNNING tracked runtime still blocks pairing (while dead sibling is pruned)
    reloaded.data["active_runtimes"] = {
        "dead-sibling": {
            "pid": 1111,
            "process_started_at": "2001-01-01T00:00:00.000000+00:00",
            "job_name": "Local\\aof-" + "b" * 32,
            "client_run_token": "tok-1",
        },
        "live-rt": {
            "pid": 2222,
            "process_started_at": "2026-12-26T00:00:00.000000+00:00",
            "job_name": "Local\\aof-" + "c" * 32,
            "client_run_token": "tok-2",
        },
    }
    reloaded.save()

    class _InspectManager:
        def inspect(self, identity: ManagedProcessIdentity) -> str:
            return "RUNNING" if identity.pid == 2222 else "EXITED"

    monkeypatch.setattr(cli, "default_process_manager", lambda: _InspectManager())
    with pytest.raises(SystemExit) as exc_info:
        cli.main(
            [
                "--state-dir",
                str(state_dir),
                "pair",
                "--url",
                "http://127.0.0.1:18000",
                "--token",
                "pair-tok",
            ]
        )
    assert exc_info.value.code == 2
    assert "Stop tracked runtimes before pairing" in capsys.readouterr().err
    after_block = Config(state_dir)
    assert list(after_block.data["active_runtimes"]) == ["live-rt"]


def test_utf8_env_injection_and_gbk_fallback_log_decoding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "main.py").write_text("print('ok')\n", encoding="utf-8")
    monkeypatch.delenv("PYTHONUTF8", raising=False)
    monkeypatch.delenv("PYTHONIOENCODING", raising=False)
    _, _, env = launch(tmp_path, _base_py_spec(["main.py"]))
    assert env["PYTHONUTF8"] == "1"
    assert env["PYTHONIOENCODING"] == "utf-8"

    # PipeCollector decodes UTF-8 first, then falls back to locale/OS encoding for GBK bytes
    monkeypatch.setattr(locale, "getpreferredencoding", lambda _do_setlocale=True: "cp936")
    r_fd, w_fd = os.pipe()
    collector = PipeCollector(r_fd, None)
    utf8_line = "UTF8服务已启动 ✓ 🚀\n".encode("utf-8")
    gbk_line = "非Python工具GBK中文输出\n".encode("cp936")
    os.write(w_fd, utf8_line + gbk_line)
    os.close(w_fd)
    collector.join(timeout=3.0)
    lines = [entry["text"] for entry in collector.buffer.snapshot()["lines"]]
    assert lines == ["UTF8服务已启动 ✓ 🚀", "非Python工具GBK中文输出"]


@windows
def test_win32_spawned_python_service_emits_utf8_chinese_and_emoji(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PYTHONUTF8", raising=False)
    monkeypatch.delenv("PYTHONIOENCODING", raising=False)
    (tmp_path / "main.py").write_text(
        "import sys, time\n"
        "print('服务已启动：中文日志测试 OK ✓ 🚀', flush=True)\n"
        "print('错误日志：中文 stderr', file=sys.stderr, flush=True)\n"
        "time.sleep(0.2)\n",
        encoding="utf-8",
    )
    mgr = Win32ProcessManager()
    ident = mgr.spawn(tmp_path, _base_py_spec(["main.py"], port=_free_port()))
    try:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and mgr.inspect(ident) == "RUNNING":
            time.sleep(0.05)
        mgr.inspect(ident)
        lines, _, _, _ = mgr.peek_logs(ident)
        combined = "\n".join(item["text"] for item in lines)
        assert "服务已启动：中文日志测试 OK ✓ 🚀" in combined
        assert "错误日志：中文 stderr" in combined
        assert "\ufffd" not in combined
    finally:
        mgr.terminate(ident)


def test_run_forever_recovers_from_value_error_and_client_rejects_empty_ipc_frame(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = Config(tmp_path / "resilience")
    cfg.data.update(host_id="host-r")

    class _DummyMgr:
        def spawn(self, root, spec):
            raise NotImplementedError

        def inspect(self, identity):
            return "EXITED"

        def terminate(self, identity):
            return "STOPPED"

        def check_port_available(self, bind_address, port):
            return True

    agent = HostAgent(cfg, _DummyMgr(), client=object())  # type: ignore[arg-type]
    calls = {"count": 0}

    def _flaky_run_once() -> None:
        calls["count"] += 1
        if calls["count"] == 1:
            raise json.JSONDecodeError("Expecting value", "", 0)
        if calls["count"] == 2:
            return
        raise KeyboardInterrupt

    monkeypatch.setattr(agent, "run_once", _flaky_run_once)
    monkeypatch.setattr("aof_hostd.agent.time.sleep", lambda _s: None)
    with pytest.raises(KeyboardInterrupt):
        agent.run_forever(0.1)
    assert calls["count"] == 3
    assert "transient poll error" in capsys.readouterr().err

    # PAIR_FIRST ValueError must still fail fast rather than looping forever
    monkeypatch.setattr(
        agent, "run_once", lambda: (_ for _ in ()).throw(ValueError("PAIR_FIRST"))
    )
    with pytest.raises(ValueError, match="PAIR_FIRST"):
        agent.run_forever(0.1)

    # client.py frame decoding rejects 0-length / truncated / non-object frames with OSError
    for bad in (b"", b"{truncated", b"\xff\xfe", b"123"):
        with pytest.raises(OSError):
            hostd_client._decode_ipc_frame(bad)

    monkeypatch.setattr(
        hostd_client,
        "_win32_pipe_exchange",
        lambda *_a, **_k: {"status": 200, "body_b64": "!!!not-base64!!!"},
    )
    with pytest.raises(OSError, match="Malformed IPC response payload"):
        hostd_client._ipc_request(
            r"pipe://\\.\pipe\aof-test-dummy", "GET", "/health", {}, None
        )


@windows
def test_win32_pipe_exchange_raises_oserror_on_zero_length_frame() -> None:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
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

    pipe_name = rf"\\.\pipe\aof-test-zero-{uuid4().hex[:12]}"
    handle = kernel32.CreateNamedPipeW(
        pipe_name, 0x00000003, 0x00000000, 1, 4096, 4096, 0, None
    )
    assert handle != ctypes.c_void_p(-1).value
    ready = threading.Event()

    def _serve_zero_frame() -> None:
        try:
            ready.set()
            kernel32.ConnectNamedPipe(handle, None)
            buf = ctypes.create_string_buffer(256)
            rd = wintypes.DWORD(0)
            kernel32.ReadFile(handle, buf, 256, ctypes.byref(rd), None)
            zero_hdr = struct.pack(">I", 0)
            wr = wintypes.DWORD(0)
            kernel32.WriteFile(handle, zero_hdr, 4, ctypes.byref(wr), None)
            kernel32.FlushFileBuffers(handle)
        finally:
            kernel32.CloseHandle(handle)

    t = threading.Thread(target=_serve_zero_frame, daemon=True)
    t.start()
    assert ready.wait(timeout=2.0)
    try:
        req = struct.pack(">I", 2) + b"{}"
        with pytest.raises(OSError, match="Empty IPC response frame"):
            hostd_client._win32_pipe_exchange(pipe_name, req, timeout=2.0)
    finally:
        t.join(timeout=2.0)


def test_subdir_venv_discovery_and_run_from_root_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj = tmp_path / "monorepo"
    (proj / ".git").mkdir(parents=True)
    backend_dir = proj / "backend"
    backend_py = _make_venv(backend_dir, ".venv")
    (backend_dir / "requirements.txt").write_text("fastapi\n", encoding="utf-8")
    (backend_dir / "main.py").write_text(
        "from fastapi import FastAPI\n"
        "from backend.routes import router\n"
        "app = FastAPI()\n",
        encoding="utf-8",
    )

    inspected = inspect_project(tmp_path, "monorepo")
    assert {"kind": "project_venv", "relative_dir": "backend/.venv"} in inspected[
        "python_envs_detected"
    ]
    be = next(s for s in inspected["services"] if s["service_kind"] == "BACKEND")
    # Imports `backend.routes`, so runs from project root (".") while still selecting backend/.venv!
    assert be["relative_root"] == "."
    assert be["launch_profile_json"]["args"] == ["-m", "uvicorn", "backend.main:app"]
    assert be["launch_profile_json"]["python_env"] == {
        "kind": "project_venv",
        "relative_dir": "backend/.venv",
    }

    cwd, argv, env = launch(
        tmp_path,
        {
            **be["launch_profile_json"],
            "bind_address": "127.0.0.1",
            "relative_path": "monorepo",
            "relative_root": be["relative_root"],
        },
    )
    assert cwd == proj
    assert Path(argv[0]) == backend_py
    assert env["VIRTUAL_ENV"] == str(backend_dir / ".venv")

    # Root .venv + subdir .venv both appear in python_envs_detected
    _make_venv(proj, ".venv")
    inspected_both = inspect_project(tmp_path, "monorepo")
    detected_dirs = [
        item["relative_dir"]
        for item in inspected_both["python_envs_detected"]
        if item["kind"] == "project_venv"
    ]
    assert detected_dirs == [".venv", "backend/.venv"]

    # Symlinked venv interpreter validation: allow real Python target, reject non-Python target
    sym_venv = tmp_path / "sym_proj" / ".venv"
    sym_py = _make_venv(tmp_path / "sym_proj", ".venv")
    real_python = tmp_path / "python3.12.exe" if os.name == "nt" else tmp_path / "python3.12"
    real_python.write_bytes(b"")
    fake_shell = tmp_path / "cmd.exe" if os.name == "nt" else tmp_path / "sh"
    fake_shell.write_bytes(b"")

    orig_lstat = os.lstat
    orig_realpath = os.path.realpath

    class _FakeSymlinkStat:
        st_mode = 0o120777  # S_IFLNK
        st_file_attributes = 0x0400

    monkeypatch.setattr(
        os,
        "lstat",
        lambda p, *a, **k: _FakeSymlinkStat()
        if Path(p) == sym_py
        else orig_lstat(p, *a, **k),
    )
    monkeypatch.setattr(
        os.path,
        "realpath",
        lambda p, *a, **k: str(real_python)
        if Path(p) == sym_py
        else orig_realpath(p, *a, **k),
    )
    assert _venv_python_exists(sym_venv) is True
    assert hostd_process._resolve_venv_python(sym_venv) == sym_py

    monkeypatch.setattr(
        os.path,
        "realpath",
        lambda p, *a, **k: str(fake_shell)
        if Path(p) == sym_py
        else orig_realpath(p, *a, **k),
    )
    assert _venv_python_exists(sym_venv) is False
    assert hostd_process._resolve_venv_python(sym_venv) is None
