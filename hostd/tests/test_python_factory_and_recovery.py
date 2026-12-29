"""Tests for FastAPI factory discovery, python -m modules, Conda-prefix .venv, and _recover() crash reporting."""

from __future__ import annotations

import os
from pathlib import Path
from uuid import uuid4

import pytest

from aof_hostd.agent import HostAgent
from aof_hostd.config import Config
from aof_hostd.process import ManagedProcessIdentity, launch
from aof_hostd.project_discovery import inspect_project


def test_discover_fastapi_factory_with_relative_imports_and_conda_prefix_venv(tmp_path):
    proj = tmp_path / "demo_app"
    (proj / ".git").mkdir(parents=True)
    (proj / "pyproject.toml").write_text(
        '[project]\nname = "demo-app"\ndependencies = ["fastapi", "uvicorn"]\n',
        encoding="utf-8",
    )
    # Conda-prefix style `.venv` (root python.exe on Windows, bin/python on POSIX)
    (proj / ".venv" / "conda-meta").mkdir(parents=True)
    py_exe = (proj / ".venv" / "python.exe") if os.name == "nt" else (proj / ".venv" / "bin" / "python")
    py_exe.parent.mkdir(parents=True, exist_ok=True)
    py_exe.write_bytes(b"")

    pkg = proj / "demo_web"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "context.py").write_text("VALUE = 1\n", encoding="utf-8")
    (pkg / "app.py").write_text(
        "from fastapi import FastAPI\n"
        "from .context import VALUE\n"
        "def create_app(cfg=None, *, extra=None) -> FastAPI:\n"
        "    app = FastAPI()\n"
        "    return app\n",
        encoding="utf-8",
    )
    (pkg / "__main__.py").write_text(
        "import argparse\n"
        "import uvicorn\n"
        "from .app import create_app\n"
        "def main():\n"
        "    p = argparse.ArgumentParser()\n"
        "    p.add_argument('--port', type=int, default=8080)\n"
        "    args = p.parse_args()\n"
        "    uvicorn.run(create_app(), host='127.0.0.1', port=args.port)\n",
        encoding="utf-8",
    )

    result = inspect_project(tmp_path, "demo_app")
    assert len(result["services"]) == 1
    svc = result["services"][0]
    assert svc["relative_root"] == "."
    lp = svc["launch_profile_json"]
    assert lp["args"] == ["-m", "uvicorn", "demo_web.app:create_app", "--factory"]
    assert lp["port"] == 8080
    assert lp["python_env"] == {"kind": "project_venv", "relative_dir": ".venv"}
    # No `/health` route defined in app.py -> defaults to TCP probe instead of failing HTTP /health
    assert svc["health_probe_json"]["kind"] == "TCP"

    # Launch resolves Conda-prefix .venv python and appends --host/--port after --factory
    cwd, argv, env = launch(
        tmp_path,
        {
            **lp,
            "bind_address": "127.0.0.1",
            "relative_path": "demo_app",
            "relative_root": ".",
        },
    )
    assert cwd == proj
    assert Path(argv[0]) == py_exe
    assert argv[1:] == [
        "-m",
        "uvicorn",
        "demo_web.app:create_app",
        "--factory",
        "--host",
        "127.0.0.1",
        "--port",
        "8080",
    ]
    assert env["CONDA_PREFIX"] == str(proj / ".venv")


def test_discover_and_launch_python_package_module_without_app_py(tmp_path):
    proj = tmp_path / "pkg_server"
    (proj / ".git").mkdir(parents=True)
    (proj / "requirements.txt").write_text("flask\n", encoding="utf-8")
    (proj / ".venv" / ("Scripts" if os.name == "nt" else "bin")).mkdir(parents=True)
    py_exe = proj / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    py_exe.write_bytes(b"")

    pkg = proj / "my_service"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "__main__.py").write_text(
        "import os\n"
        "from flask import Flask\n"
        "app = Flask(__name__)\n"
        "if __name__ == '__main__':\n"
        "    app.run(port=int(os.getenv('PORT', '9010')))\n",
        encoding="utf-8",
    )

    result = inspect_project(tmp_path, "pkg_server")
    assert len(result["services"]) == 1
    svc = result["services"][0]
    lp = svc["launch_profile_json"]
    assert svc["relative_root"] == "."
    assert lp["args"] == ["-m", "my_service"]
    assert lp["port"] == 9010

    cwd, argv, env = launch(
        tmp_path,
        {
            **lp,
            "bind_address": "127.0.0.1",
            "relative_path": "pkg_server",
            "relative_root": ".",
        },
    )
    assert cwd == proj
    assert argv[1:] == ["-m", "my_service"]
    assert env["PORT"] == "9010"

    # Rejects non-local stdlib module execution like `python -m http.server`
    with pytest.raises(ValueError, match="INVALID_ENTRYPOINT"):
        launch(
            tmp_path,
            {
                "executable": "python",
                "args": ["-m", "http.server"],
                "port": 8000,
                "bind_address": "127.0.0.1",
                "shell": False,
                "relative_path": "pkg_server",
                "relative_root": ".",
                "python_env": {"kind": "project_venv", "relative_dir": ".venv"},
            },
        )


def test_recover_in_run_once_flushes_logs_and_reports_process_exited_nonzero(tmp_path):
    rt_id = str(uuid4())
    token = str(uuid4())
    started = "2026-12-28T10:00:00.000000+00:00"
    ident = ManagedProcessIdentity(43210, started, "Local\\aof-recover-test")

    class FakeProc:
        def __init__(self):
            self.acked = False

        def inspect(self, _ident):
            return "EXITED"

        def last_exit_code(self, _ident):
            return 1

        def peek_logs(self, _ident):
            if self.acked:
                return [], 0, 0, 0
            return [{"seq": 1, "ts": started, "stream": "stderr", "text": "ModuleNotFoundError: boom"}], 0, 0, 1

        def ack_logs(self, _ident, high_seq, dropped_lines=0, dropped_bytes=0):
            self.acked = True

        def discard_logs(self, _ident):
            pass

    events: list[tuple[str, object]] = []

    class FakeClient:
        def request(self, path, body=None):
            events.append((path, body))
            if path == "/runtimes/active":
                return [
                    {
                        "runtime_id": rt_id,
                        "service_id": "svc-1",
                        "client_run_token": token,
                        "status": "RUNNING",
                        "os_pid": ident.pid,
                        "process_started_at": started,
                        "os_group_id": ident.job_name,
                        "bind_address": "127.0.0.1",
                        "port": 20002,
                        "configured_port": 20002,
                        "observed_port": None,
                        "health_probe_json": {"kind": "TCP", "interval_seconds": 5, "timeout_seconds": 2},
                    }
                ]
            if path == "/poll":
                return {"commands": []}
            return {}

    cfg = Config(tmp_path / "state.json")
    agent = HostAgent(cfg, FakeProc(), FakeClient())
    agent.active[rt_id] = {
        "client_run_token": token,
        "pid": ident.pid,
        "process_started_at": started,
        "job_name": ident.job_name,
        "bind_address": "127.0.0.1",
        "port": 20002,
        "configured_port": 20002,
        "is_override": False,
        "observed_port": None,
        "port_verified": False,
        "health_probe_json": {"kind": "TCP", "interval_seconds": 5, "timeout_seconds": 2},
    }

    agent.run_once()

    paths = [p for p, _ in events]
    assert f"/runtimes/{rt_id}/logs" in paths
    assert "/poll" in paths
    assert paths.index(f"/runtimes/{rt_id}/logs") < paths.index("/poll")

    poll_body = next(b for p, b in events if p == "/poll")
    assert isinstance(poll_body, dict)
    obs = poll_body["observations"]
    assert len(obs) == 1
    assert obs[0]["status"] == "EXITED"
    assert obs[0]["failure_reason"] == "PROCESS_EXITED_NONZERO"
