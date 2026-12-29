"""Tests for bind_address (--host), dev launch options, static env matching, and launch-script hints."""

from __future__ import annotations

import json
import os

import pytest

from aof_hostd import env_matcher
from aof_hostd.network_addrs import addrs_conflict, normalize_bind_address, probe_host_for
from aof_hostd.process import launch
from aof_hostd.project_discovery import inspect_project


def test_network_addr_normalization_conflict_and_probe_host():
    assert normalize_bind_address("127.0.0.1") == "127.0.0.1"
    assert normalize_bind_address("0.0.0.0") == "0.0.0.0"
    assert normalize_bind_address("100.64.0.10") == "100.64.0.10"
    assert normalize_bind_address("::1") == "::1"
    assert normalize_bind_address("not-an-ip") is None
    assert normalize_bind_address("100.64.0.10/32") is None
    assert normalize_bind_address("224.0.0.1") is None

    assert probe_host_for("0.0.0.0") == "127.0.0.1"
    assert probe_host_for("::") == "::1"
    assert probe_host_for("100.64.0.10") == "100.64.0.10"

    assert addrs_conflict("0.0.0.0", "127.0.0.1") is True
    assert addrs_conflict("100.64.0.10", "0.0.0.0") is True
    assert addrs_conflict("100.64.0.10", "100.64.0.10") is True
    assert addrs_conflict("100.64.0.10", "127.0.0.1") is False


def test_launch_supports_tailscale_host_reload_extra_args_and_safe_env_vars(tmp_path):
    proj = tmp_path / "demo"
    proj.mkdir()
    (proj / ".venv" / ("Scripts" if os.name == "nt" else "bin")).mkdir(parents=True)
    py_exe = proj / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    py_exe.write_bytes(b"")
    (proj / "app.py").write_text("from fastapi import FastAPI\napp = FastAPI()\n", encoding="utf-8")

    cwd, argv, env = launch(
        tmp_path,
        {
            "executable": "python",
            "args": ["-m", "uvicorn", "app:app"],
            "port": 20001,
            "bind_address": "100.64.0.10",
            "shell": False,
            "python_env": {"kind": "project_venv", "relative_dir": ".venv"},
            "reload": True,
            "extra_args": ["--log-level", "debug"],
            "env_vars": {"APP_MODE": "mobile"},
            "relative_path": "demo",
            "relative_root": ".",
        },
    )
    assert cwd == proj
    assert argv[1:] == [
        "-m",
        "uvicorn",
        "app:app",
        "--host",
        "100.64.0.10",
        "--port",
        "20001",
        "--reload",
        "--log-level",
        "debug",
    ]
    assert env["HOST"] == "100.64.0.10"
    assert env["PORT"] == "20001"
    assert env["APP_MODE"] == "mobile"

    # Rejects shell metacharacters in extra_args
    with pytest.raises(ValueError, match="INVALID_LAUNCH_PROFILE"):
        launch(
            tmp_path,
            {
                "executable": "python",
                "args": ["-m", "uvicorn", "app:app"],
                "port": 20001,
                "bind_address": "0.0.0.0",
                "shell": False,
                "extra_args": ["--flag;whoami"],
                "relative_path": "demo",
                "relative_root": ".",
            },
        )

    # Rejects blocked/AOF env var keys
    for bad_key in ("PATH", "PYTHONPATH", "AOF_SECRET", "LD_PRELOAD"):
        with pytest.raises(ValueError, match="INVALID_LAUNCH_PROFILE"):
            launch(
                tmp_path,
                {
                    "executable": "python",
                    "args": ["-m", "uvicorn", "app:app"],
                    "port": 20001,
                    "bind_address": "127.0.0.1",
                    "shell": False,
                    "env_vars": {bad_key: "x"},
                    "relative_path": "demo",
                    "relative_root": ".",
                },
            )


def test_static_env_matcher_matches_project_venv_and_conda_fallback(tmp_path, monkeypatch):
    # 1. Project with .venv containing cv2 (via opencv_python_headless) + fastapi
    proj = tmp_path / "vision_app"
    (proj / ".git").mkdir(parents=True)
    (proj / "requirements.txt").write_text("fastapi\nopencv-python-headless\n", encoding="utf-8")
    sp = proj / ".venv" / ("Lib/site-packages" if os.name == "nt" else "lib/python3.11/site-packages")
    (sp / "cv2").mkdir(parents=True)
    (sp / "fastapi-0.115.0.dist-info").mkdir(parents=True)
    (sp / "opencv_python_headless-4.10.0.dist-info").mkdir(parents=True)
    py_exe = proj / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    py_exe.parent.mkdir(parents=True, exist_ok=True)
    py_exe.write_bytes(b"")
    (proj / "app.py").write_text(
        "import cv2\nfrom fastapi import FastAPI\napp = FastAPI()\n", encoding="utf-8"
    )
    (proj / "launch_platform.bat").write_text(
        '@echo off\n"%APP_PY%" -m uvicorn app:app --port 8095\n', encoding="utf-8"
    )

    res = inspect_project(tmp_path, "vision_app")
    assert len(res["services"]) == 1
    svc = res["services"][0]
    assert svc["launch_profile_json"]["python_env"] == {"kind": "project_venv", "relative_dir": ".venv"}
    assert svc["launch_profile_json"]["port"] == 8095
    assert svc["env_match"]["source"] == "project_venv"
    assert svc["env_match"]["matched"] == svc["env_match"]["total"]
    assert svc["env_match"]["matched"] >= 2

    # 2. Project with NO .venv -> picks matching Conda env automatically
    proj2 = tmp_path / "conda_app"
    (proj2 / ".git").mkdir(parents=True)
    (proj2 / "requirements.txt").write_text("fastapi\ncv2\n", encoding="utf-8")
    (proj2 / "app.py").write_text("import cv2\nfrom fastapi import FastAPI\napp = FastAPI()\n", encoding="utf-8")

    fake_conda_dir = tmp_path / "conda_envs" / "ai_env"
    csp = fake_conda_dir / ("Lib/site-packages" if os.name == "nt" else "lib/python3.11/site-packages")
    (csp / "cv2").mkdir(parents=True)
    (csp / "fastapi-0.115.0.dist-info").mkdir(parents=True)
    monkeypatch.setattr(env_matcher, "_list_conda_env_dirs", lambda: [("ai_env", fake_conda_dir)])

    res2 = inspect_project(tmp_path, "conda_app")
    svc2 = res2["services"][0]
    assert svc2["launch_profile_json"]["python_env"] == {"kind": "conda", "env_name": "ai_env"}
    assert svc2["env_confidence"] == "AUTO"
    assert svc2["env_match"]["source"] == "conda"
    assert svc2["env_match"]["matched"] == 2


def test_package_with_relative_import_and_required_arg_factory_falls_back_to_python_m(tmp_path):
    proj = tmp_path / "rel_pkg"
    (proj / ".git").mkdir(parents=True)
    pkg = proj / "my_web"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "app.py").write_text(
        "from fastapi import FastAPI\n"
        "from .cfg import Settings\n"
        "def create_app(settings: Settings) -> FastAPI:\n"
        "    return FastAPI()\n",
        encoding="utf-8",
    )
    (pkg / "__main__.py").write_text(
        "import uvicorn\n"
        "from .app import create_app\n"
        "uvicorn.run(create_app(None), host='127.0.0.1', port=8765)\n",
        encoding="utf-8",
    )

    res = inspect_project(tmp_path, "rel_pkg")
    assert len(res["services"]) == 1
    svc = res["services"][0]
    assert svc["relative_root"] == "."
    assert svc["launch_profile_json"]["args"] == ["-m", "my_web"]
    assert svc["launch_profile_json"]["port"] == 8765


def _create_fake_venv(venv_dir, installed_dists: list[str]) -> None:
    bin_sub = "Scripts" if os.name == "nt" else "bin"
    exe_name = "python.exe" if os.name == "nt" else "python"
    py = venv_dir / bin_sub / exe_name
    py.parent.mkdir(parents=True, exist_ok=True)
    py.write_bytes(b"")
    (venv_dir / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
    sp = venv_dir / ("Lib/site-packages" if os.name == "nt" else "lib/python3.11/site-packages")
    sp.mkdir(parents=True, exist_ok=True)
    for dist in installed_dists:
        (sp / f"{dist.replace('-', '_')}-1.0.0.dist-info").mkdir(parents=True, exist_ok=True)


def test_depth2_src_and_backend_python_entrypoint_discovery(tmp_path):
    # 1. Project with src/api/server.py + legacy app/server.py + launch wrapper script
    proj = tmp_path / "src_layout_app"
    (proj / ".git").mkdir(parents=True)
    (proj / "requirements.txt").write_text("fastapi\nuvicorn\n", encoding="utf-8")
    (proj / "app").mkdir()
    (proj / "app" / "__init__.py").write_text("", encoding="utf-8")
    (proj / "app" / "server.py").write_text(
        "import uvicorn\nfrom fastapi import FastAPI\napp = FastAPI()\n"
        "if __name__ == '__main__':\n    uvicorn.run(app, port=8000)\n",
        encoding="utf-8",
    )
    (proj / "src" / "api").mkdir(parents=True)
    (proj / "src" / "__init__.py").write_text("", encoding="utf-8")
    (proj / "src" / "api" / "__init__.py").write_text("", encoding="utf-8")
    (proj / "src" / "api" / "server.py").write_text(
        "from fastapi import FastAPI\nfrom src.core import cfg\napp = FastAPI()\n",
        encoding="utf-8",
    )
    (proj / "scripts").mkdir()
    (proj / "scripts" / "launch_platform.py").write_text(
        "cmd = ['uvicorn', 'src.api.server:app', '--port', '8018']\n",
        encoding="utf-8",
    )
    (proj / "launch_platform.bat").write_text(
        "@echo off\npython scripts\\launch_platform.py\n",
        encoding="utf-8",
    )

    res = inspect_project(tmp_path, "src_layout_app")
    assert len(res["services"]) == 1
    primary = res["services"][0]
    assert primary["name"] == "backend"
    assert primary["relative_root"] == "."
    assert primary["launch_profile_json"]["args"] == ["-m", "uvicorn", "src.api.server:app"]
    assert primary["launch_profile_json"]["port"] == 8018

    # 2. Project with backend/app/main.py where backend/ owns its own pyproject.toml + .venv
    proj2 = tmp_path / "monorepo_backend"
    (proj2 / ".git").mkdir(parents=True)
    be = proj2 / "backend"
    (be / "app").mkdir(parents=True)
    (be / "pyproject.toml").write_text(
        '[project]\nname = "be"\n[project.optional-dependencies]\nweb = ["fastapi", "uvicorn"]\n',
        encoding="utf-8",
    )
    _create_fake_venv(be / ".venv", ["fastapi", "uvicorn"])
    (be / "app" / "__init__.py").write_text("", encoding="utf-8")
    (be / "app" / "main.py").write_text(
        "from fastapi import FastAPI\nfrom app.routes import r\napp = FastAPI()\n",
        encoding="utf-8",
    )

    res2 = inspect_project(tmp_path, "monorepo_backend")
    assert "FastAPI" in res2["frameworks"]
    assert "pip" in res2["package_managers"]
    assert len(res2["services"]) == 1
    be_svc = res2["services"][0]
    assert be_svc["relative_root"] == "backend"
    assert be_svc["launch_profile_json"]["args"] == ["-m", "uvicorn", "app.main:app"]
    assert be_svc["launch_profile_json"]["python_env"] == {
        "kind": "project_venv",
        "relative_dir": "backend/.venv",
    }


def test_env_matcher_tight_auto_and_launch_script_external_venv(tmp_path, monkeypatch):
    reqs = [
        "fastapi",
        "uvicorn",
        "pydantic",
        "sqlalchemy",
        "alembic",
        "psycopg",
        "redis",
        "temporalio",
        "cryptography",
        "httpx",
        "pyyaml",
        "pytest",
        "websockets",
    ]
    # 1. Partial Conda env (6/13 = 46%, missing core deps) must NEVER be marked AUTO
    proj = tmp_path / "partial_conda_proj"
    (proj / ".git").mkdir(parents=True)
    (proj / "requirements.txt").write_text("\n".join(reqs) + "\n", encoding="utf-8")
    (proj / "app.py").write_text("from fastapi import FastAPI\napp = FastAPI()\n", encoding="utf-8")

    partial_conda = tmp_path / "conda" / "partial_env"
    _create_fake_venv(partial_conda, ["fastapi", "uvicorn", "pydantic", "httpx", "pyyaml", "pytest"])
    monkeypatch.setattr(env_matcher, "_list_conda_env_dirs", lambda: [("partial_env", partial_conda)])

    res_partial = inspect_project(tmp_path, "partial_conda_proj")
    svc_p = res_partial["services"][0]
    assert svc_p["env_confidence"] == "NEEDS_SELECTION"
    assert "python_env" not in svc_p["launch_profile_json"]

    # 2. High coverage (12/13 = 92%) BUT missing a core dep (sqlalchemy) -> still NEEDS_SELECTION
    missing_core_conda = tmp_path / "conda" / "missing_core_env"
    _create_fake_venv(missing_core_conda, [r for r in reqs if r != "sqlalchemy"])
    monkeypatch.setattr(
        env_matcher, "_list_conda_env_dirs", lambda: [("missing_core_env", missing_core_conda)]
    )
    res_core = inspect_project(tmp_path, "partial_conda_proj")
    assert res_core["services"][0]["env_confidence"] == "NEEDS_SELECTION"

    # 3. High coverage (12/13 = 92%) missing only non-core dep (websockets) -> AUTO
    non_core_conda = tmp_path / "conda" / "good_env"
    _create_fake_venv(non_core_conda, [r for r in reqs if r != "websockets"])
    monkeypatch.setattr(
        env_matcher, "_list_conda_env_dirs", lambda: [("good_env", non_core_conda)]
    )
    res_good = inspect_project(tmp_path, "partial_conda_proj")
    assert res_good["services"][0]["env_confidence"] == "AUTO"
    assert res_good["services"][0]["launch_profile_json"]["python_env"] == {
        "kind": "conda",
        "env_name": "good_env",
    }

    # 4. External venv referenced in .bat/.ps1/.sh launch script beats partial Conda env with AUTO
    ext_venv = tmp_path / "shared_envs" / ".venv"
    _create_fake_venv(ext_venv, reqs)
    monkeypatch.setattr(env_matcher, "_list_conda_env_dirs", lambda: [("partial_env", partial_conda)])

    script_cases = [
        (
            "bat_proj",
            "launch_platform.bat",
            f'@echo off\nset "VENV_DIR={ext_venv}"\n"%VENV_DIR%\\Scripts\\python.exe" -m uvicorn app:app\n'
            if os.name == "nt"
            else f'VENV_DIR="{ext_venv}"\n"$VENV_DIR/bin/python" -m uvicorn app:app\n',
        ),
        (
            "ps1_proj",
            "start.ps1",
            f'$py = "{ext_venv}\\Scripts\\python.exe"\n& $py -m uvicorn app:app\n'
            if os.name == "nt"
            else f'$py = "{ext_venv}/bin/python"\n& $py -m uvicorn app:app\n',
        ),
        (
            "sh_proj",
            "start.sh",
            f'#!/bin/sh\n"{ext_venv}/{"Scripts/python.exe" if os.name == "nt" else "bin/python"}" -m uvicorn app:app\n',
        ),
    ]
    for folder_name, script_name, script_body in script_cases:
        p = tmp_path / folder_name
        (p / ".git").mkdir(parents=True)
        (p / "requirements.txt").write_text("\n".join(reqs) + "\n", encoding="utf-8")
        (p / "app.py").write_text("from fastapi import FastAPI\napp = FastAPI()\n", encoding="utf-8")
        (p / script_name).write_text(script_body, encoding="utf-8")
        inspected = inspect_project(tmp_path, folder_name)
        svc = inspected["services"][0]
        assert svc["env_confidence"] == "AUTO", folder_name
        assert svc["launch_profile_json"]["python_env"] == {
            "kind": "external_venv",
            "venv_path": str(ext_venv),
        }, folder_name
        assert svc["env_match"]["source"] == "external_venv"
        assert svc["env_match"]["matched"] == len(reqs)


def test_dockerfile_cmd_reconciles_same_root_legacy_entrypoint_and_port(tmp_path):
    """Dockerfile CMD/ENTRYPOINT pins active backend at root '.' and prunes unreferenced legacy sibling."""
    proj = tmp_path / "app_with_legacy"
    (proj / ".git").mkdir(parents=True)
    (proj / "requirements.txt").write_text("fastapi\nuvicorn\n", encoding="utf-8")
    (proj / "app").mkdir()
    (proj / "app" / "__init__.py").write_text("", encoding="utf-8")
    (proj / "app" / "server.py").write_text(
        "from fastapi import FastAPI\nfrom app.core import x\napp = FastAPI()\n",
        encoding="utf-8",
    )
    (proj / "src" / "api").mkdir(parents=True)
    (proj / "src" / "__init__.py").write_text("", encoding="utf-8")
    (proj / "src" / "api" / "__init__.py").write_text("", encoding="utf-8")
    (proj / "src" / "api" / "server.py").write_text(
        "from fastapi import FastAPI\nfrom src.core import cfg\napp = FastAPI()\n"
        "@app.get('/health')\ndef health(): return {'ok': True}\n",
        encoding="utf-8",
    )
    (proj / "Dockerfile").write_text(
        'FROM python:3.12-slim\n'
        'EXPOSE 8018\n'
        'CMD ["uvicorn", "src.api.server:app", "--host", "0.0.0.0", "--port", "8018", "--workers", "4"]\n',
        encoding="utf-8",
    )
    (proj / "launch_platform.bat").write_text(
        "@echo off\npython -m src.interface.cli\n",
        encoding="utf-8",
    )
    (proj / "web").mkdir()
    (proj / "web" / "package.json").write_text(
        json.dumps({"name": "web", "scripts": {"dev": "vite --port 5173"}, "devDependencies": {"vite": "^5"}}),
        encoding="utf-8",
    )
    (proj / "web" / "vite.config.ts").write_text(
        "export default { server: { proxy: { '/api': { target: 'http://127.0.0.1:8018' } } } }\n",
        encoding="utf-8",
    )

    res = inspect_project(tmp_path, "app_with_legacy")
    names = [s["name"] for s in res["services"]]
    assert names == ["backend", "web-frontend"]
    be = res["services"][0]
    assert be["launch_profile_json"]["args"] == ["-m", "uvicorn", "src.api.server:app"]
    assert be["launch_profile_json"]["port"] == 8018
    assert be["health_probe_json"]["kind"] == "HTTP"
    assert be["health_probe_json"]["path"] == "/health"


def test_compose_multi_backend_and_independent_subdir_preserved(tmp_path):
    """docker-compose declaring two root backends preserves both while pruning unreferenced legacy; independent subdirs stay."""
    proj = tmp_path / "compose_multi"
    (proj / ".git").mkdir(parents=True)
    (proj / "requirements.txt").write_text("fastapi\nuvicorn\n", encoding="utf-8")
    for sub in ("api", "admin", "legacy"):
        d = proj / sub
        d.mkdir()
        (d / "__init__.py").write_text("", encoding="utf-8")
        (d / "main.py").write_text(
            f"from fastapi import FastAPI\nfrom {sub}.util import h\napp = FastAPI()\n",
            encoding="utf-8",
        )
    # Independent sub-service with its own requirements.txt & relative_root='billing'
    billing = proj / "billing"
    billing.mkdir()
    (billing / "requirements.txt").write_text("fastapi\nuvicorn\n", encoding="utf-8")
    (billing / "main.py").write_text("from fastapi import FastAPI\napp = FastAPI()\n", encoding="utf-8")

    (proj / "docker-compose.yml").write_text(
        "services:\n"
        "  postgres:\n"
        "    image: postgres:16\n"
        "  api:\n"
        "    build: .\n"
        '    command: ["uvicorn", "api.main:app", "--host", "0.0.0.0", "--port", "8010"]\n'
        "  admin:\n"
        "    build: .\n"
        "    command: uvicorn admin.main:app --port 8020\n",
        encoding="utf-8",
    )

    res = inspect_project(tmp_path, "compose_multi")
    by_args = {tuple(s["launch_profile_json"]["args"]): s for s in res["services"]}
    assert ("-m", "uvicorn", "api.main:app") in by_args
    assert ("-m", "uvicorn", "admin.main:app") in by_args
    assert ("-m", "uvicorn", "main:app") in by_args  # billing/ with own manifest
    assert ("-m", "uvicorn", "legacy.main:app") not in by_args
    assert by_args[("-m", "uvicorn", "api.main:app")]["launch_profile_json"]["port"] == 8010
    assert by_args[("-m", "uvicorn", "admin.main:app")]["launch_profile_json"]["port"] == 8020


def test_dockerfile_entrypoint_plus_cmd_factory_reconciles(tmp_path):
    """Split ENTRYPOINT + CMD in Dockerfile (with --factory) reconciles active target and port."""
    proj = tmp_path / "split_df"
    (proj / ".git").mkdir(parents=True)
    (proj / "requirements.txt").write_text("fastapi\nuvicorn\n", encoding="utf-8")
    (proj / "app").mkdir()
    (proj / "app" / "__init__.py").write_text("", encoding="utf-8")
    (proj / "app" / "main.py").write_text(
        "from fastapi import FastAPI\nfrom app.x import y\napp = FastAPI()\n", encoding="utf-8"
    )
    (proj / "svc").mkdir()
    (proj / "svc" / "__init__.py").write_text("", encoding="utf-8")
    (proj / "svc" / "main.py").write_text(
        "from fastapi import FastAPI\nfrom svc.x import y\ndef create_app():\n    return FastAPI()\n",
        encoding="utf-8",
    )
    (proj / "Dockerfile").write_text(
        'FROM python:3.12\n'
        'ENTRYPOINT ["python", "-m", "uvicorn"]\n'
        'CMD ["svc.main:create_app", "--factory", "--port", "8090"]\n',
        encoding="utf-8",
    )

    res = inspect_project(tmp_path, "split_df")
    assert len(res["services"]) == 1
    svc = res["services"][0]
    assert svc["launch_profile_json"]["args"] == ["-m", "uvicorn", "svc.main:create_app", "--factory"]
    assert svc["launch_profile_json"]["port"] == 8090
