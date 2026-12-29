"""Batch 3 regression tests for hostd project discovery container-root fixes (P0-14)."""

from __future__ import annotations

import os
from pathlib import Path

from aof_hostd.discovery import directory_identity
from aof_hostd.project_discovery import browse_directory, discover_projects, inspect_project


def _make_venv(folder: Path, name: str = ".venv") -> None:
    py = (
        folder / name / "Scripts" / "python.exe"
        if os.name == "nt"
        else folder / name / "bin" / "python"
    )
    py.parent.mkdir(parents=True, exist_ok=True)
    py.write_bytes(b"")


def test_single_folder_root_without_manifest_is_not_container(tmp_path: Path):
    """A directly authorized folder with main.py + data/ (no .git/requirements.txt) must be importable."""
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "notes.txt").write_text("sample\n", encoding="utf-8")
    (tmp_path / "main.py").write_text(
        "from fastapi import FastAPI\napp = FastAPI()\n", encoding="utf-8"
    )

    browsed = browse_directory(tmp_path, ".")
    assert browsed["directory_role"] == "PROJECT_ROOT"
    assert browsed["classification"] == "APP_PROJECT"
    assert browsed["recommended_selected"] is True

    inspected = inspect_project(tmp_path, ".")
    assert inspected["directory_role"] == "PROJECT_ROOT"
    assert inspected["classification"] == "APP_PROJECT"
    assert inspected["recommended_selected"] is True
    assert "FastAPI" in inspected["frameworks"]
    assert len(inspected["services"]) == 1
    assert inspected["services"][0]["launch_profile_json"]["args"] == [
        "-m",
        "uvicorn",
        "main:app",
    ]

    discovered = discover_projects(tmp_path)
    by_rel = {p["relative_path"]: p for p in discovered["projects"]}
    assert "." in by_rel
    assert by_rel["."]["classification"] == "APP_PROJECT"
    assert len(by_rel["."]["services"]) == 1


def test_single_folder_root_plain_python_script_without_manifest_inspects_service(tmp_path: Path):
    """Plain main.py + data/ without frameworks still avoids CONTAINER dead-end and detects service."""
    (tmp_path / "data").mkdir()
    (tmp_path / "main.py").write_text("print('ready')\n", encoding="utf-8")

    browsed = browse_directory(tmp_path, ".")
    assert browsed["classification"] != "CONTAINER"

    inspected = inspect_project(tmp_path, ".")
    assert inspected["classification"] != "CONTAINER"
    assert len(inspected["services"]) == 1
    assert inspected["services"][0]["launch_profile_json"]["args"] == ["main.py"]


def test_multi_python_service_folder_without_js_is_detected_as_project(tmp_path: Path):
    """Multi-Python-service folder (e.g. backend/ + agent/, no JS, no child .git) must not dead-end as CONTAINER."""
    for subdir in ("backend", "agent"):
        d = tmp_path / subdir
        d.mkdir()
        (d / "requirements.txt").write_text("fastapi\nuvicorn\n", encoding="utf-8")
        (d / "main.py").write_text(
            "from fastapi import FastAPI\napp = FastAPI()\n", encoding="utf-8"
        )

    browsed = browse_directory(tmp_path, ".")
    assert browsed["directory_role"] == "PROJECT_ROOT"
    assert browsed["classification"] == "APP_PROJECT"
    assert "MULTI_SERVICE_PROJECT" in browsed["signals"]

    inspected = inspect_project(tmp_path, ".")
    assert inspected["directory_role"] == "PROJECT_ROOT"
    assert inspected["classification"] == "APP_PROJECT"
    assert inspected["recommended_selected"] is True
    assert len(inspected["services"]) == 2
    ports = sorted(s["launch_profile_json"]["port"] for s in inspected["services"])
    assert len(set(ports)) == 2

    discovered = discover_projects(tmp_path)
    assert [p["relative_path"] for p in discovered["projects"]] == ["."]
    assert len(discovered["projects"][0]["services"]) == 2


def test_nested_multi_python_service_folder_under_workspace_root(tmp_path: Path):
    """Nested multi-Python-service project under a workspace root is detected cleanly."""
    proj = tmp_path / "multi_py_app"
    for subdir in ("api", "worker"):
        d = proj / subdir
        d.mkdir(parents=True)
        (d / "main.py").write_text(
            "from fastapi import FastAPI\napp = FastAPI()\n", encoding="utf-8"
        )

    inspected = inspect_project(tmp_path, "multi_py_app")
    assert inspected["directory_role"] == "PROJECT_ROOT"
    assert inspected["classification"] == "APP_PROJECT"
    assert "MULTI_SERVICE_PROJECT" in inspected["signals"]
    assert len(inspected["services"]) == 2

    discovered = discover_projects(tmp_path)
    by_rel = {p["relative_path"]: p for p in discovered["projects"]}
    assert "multi_py_app" in by_rel
    assert len(by_rel["multi_py_app"]["services"]) == 2


def test_genuine_workspace_containers_preserved_and_pinned_inspect_succeeds(tmp_path: Path):
    """Genuine workspace containers stay CONTAINER; explicit pinned inspect returns services + identity."""
    # Case 1: Independent non-git Python projects each with own .venv & requirements.txt and no shared root clues
    ws = tmp_path / "independent_ws"
    for name in ("proj_alpha", "proj_beta"):
        p = ws / name
        p.mkdir(parents=True)
        _make_venv(p, ".venv")
        (p / "requirements.txt").write_text("fastapi\n", encoding="utf-8")
        (p / "main.py").write_text("from fastapi import FastAPI\napp = FastAPI()\n", encoding="utf-8")

    browsed = browse_directory(ws, ".")
    assert browsed["classification"] == "CONTAINER"
    assert browsed["directory_role"] == "CONTAINER"

    discovered = discover_projects(ws)
    assert sorted(p["relative_path"] for p in discovered["projects"]) == ["proj_alpha", "proj_beta"]

    # Explicit pin + inspect overrides CONTAINER and returns real services + trusted directory_identity
    secret = b"0123456789abcdef0123456789abcdef"
    id_fn = lambda rel: directory_identity(  # noqa: E731
        ws, rel, workspace_id="11111111-1111-1111-1111-111111111111", key_id="k12345678", secret=secret
    )
    pinned = inspect_project(ws, ".", pinned_roots=(".",), identity_fn=id_fn)
    assert pinned["classification"] == "APP_PROJECT"
    assert pinned["directory_role"] == "PROJECT_ROOT"
    assert "USER_PINNED" in pinned["signals"]
    assert len(pinned["services"]) == 2
    assert "directory_identity" in pinned
    assert pinned["directory_identity"]["self"]
