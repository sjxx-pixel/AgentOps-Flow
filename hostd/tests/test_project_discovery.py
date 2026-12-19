"""Tests for Slice 1 generic project-level static discovery and directory browsing."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from aof_hostd.project_discovery import (
    browse_directory,
    detect_host_environments,
    discover_projects,
    inspect_project,
)


def _make_venv(project_dir: Path, name: str = ".venv") -> Path:
    py = (
        project_dir / name / "Scripts" / "python.exe"
        if os.name == "nt"
        else project_dir / name / "bin" / "python"
    )
    py.parent.mkdir(parents=True, exist_ok=True)
    py.write_bytes(b"")
    return py


def test_discover_groups_fullstack_project_and_ignores_internal_index_js(tmp_path):
    app = tmp_path / "group_a" / "portal"
    (app / ".git").mkdir(parents=True)
    _make_venv(app, ".venv")
    (app / "pyproject.toml").write_text(
        '[project]\nname = "portal"\ndependencies = ["fastapi>=0.115", "redis>=5.0", "pymysql>=1.1"]\n',
        encoding="utf-8",
    )
    (app / "docker-compose.yml").write_text(
        "services:\n  mysql:\n    image: mysql:8.0\n  redis:\n    image: redis:7-alpine\n  web:\n    build: .\n",
        encoding="utf-8",
    )
    (app / ".env").write_text("SUPER_SECRET_SHOULD_NOT_BE_READ=12345\n", encoding="utf-8")
    (app / "api").mkdir()
    (app / "api" / "main.py").write_text(
        "from fastapi import FastAPI\n"
        "from api.routes import router\n"
        "def create_app() -> FastAPI:\n"
        "    app = FastAPI()\n"
        "    return app\n"
        "app = create_app()\n",
        encoding="utf-8",
    )
    fe = app / "frontend"
    (fe / "mock").mkdir(parents=True)
    (fe / "src" / "router").mkdir(parents=True)
    (fe / "package.json").write_text(
        json.dumps(
            {
                "name": "portal-ui",
                "scripts": {"dev": "vite", "build": "vite build"},
                "dependencies": {"vue": "^3.4.0"},
                "devDependencies": {"vite": "^5.0.0"},
            }
        ),
        encoding="utf-8",
    )
    (fe / "package-lock.json").write_text("{}", encoding="utf-8")
    (fe / "vite.config.js").write_text(
        "export default { server: { port: 5175, proxy: { '/api': { target: 'http://localhost:8000' } } } }\n",
        encoding="utf-8",
    )
    (fe / "mock" / "index.js").write_text("export default []\n", encoding="utf-8")
    (fe / "src" / "router" / "index.js").write_text("export default []\n", encoding="utf-8")

    result = discover_projects(tmp_path)
    assert result["mode"] == "projects"
    assert str(tmp_path) not in json.dumps(result)
    assert "SUPER_SECRET_SHOULD_NOT_BE_READ" not in json.dumps(result)
    assert len(result["projects"]) == 1

    proj = result["projects"][0]
    assert proj["relative_path"] == "group_a/portal"
    assert proj["classification"] == "APP_PROJECT"
    assert proj["recommended_selected"] is True
    assert proj["has_git"] is True
    assert proj["has_env_file"] is True
    assert {"FastAPI", "Vue", "Vite"} <= set(proj["frameworks"])
    dep_names = {d["name"] for d in proj["external_dependencies"]}
    assert {"mysql", "redis"} <= dep_names

    svcs = {s["service_kind"]: s for s in proj["services"]}
    assert set(svcs) == {"BACKEND", "FRONTEND"}
    be = svcs["BACKEND"]
    assert be["relative_root"] == "."
    assert be["launch_profile_json"]["args"] == ["-m", "uvicorn", "api.main:app"]
    assert be["launch_profile_json"]["python_env"] == {
        "kind": "project_venv",
        "relative_dir": ".venv",
    }
    fe_svc = svcs["FRONTEND"]
    assert fe_svc["name"] == "frontend"
    assert fe_svc["relative_root"] == "frontend"
    assert fe_svc["launch_profile_json"]["kind"] == "package_script"
    assert fe_svc["launch_profile_json"]["executable"] == "npm"
    assert fe_svc["launch_profile_json"]["script_name"] == "dev"
    assert fe_svc["launch_profile_json"]["port"] == 5175
    assert proj["service_relations"] == [
        {"from": "frontend", "to": "backend", "proxy_port_hint": 8000}
    ]


def test_discover_classifies_nested_cluster_backup_and_respects_exclusions(tmp_path):
    # Main app project
    main_app = tmp_path / "workspace" / "main_app"
    (main_app / ".git").mkdir(parents=True)
    (main_app / "main.py").write_text("from fastapi import FastAPI\napp: FastAPI = FastAPI()\n")
    (main_app / "requirements.txt").write_text("fastapi\n")

    # Nested git repo inside main_app
    nested = main_app / "vendor_copy" / "sub_repo"
    (nested / ".git").mkdir(parents=True)
    (nested / "server.js").write_text("console.log('hi')\n")

    # Multi-repo reference cluster (4 sibling .git repos under one grouping dir)
    cluster = tmp_path / "workspace" / "refs"
    for i in range(4):
        repo = cluster / f"oss_{i}"
        (repo / ".git").mkdir(parents=True)
        (repo / "pyproject.toml").write_text(f'[project]\nname = "oss-{i}"\n')

    # Auxiliary backup directory
    backup = tmp_path / "workspace" / "main_app-backup-2026"
    backup.mkdir(parents=True)
    (backup / "package.json").write_text(
        json.dumps({"name": "bak", "scripts": {"dev": "vite"}, "dependencies": {"vue": "^3"}})
    )

    first = discover_projects(tmp_path)
    by_path = {p["relative_path"]: p for p in first["projects"]}
    assert by_path["workspace/main_app"]["classification"] == "APP_PROJECT"
    assert by_path["workspace/main_app"]["recommended_selected"] is True
    assert by_path["workspace/main_app/vendor_copy/sub_repo"]["classification"] == "NESTED_REPO"
    assert by_path["workspace/main_app/vendor_copy/sub_repo"]["recommended_selected"] is False
    assert by_path["workspace/refs/oss_0"]["classification"] == "NESTED_REPO"
    assert by_path["workspace/main_app-backup-2026"]["classification"] == "AUXILIARY_OR_BACKUP"

    # Excluding workspace/refs and backup prunes them completely on next scan
    second = discover_projects(
        tmp_path,
        excluded_paths=("workspace/refs", "workspace/main_app-backup-2026"),
    )
    paths = {p["relative_path"] for p in second["projects"]}
    assert "workspace/main_app" in paths
    assert not any(p.startswith("workspace/refs") for p in paths)
    assert "workspace/main_app-backup-2026" not in paths


def test_browse_and_inspect_project_jailed(tmp_path):
    svc_dir = tmp_path / "course" / "demo_svc"
    (svc_dir / ".git").mkdir(parents=True)
    (svc_dir / "package.json").write_text(
        json.dumps(
            {
                "name": "demo-web",
                "scripts": {"dev": "next dev"},
                "dependencies": {"next": "15.0.0", "react": "19.0.0"},
            }
        )
    )
    (svc_dir / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")

    top = browse_directory(tmp_path, ".")
    assert [e["relative_path"] for e in top["entries"]] == ["course"]
    assert top["entries"][0]["has_children"] is True

    sub = browse_directory(tmp_path, "course")
    assert len(sub["entries"]) == 1
    entry = sub["entries"][0]
    assert entry["relative_path"] == "course/demo_svc"
    assert entry["has_git"] is True
    assert entry["has_package_json"] is True

    inspected = inspect_project(tmp_path, "course/demo_svc")
    assert inspected["package_managers"] == ["pnpm"]
    assert inspected["services"][0]["launch_profile_json"]["executable"] == "pnpm"
    assert inspected["services"][0]["launch_profile_json"]["port"] == 3000

    with pytest.raises(ValueError):
        browse_directory(tmp_path, "../escape")


def test_detect_host_environments_exposes_no_absolute_paths():
    envs = detect_host_environments()
    encoded = json.dumps(envs)
    assert ":\\" not in encoded and ":/" not in encoded
    assert isinstance(envs["conda_envs"], list)
    assert isinstance(envs["package_managers"], list)
