"""Cross-environment hostd runtime compatibility regression tests."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from aof_hostd import process as proc_mod
from aof_hostd import project_discovery as disc_mod
from aof_hostd.agent import HostAgent
from aof_hostd.process import ManagedProcessIdentity, launch


def _fake_py_exe(venv_dir: Path) -> Path:
    bin_dir = venv_dir / ("Scripts" if os.name == "nt" else "bin")
    bin_dir.mkdir(parents=True, exist_ok=True)
    exe = bin_dir / ("python.exe" if os.name == "nt" else "python")
    exe.write_bytes(b"fake-python")
    return exe


def test_locate_pm_prefers_global_pnpm_cjs_over_corepack_in_node_dir(tmp_path, monkeypatch):
    node_dir = tmp_path / "nodejs"
    node_dir.mkdir()
    node_exe = node_dir / ("node.exe" if os.name == "nt" else "node")
    node_exe.write_bytes(b"fake-node")
    corepack_pnpm = node_dir / "node_modules" / "corepack" / "dist" / "pnpm.js"
    corepack_pnpm.parent.mkdir(parents=True)
    corepack_pnpm.write_text("// corepack stub\n", encoding="utf-8")

    # Custom global prefix (like D:\nodejs\npm_global) containing real pnpm.cjs
    global_dir = tmp_path / "npm_global"
    global_dir.mkdir()
    pnpm_shim = global_dir / ("pnpm.cmd" if os.name == "nt" else "pnpm")
    pnpm_shim.write_text("@echo off\n", encoding="utf-8")
    real_pnpm_cjs = global_dir / "node_modules" / "pnpm" / "bin" / "pnpm.cjs"
    real_pnpm_cjs.parent.mkdir(parents=True)
    real_pnpm_cjs.write_text("// real pnpm\n", encoding="utf-8")

    def fake_which(name: str):
        low = name.lower()
        if low in ("node", "node.exe"):
            return str(node_exe)
        if low in ("pnpm.cmd", "pnpm"):
            return str(pnpm_shim) if (os.name != "nt" or low != "pnpm.exe") else None
        return None

    monkeypatch.setattr(proc_mod.shutil, "which", fake_which)
    monkeypatch.delenv("PNPM_HOME", raising=False)
    monkeypatch.delenv("NPM_CONFIG_PREFIX", raising=False)
    monkeypatch.delenv("npm_config_prefix", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "empty_local"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "empty_appdata"))

    cmd = proc_mod._locate_pm_command("pnpm")
    assert cmd == [str(node_exe), str(real_pnpm_cjs)]


def test_locate_pm_corepack_fallback_sets_no_download_prompt(tmp_path, monkeypatch):
    node_dir = tmp_path / "nodejs"
    node_dir.mkdir()
    node_exe = node_dir / ("node.exe" if os.name == "nt" else "node")
    node_exe.write_bytes(b"fake-node")
    corepack_pnpm = node_dir / "node_modules" / "corepack" / "dist" / "pnpm.js"
    corepack_pnpm.parent.mkdir(parents=True)
    corepack_pnpm.write_text("// corepack stub\n", encoding="utf-8")

    proj = tmp_path / "web"
    proj.mkdir()
    script_cmd = "vite --host 127.0.0.1 --port 5173"
    (proj / "package.json").write_text(
        json.dumps({"name": "demo", "scripts": {"dev": script_cmd}}),
        encoding="utf-8",
    )

    def fake_which(name: str):
        if name.lower() in ("node", "node.exe"):
            return str(node_exe)
        return None

    monkeypatch.setattr(proc_mod.shutil, "which", fake_which)
    monkeypatch.delenv("PNPM_HOME", raising=False)
    monkeypatch.delenv("NPM_CONFIG_PREFIX", raising=False)
    monkeypatch.delenv("npm_config_prefix", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "empty_local"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "empty_appdata"))

    _, argv, env = launch(
        tmp_path,
        {
            "kind": "package_script",
            "relative_path": "web",
            "relative_root": ".",
            "executable": "pnpm",
            "script_name": "dev",
            "script_sha256": hashlib.sha256(script_cmd.encode("utf-8")).hexdigest(),
            "port": 5173,
            "bind_address": "127.0.0.1",
            "shell": False,
        },
    )
    assert argv[:2] == [str(node_exe), str(corepack_pnpm)]
    assert env["COREPACK_ENABLE_DOWNLOAD_PROMPT"] == "0"


def test_external_venv_launch_and_security_guards(tmp_path):
    project_dir = tmp_path / "my_app"
    project_dir.mkdir()
    (project_dir / "main.py").write_text("print('ok')\n", encoding="utf-8")

    shared_venv = tmp_path / "shared_playground_venv"
    shared_venv.mkdir()
    (shared_venv / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
    expected_py = _fake_py_exe(shared_venv)

    cwd, argv, env = launch(
        tmp_path,
        {
            "relative_path": "my_app",
            "relative_root": ".",
            "executable": "python",
            "args": ["main.py"],
            "port": 8000,
            "bind_address": "127.0.0.1",
            "shell": False,
            "python_env": {"kind": "external_venv", "venv_path": str(shared_venv)},
        },
    )
    assert cwd == project_dir.resolve()
    assert argv == [str(expected_py), str((project_dir / "main.py").resolve())]
    assert env["VIRTUAL_ENV"] == str(shared_venv)

    # Reject non-venv directory (no pyvenv.cfg / site-packages / conda-meta)
    plain_dir = tmp_path / "not_a_venv"
    plain_dir.mkdir()
    _fake_py_exe(plain_dir)
    with pytest.raises(ValueError, match="PYTHON_ENV_UNAVAILABLE"):
        launch(
            tmp_path,
            {
                "relative_path": "my_app",
                "relative_root": ".",
                "executable": "python",
                "args": ["main.py"],
                "port": 8000,
                "bind_address": "127.0.0.1",
                "shell": False,
                "python_env": {"kind": "external_venv", "venv_path": str(plain_dir)},
            },
        )

    # Reject relative path, traversal, UNC share, and drive root
    for bad_path, err in (
        ("../shared_playground_venv", "INVALID_LAUNCH_PROFILE"),
        ("\\\\server\\share\\venv", "UNSAFE_PATH"),
        (str(Path(tmp_path.anchor)), "INVALID_LAUNCH_PROFILE"),
    ):
        with pytest.raises(ValueError, match=err):
            proc_mod._validate_external_venv_dir(bad_path)


def test_host_default_python_skips_windows_store_alias(tmp_path, monkeypatch):
    if os.name != "nt":
        pytest.skip("WindowsApps alias guard is Windows-specific")
    winapps = tmp_path / "Microsoft" / "WindowsApps"
    winapps.mkdir(parents=True)
    stub = winapps / "python.exe"
    stub.write_bytes(b"")

    real_dir = tmp_path / "Python312"
    real_dir.mkdir()
    real_py = real_dir / "python.exe"
    real_py.write_bytes(b"real-python")

    monkeypatch.setattr(proc_mod.sys, "frozen", True, raising=False)
    monkeypatch.setattr(proc_mod.sys, "executable", str(tmp_path / "aof-sidecar.exe"))
    monkeypatch.setenv("PATH", f"{winapps}{os.pathsep}{real_dir}")

    assert proc_mod._resolve_host_default_python() == str(real_py)


def test_conda_discovery_reads_environments_txt_without_conda_on_path(tmp_path, monkeypatch):
    fake_home = tmp_path / "home"
    conda_meta_dir = fake_home / ".conda"
    conda_meta_dir.mkdir(parents=True)

    custom_env = tmp_path / "custom_miniconda" / "envs" / "kj_agent_env"
    custom_env.mkdir(parents=True)
    py_exe = custom_env / ("python.exe" if os.name == "nt" else "bin/python")
    py_exe.parent.mkdir(parents=True, exist_ok=True)
    py_exe.write_bytes(b"fake-conda-py")
    (conda_meta_dir / "environments.txt").write_text(f"{custom_env}\n", encoding="utf-8")

    monkeypatch.setattr(Path, "home", lambda: fake_home)
    monkeypatch.delenv("CONDA_PREFIX", raising=False)
    monkeypatch.delenv("CONDA_EXE", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "empty_local"))
    monkeypatch.setenv("ProgramData", str(tmp_path / "empty_prog"))
    monkeypatch.setattr(proc_mod.shutil, "which", lambda _cmd: None)
    monkeypatch.setattr(disc_mod.shutil, "which", lambda _cmd: None)

    assert "kj_agent_env" in disc_mod._conda_env_names()
    assert proc_mod._find_conda_env_dir("kj_agent_env") == custom_env.resolve()


def test_agent_flushes_logs_before_exited_and_reports_nonzero_failure_reason():
    calls: list[tuple[str, dict]] = []

    class FakeClient:
        def request(self, path: str, payload=None):
            calls.append((path, payload))
            return {}

    class FakeConfig:
        def __init__(self):
            self.data = {
                "host_id": "h1",
                "active_runtimes": {
                    "rt-crash": {
                        "client_run_token": "tok-1",
                        "pid": 1234,
                        "process_started_at": "2026-12-28T08:00:00.000000+00:00",
                        "job_name": "Local\\aof-" + "a" * 32,
                        "bind_address": "127.0.0.1",
                        "port": 8000,
                        "configured_port": 8000,
                        "is_override": False,
                        "started_monotonic": 1.0,
                        "observed_port": None,
                        "port_verified": False,
                        "health_probe_json": {"kind": "HTTP", "path": "/health", "interval_seconds": 5, "timeout_seconds": 2},
                    }
                },
            }

        def save(self):
            pass

    class FakeManager:
        def __init__(self):
            self._drained = False

        def inspect(self, _ident: ManagedProcessIdentity) -> str:
            return "EXITED"

        def last_exit_code(self, _ident: ManagedProcessIdentity) -> int | None:
            return 1

        def peek_logs(self, _ident: ManagedProcessIdentity):
            if self._drained:
                return [], 0, 0, 1
            return (
                [{"stream": "stderr", "text": "ModuleNotFoundError: No module named 'fastapi'"}],
                0,
                0,
                1,
            )

        def ack_logs(self, _ident, _seq, _dl=0, _db=0):
            self._drained = True

        def discard_logs(self, _ident):
            pass

    agent = HostAgent(FakeConfig(), manager=FakeManager(), client=FakeClient())
    agent._observe_runtime("rt-crash", agent.active["rt-crash"])

    assert len(calls) == 2
    assert calls[0][0] == "/runtimes/rt-crash/logs"
    assert "fastapi" in calls[0][1]["lines"][0]["text"]
    assert calls[1][0] == "/runtimes/rt-crash/observe"
    assert calls[1][1]["status"] == "EXITED"
    assert calls[1][1]["failure_reason"] == "PROCESS_EXITED_NONZERO"
    assert "rt-crash" not in agent.active
