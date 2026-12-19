"""Slice 2 hostd runtime execution tests: Python envs, confirmed npm scripts, port pre-check, and Win32 tree cleanup."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
import sys
import time
from pathlib import Path

import pytest

from aof_hostd.process import launch
from aof_hostd.process_win32 import Win32ProcessManager

windows = pytest.mark.skipif(sys.platform != "win32", reason="Win32 Job Objects")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_tcp(port: int, timeout: float = 8.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.3):
                return True
        except OSError:
            time.sleep(0.1)
    return False


def _wait_closed(port: int, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                time.sleep(0.1)
        except OSError:
            return True
    return False


def test_python_env_resolution_venv_uv_conda_errors(tmp_path):
    proj = tmp_path / "app"
    proj.mkdir()
    (proj / "main.py").write_text("print('ok')\n", encoding="utf-8")

    # Missing project_venv fails with PYTHON_ENV_UNAVAILABLE
    spec_venv = {
        "executable": "python",
        "args": ["main.py"],
        "port": 8000,
        "bind_address": "127.0.0.1",
        "shell": False,
        "relative_path": "app",
        "relative_root": ".",
        "python_env_kind": "project_venv",
        "python_env_target": ".venv",
    }
    with pytest.raises(ValueError, match="PYTHON_ENV_UNAVAILABLE"):
        launch(tmp_path, spec_venv)

    # Existing project_venv resolves jailed python and injects VIRTUAL_ENV + PATH
    py_rel = Path("Scripts/python.exe") if os.name == "nt" else Path("bin/python")
    venv_py = proj / ".venv" / py_rel
    venv_py.parent.mkdir(parents=True)
    venv_py.write_bytes(b"")
    cwd, argv, env = launch(tmp_path, spec_venv)
    assert cwd == proj
    assert Path(argv[0]) == venv_py
    assert env["VIRTUAL_ENV"] == str(proj / ".venv")

    # Reject path traversal in python_env_target
    with pytest.raises(ValueError, match="PYTHON_ENV_UNAVAILABLE"):
        launch(tmp_path, {**spec_venv, "python_env_target": "../outside"})

    # Missing conda env fails with PYTHON_ENV_UNAVAILABLE
    spec_conda = {
        **spec_venv,
        "python_env_kind": "conda",
        "python_env_target": "nonexistent_env_xyz_999",
    }
    with pytest.raises(ValueError, match="PYTHON_ENV_UNAVAILABLE"):
        launch(tmp_path, spec_conda)

    # Invalid conda env name rejected as INVALID_LAUNCH_PROFILE
    with pytest.raises(ValueError, match="INVALID_LAUNCH_PROFILE"):
        launch(tmp_path, {**spec_conda, "python_env_target": "../bad"})


def test_package_script_drift_and_vite_args(tmp_path):
    fe = tmp_path / "app" / "web"
    fe.mkdir(parents=True)
    cmd = "vite"
    sha = hashlib.sha256(cmd.encode("utf-8")).hexdigest()
    (fe / "package.json").write_text(
        json.dumps({"name": "web", "scripts": {"dev": cmd}}), encoding="utf-8"
    )
    spec = {
        "kind": "package_script",
        "executable": "npm",
        "script_name": "dev",
        "script_sha256": sha,
        "port": 5179,
        "bind_address": "127.0.0.1",
        "shell": False,
        "relative_path": "app",
        "relative_root": "web",
    }
    if shutil.which("node.exe" if os.name == "nt" else "node"):
        cwd, argv, env = launch(tmp_path, spec)
        assert cwd == fe
        assert argv[-6:] == ["--", "--host", "127.0.0.1", "--port", "5179", "--strictPort"]
        assert env["PORT"] == "5179" and env["HOST"] == "127.0.0.1"
        assert env["BROWSER"] == "none"

    # Mutating package.json script after confirmation must fail closed
    (fe / "package.json").write_text(
        json.dumps({"name": "web", "scripts": {"dev": "vite --open"}}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="SCRIPT_CHANGED_RECONFIRM_REQUIRED"):
        launch(tmp_path, spec)

    # S01: explicit vite --port must match reserved port; mismatch rejected
    cmd_explicit = "vite --port 4100"
    sha_explicit = hashlib.sha256(cmd_explicit.encode("utf-8")).hexdigest()
    (fe / "package.json").write_text(
        json.dumps({"name": "web", "scripts": {"dev": cmd_explicit}}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="INVALID_LAUNCH_PROFILE"):
        launch(tmp_path, {**spec, "script_sha256": sha_explicit, "port": 5173})
    if shutil.which("node.exe" if os.name == "nt" else "node"):
        _, argv_match, _ = launch(
            tmp_path, {**spec, "script_sha256": sha_explicit, "port": 4100}
        )
        assert argv_match[-4:] == ["--", "--host", "127.0.0.1", "--strictPort"]


def test_simultaneous_root_and_service_venv_selects_service_venv_s02(tmp_path):
    from aof_hostd.project_discovery import inspect_project

    proj = tmp_path / "multi"
    (proj / ".git").mkdir(parents=True)
    py_rel = Path("Scripts/python.exe") if os.name == "nt" else Path("bin/python")
    root_py = proj / ".venv" / py_rel
    root_py.parent.mkdir(parents=True)
    root_py.write_bytes(b"")

    svc_dir = proj / "svc"
    svc_py = svc_dir / ".venv" / py_rel
    svc_py.parent.mkdir(parents=True)
    svc_py.write_bytes(b"")
    (svc_dir / "requirements.txt").write_text("fastapi\n", encoding="utf-8")
    (svc_dir / "main.py").write_text("from fastapi import FastAPI\napp = FastAPI()\n", encoding="utf-8")

    # Also test explicit vite --port discovery (S01)
    web_dir = proj / "web"
    web_dir.mkdir()
    (web_dir / "package.json").write_text(
        json.dumps({"name": "web", "scripts": {"dev": "vite --port 4100"}, "devDependencies": {"vite": "^5"}}),
        encoding="utf-8",
    )

    inspected = inspect_project(tmp_path, "multi")
    by_kind = {s["service_kind"]: s for s in inspected["services"]}
    assert by_kind["FRONTEND"]["launch_profile_json"]["port"] == 4100

    be = by_kind["BACKEND"]
    assert be["relative_root"] == "svc"
    assert be["launch_profile_json"]["python_env"] == {
        "kind": "project_venv",
        "relative_dir": "svc/.venv",
    }
    cwd, argv, env = launch(
        tmp_path,
        {
            **be["launch_profile_json"],
            "bind_address": "127.0.0.1",
            "relative_path": "multi",
            "relative_root": be["relative_root"],
        },
    )
    assert cwd == svc_dir
    assert Path(argv[0]) == svc_py
    assert env["VIRTUAL_ENV"] == str(svc_dir / ".venv")


@windows
def test_win32_npm_script_process_tree_spawn_listen_and_terminate(tmp_path):
    if not shutil.which("node.exe"):
        pytest.skip("node.exe not installed")
    fe = tmp_path / "proj" / "frontend"
    fe.mkdir(parents=True)
    port = _free_port()
    # Child script spawned via `npm run dev` (npm -> cmd -> node child) listening on PORT
    (fe / "listen.mjs").write_text(
        "import http from 'node:http';\n"
        "const port = Number(process.env.PORT);\n"
        "const server = http.createServer((req, res) => { res.end(process.cwd()); });\n"
        "server.listen(port, process.env.HOST || '127.0.0.1');\n",
        encoding="utf-8",
    )
    script_cmd = "node listen.mjs"
    sha = hashlib.sha256(script_cmd.encode("utf-8")).hexdigest()
    (fe / "package.json").write_text(
        json.dumps({"name": "tree-test", "scripts": {"dev": script_cmd}}),
        encoding="utf-8",
    )
    mgr = Win32ProcessManager()
    assert mgr.check_port_available("127.0.0.1", port) is True
    identity = mgr.spawn(
        tmp_path,
        {
            "kind": "package_script",
            "executable": "npm",
            "script_name": "dev",
            "script_sha256": sha,
            "port": port,
            "bind_address": "127.0.0.1",
            "shell": False,
            "relative_path": "proj",
            "relative_root": "frontend",
        },
    )
    try:
        assert _wait_tcp(port, timeout=10.0), "npm-launched child server never listened"
        assert mgr.inspect(identity) == "RUNNING"
        assert mgr.check_port_available("127.0.0.1", port) is False
        # Confirm working directory matches frontend folder
        import urllib.request

        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=3) as resp:
            reported_cwd = Path(resp.read().decode("utf-8"))
        assert reported_cwd.resolve() == fe.resolve()
    finally:
        assert mgr.terminate(identity) == "STOPPED"
    # Entire process tree (npm + cmd + node child) must exit and release the port
    assert _wait_closed(port, timeout=5.0), "Child server leaked after Job Object terminate"
    assert mgr.check_port_available("127.0.0.1", port) is True
