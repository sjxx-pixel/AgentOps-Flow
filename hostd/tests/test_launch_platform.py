from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, HTTPServer
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
LAUNCHER_PATH = ROOT / "scripts" / "launch_platform.py"


def _load_launcher():
    spec = importlib.util.spec_from_file_location("aof_launch_platform", LAUNCHER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


launcher = _load_launcher()
windows = pytest.mark.skipif(sys.platform != "win32", reason="Windows-only hostd companion")


def _write_paired_state(
    state_dir: Path,
    *,
    control_plane_url: str = "http://127.0.0.1:18000",
    host_id: str = "host-test-001",
    roots: dict[str, str] | None = None,
) -> Path:
    state_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "control_plane_url": control_plane_url,
        "host_id": host_id,
        "workspace_id": "ws-test-001",
        "device_key_id": "dk-test-001",
        "device_secret": "dpapi-opaque-placeholder",
        "roots": roots or {"demo": r"C:\projects\demo"},
    }
    path = state_dir / "state.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


@windows
def test_inspect_hostd_state_variants(tmp_path: Path) -> None:
    env = {"AOF_HOSTD_STATE_DIR": str(tmp_path / "missing")}
    assert launcher._inspect_hostd_state(env).status == "unpaired"

    partial_dir = tmp_path / "partial"
    partial_dir.mkdir()
    (partial_dir / "state.json").write_text(
        json.dumps({"control_plane_url": "http://127.0.0.1:18000", "host_id": None}),
        encoding="utf-8",
    )
    assert (
        launcher._inspect_hostd_state({"AOF_HOSTD_STATE_DIR": str(partial_dir)}).status
        == "unpaired"
    )

    bad_dir = tmp_path / "bad"
    bad_dir.mkdir()
    (bad_dir / "state.json").write_text("{not-json", encoding="utf-8")
    assert (
        launcher._inspect_hostd_state({"AOF_HOSTD_STATE_DIR": str(bad_dir)}).status
        == "invalid_state"
    )

    paired_dir = tmp_path / "paired"
    _write_paired_state(paired_dir, roots={"r1": "C:\\a", "r2": "C:\\b"})
    state = launcher._inspect_hostd_state({"AOF_HOSTD_STATE_DIR": str(paired_dir)})
    assert state.status == "paired"
    assert state.host_id == "host-test-001"
    assert state.control_plane_url == "http://127.0.0.1:18000"
    assert state.roots_count == 2
    assert "dpapi-opaque-placeholder" not in repr(state)
    assert "dk-test-001" not in repr(state)


@windows
def test_inspect_hostd_state_falls_back_to_localappdata(tmp_path: Path) -> None:
    state_dir = tmp_path / "AgentOpsFlow" / "hostd"
    _write_paired_state(state_dir)
    state = launcher._inspect_hostd_state({"LOCALAPPDATA": str(tmp_path)})
    assert state.status == "paired"
    assert state.state_dir == state_dir


def test_resolve_hostd_command_priority_and_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = "Scripts" if os.name == "nt" else "bin"
    exe_name = "aof-hostd.exe" if os.name == "nt" else "aof-hostd"

    monkeypatch.setattr(launcher.shutil, "which", lambda _name: None)
    monkeypatch.setattr(launcher.importlib.util, "find_spec", lambda _name: None)

    # 1. Nothing installed and no hostd source tree -> None
    assert launcher._resolve_hostd_command(tmp_path, {}) is None

    # 2. Repo source tree fallback merges PYTHONPATH
    hostd_main = tmp_path / "hostd" / "aof_hostd" / "__main__.py"
    hostd_main.parent.mkdir(parents=True)
    hostd_main.write_text("", encoding="utf-8")
    resolved = launcher._resolve_hostd_command(tmp_path, {"PYTHONPATH": "custom_dir"})
    assert resolved is not None
    cmd, extra_env = resolved
    assert cmd[1:] == ["-m", "aof_hostd", "run"]
    assert extra_env["PYTHONPATH"].startswith(str(tmp_path / "hostd") + os.pathsep)
    assert extra_env["PYTHONPATH"].endswith("custom_dir")

    # 3. Repo backend/.venv entrypoint wins over source fallback
    venv_exe = tmp_path / "backend" / ".venv" / bin_dir / exe_name
    venv_exe.parent.mkdir(parents=True)
    venv_exe.write_bytes(b"")
    resolved_venv = launcher._resolve_hostd_command(tmp_path, {})
    assert resolved_venv == ([str(venv_exe), "run"], {})


@windows
def test_supervisor_unpaired_not_installed_disabled_and_locked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Disabled via --no-hostd
    sup_disabled = launcher._HostdSupervisor(
        enabled=False,
        frontend_port=15173,
        backend_port=18000,
        base_env={"AOF_HOSTD_STATE_DIR": str(tmp_path)},
        root=tmp_path,
    )
    assert not sup_disabled.will_start
    assert "Disabled" in sup_disabled.banner_status

    # Unpaired
    sup_unpaired = launcher._HostdSupervisor(
        enabled=True,
        frontend_port=15173,
        backend_port=18000,
        base_env={"AOF_HOSTD_STATE_DIR": str(tmp_path / "empty")},
        root=tmp_path,
    )
    assert not sup_unpaired.will_start
    assert sup_unpaired.notice is not None
    assert "Settings -> Local Hosts" in sup_unpaired.notice
    assert "http://127.0.0.1:15173/settings" in sup_unpaired.notice

    # Paired but not installed
    paired_dir = tmp_path / "paired"
    _write_paired_state(paired_dir, control_plane_url="http://127.0.0.1:18000")
    monkeypatch.setattr(launcher, "_resolve_hostd_command", lambda *_a, **_k: None)
    sup_missing = launcher._HostdSupervisor(
        enabled=True,
        frontend_port=15173,
        backend_port=18000,
        base_env={"AOF_HOSTD_STATE_DIR": str(paired_dir)},
        root=tmp_path,
    )
    assert not sup_missing.will_start
    assert sup_missing.notice is not None
    assert "not installed" in sup_missing.notice

    # Paired, installed, but lock held by another companion
    import msvcrt

    monkeypatch.setattr(
        launcher, "_resolve_hostd_command", lambda *_a, **_k: (["aof-hostd", "run"], {})
    )
    lock_path = paired_dir / "hostd.lock"
    with lock_path.open("a+b") as lock_file:
        msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
        try:
            sup_locked = launcher._HostdSupervisor(
                enabled=True,
                frontend_port=15173,
                backend_port=18000,
                base_env={"AOF_HOSTD_STATE_DIR": str(paired_dir)},
                root=tmp_path,
            )
            assert not sup_locked.will_start
            assert sup_locked.external_running
            assert sup_locked.notice is not None
            assert "already running" in sup_locked.notice
            assert "NOT be stopped" in sup_locked.notice
            sup_locked.stop()
        finally:
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)

    # Port mismatch warning stays non-fatal and still enables auto-start
    paired_mismatch = tmp_path / "mismatch"
    _write_paired_state(paired_mismatch, control_plane_url="http://127.0.0.1:19000")
    sup_mismatch = launcher._HostdSupervisor(
        enabled=True,
        frontend_port=15173,
        backend_port=18000,
        base_env={"AOF_HOSTD_STATE_DIR": str(paired_mismatch)},
        root=tmp_path,
    )
    assert sup_mismatch.will_start
    assert sup_mismatch.notice is not None
    assert "19000" in sup_mismatch.notice and "18000" in sup_mismatch.notice


@windows
def test_supervisor_real_spawn_and_graceful_shutdown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    paired_dir = tmp_path / "paired"
    _write_paired_state(paired_dir)
    ready_file = tmp_path / "hostd_started.json"

    fake_hostd = tmp_path / "fake_hostd.py"
    fake_hostd.write_text(
        "\n".join(
            [
                "import json, msvcrt, os, pathlib, time",
                f"state_dir = pathlib.Path({str(paired_dir)!r})",
                f"ready_file = pathlib.Path({str(ready_file)!r})",
                "with (state_dir / 'hostd.lock').open('a+b') as lock:",
                "    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)",
                "    ready_file.write_text(json.dumps({",
                "        'pid': os.getpid(),",
                "        'no_proxy': os.environ.get('NO_PROXY', ''),",
                "    }), encoding='utf-8')",
                "    while True:",
                "        time.sleep(0.2)",
            ]
        ),
        encoding="utf-8",
    )

    class _HealthHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"status":"ok"}')

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    server = HTTPServer(("127.0.0.1", 0), _HealthHandler)
    port = server.server_address[1]
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    monkeypatch.setattr(
        launcher,
        "_resolve_hostd_command",
        lambda *_a, **_k: ([sys.executable, str(fake_hostd)], {}),
    )
    stop_event = threading.Event()
    sup = launcher._HostdSupervisor(
        enabled=True,
        frontend_port=15173,
        backend_port=port,
        base_env={"AOF_HOSTD_STATE_DIR": str(paired_dir)},
        root=tmp_path,
        health_timeout_seconds=10,
    )
    assert sup.will_start
    try:
        sup.start_when_ready(f"http://127.0.0.1:{port}/api/v1/system/health", stop_event)
        deadline = time.monotonic() + 8.0
        while not ready_file.is_file() and time.monotonic() < deadline:
            time.sleep(0.1)
        assert ready_file.is_file(), "fake hostd did not start after backend health ready"
        observed = json.loads(ready_file.read_text(encoding="utf-8"))
        assert observed["no_proxy"] == "127.0.0.1,localhost"
        assert launcher._is_hostd_locked(paired_dir)

        proc = sup._proc
        assert proc is not None and proc.poll() is None

        stop_event.set()
        sup.stop()
        assert proc.poll() is not None
        assert not launcher._is_hostd_locked(paired_dir)
        out = capsys.readouterr().out
        assert "managed local dev services" in out
        assert "Launcher-started aof-hostd" in out
    finally:
        stop_event.set()
        sup.stop()
        server.shutdown()
        server.server_close()


def test_docker_mode_unpaired_starts_normally_and_clean_ctrl_c_stops_hostd_and_compose(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / ".env").write_text(
        "FRONTEND_PORT=15173\nBACKEND_PORT=18000\nJENKINS_PORT=18080\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(launcher, "ROOT", tmp_path)
    monkeypatch.setattr(launcher.shutil, "which", lambda name: "docker" if name == "docker" else None)
    monkeypatch.setenv("AOF_HOSTD_STATE_DIR", str(tmp_path / "unpaired_state"))

    calls: list[list[str]] = []

    class _FakeComposeProc:
        def __init__(self, raise_interrupt: bool) -> None:
            self._raise = raise_interrupt
            self.pid = 42424

        def wait(self, timeout: float | None = None) -> int:
            if self._raise:
                self._raise = False
                raise KeyboardInterrupt
            return 0

        def poll(self) -> int:
            return 0

    # 1. Unpaired path: prints friendly notice and starts compose normally
    monkeypatch.setattr(
        launcher.subprocess,
        "Popen",
        lambda cmd, **_kw: calls.append(list(cmd)) or _FakeComposeProc(False),
    )
    rc = launcher._run_docker_mode(
        argparse.Namespace(no_cd=False, build=False, no_browser=True, no_hostd=False)
    )
    assert rc == 0
    assert calls == [["docker", "compose", "--profile", "cd", "up"]]
    out = capsys.readouterr().out
    assert "Settings -> Local Hosts" in out
    assert "http://127.0.0.1:15173/settings" in out
    assert "Closing the browser tab/window does NOT stop the platform." in out

    # 2. Paired + Ctrl+C: stops hostd AND calls `docker compose --profile cd stop` (never down/volumes)
    stopped_events: list[str] = []

    class _RecordingSupervisor:
        def __init__(self, **_kw: Any) -> None:
            self.enabled = True
            self.will_start = True
            self.external_running = False
            self.banner_status = "Auto-start enabled"
            self.notice = None

        def start_when_ready(self, health_url: str, stop_event: threading.Event) -> None:
            stopped_events.append(f"start:{health_url}")

        def stop(self) -> None:
            stopped_events.append("stop:hostd")

    monkeypatch.setattr(launcher, "_HostdSupervisor", _RecordingSupervisor)
    monkeypatch.setattr(
        launcher.subprocess,
        "Popen",
        lambda cmd, **_kw: _FakeComposeProc(True),
    )
    run_calls: list[list[str]] = []
    monkeypatch.setattr(
        launcher.subprocess,
        "run",
        lambda cmd, **_kw: run_calls.append(list(cmd)) or subprocess.CompletedProcess(cmd, 0),
    )
    rc2 = launcher._run_docker_mode(
        argparse.Namespace(no_cd=False, build=False, no_browser=True, no_hostd=False)
    )
    assert rc2 == 0
    assert stopped_events == [
        "start:http://127.0.0.1:18000/api/v1/system/health",
        "stop:hostd",
    ]
    assert run_calls == [["docker", "compose", "--profile", "cd", "stop"]]
    out2 = capsys.readouterr().out
    assert "launcher-started aof-hostd and any local dev services it manages" in out2
    assert "volumes preserved" in out2


def test_local_mode_stops_hostd_and_dev_processes_on_ctrl_c(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "backend").mkdir()
    (tmp_path / "frontend" / "node_modules").mkdir(parents=True)
    monkeypatch.setattr(launcher, "ROOT", tmp_path)
    monkeypatch.setattr(launcher.shutil, "which", lambda _name: "npm.cmd")

    events: list[str] = []

    class _RecordingSupervisor:
        def __init__(self, **kw: Any) -> None:
            self.enabled = bool(kw["enabled"])
            self.will_start = self.enabled
            self.external_running = False
            self.banner_status = "Auto-start enabled" if self.enabled else "Disabled"
            self.notice = None

        def start_when_ready(self, health_url: str, _stop_event: threading.Event) -> None:
            events.append(f"hostd_start:{health_url}")

        def stop(self) -> None:
            events.append("hostd_stop")

    class _FakeDevProc:
        def __init__(self, label: str) -> None:
            self.label = label

        def poll(self) -> int | None:
            return None

    procs = [_FakeDevProc("backend"), _FakeDevProc("frontend")]
    monkeypatch.setattr(launcher, "_HostdSupervisor", _RecordingSupervisor)
    monkeypatch.setattr(launcher.subprocess, "Popen", lambda *_a, **_kw: procs.pop(0))
    monkeypatch.setattr(launcher, "_kill_process_tree", lambda p: events.append(f"kill:{p.label}"))
    monkeypatch.setattr(launcher.time, "sleep", lambda _s: (_ for _ in ()).throw(KeyboardInterrupt))

    rc = launcher._run_local_mode(
        argparse.Namespace(no_browser=True, no_hostd=False)
    )
    assert rc == 0
    assert events == [
        "hostd_start:http://127.0.0.1:18000/api/v1/system/health",
        "hostd_stop",
        "kill:frontend",
        "kill:backend",
    ]
