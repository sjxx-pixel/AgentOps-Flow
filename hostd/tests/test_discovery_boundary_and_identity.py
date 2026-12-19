"""Tests for unified browse/inspect/batch classification and opaque directory identity."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from aof_hostd.discovery import directory_identity
from aof_hostd.project_discovery import browse_directory, discover_projects, inspect_project


def _make_fastapi_app(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    (path / ".git").mkdir(exist_ok=True)
    (path / "requirements.txt").write_text("fastapi\nuvicorn\n", encoding="utf-8")
    (path / "main.py").write_text(
        "from fastapi import FastAPI\napp = FastAPI()\n", encoding="utf-8"
    )


def test_unified_container_classification_and_no_service_aggregation(tmp_path: Path):
    dev_root = tmp_path / "course_projects"
    week4 = dev_root / "week4"
    for idx in range(5):
        _make_fastapi_app(week4 / f"app_{idx}")

    # Browse at authorized root sees week4 as CONTAINER
    b_root = browse_directory(dev_root, ".")
    assert b_root["is_authorized_root"] is True
    assert b_root["directory_role"] == "CONTAINER"
    assert b_root["classification"] == "CONTAINER"
    by_name = {e["name"]: e for e in b_root["entries"]}
    assert by_name["week4"]["directory_role"] == "CONTAINER"
    assert by_name["week4"]["classification"] == "CONTAINER"
    assert by_name["week4"]["recommended_selected"] is False

    # Inspect on week4 also classifies as CONTAINER and refuses to aggregate child apps
    inspected = inspect_project(dev_root, "week4")
    assert inspected["directory_role"] == "CONTAINER"
    assert inspected["classification"] == "CONTAINER"
    assert inspected["recommended_selected"] is False
    assert inspected["services"] == []

    # Batch scan discovers all 5 independent apps as APP_PROJECT (not misclassified as NESTED_REPO)
    batch = discover_projects(dev_root, max_depth=4)
    by_rel = {p["relative_path"]: p for p in batch["projects"]}
    for idx in range(5):
        proj = by_rel[f"week4/app_{idx}"]
        assert proj["classification"] == "APP_PROJECT"
        assert proj["directory_role"] == "PROJECT_ROOT"
        assert proj["recommended_selected"] is True


def test_multi_service_root_and_internal_service_detection(tmp_path: Path):
    # Fullstack project directly at authorized root (no .git, complementary frontend + backend)
    (tmp_path / "backend").mkdir()
    (tmp_path / "backend" / "requirements.txt").write_text("fastapi\n", encoding="utf-8")
    (tmp_path / "backend" / "main.py").write_text(
        "from fastapi import FastAPI\napp = FastAPI()\n", encoding="utf-8"
    )
    (tmp_path / "frontend").mkdir()
    (tmp_path / "frontend" / "package.json").write_text(
        json.dumps({"name": "web", "scripts": {"dev": "vite"}, "dependencies": {"vue": "^3"}}),
        encoding="utf-8",
    )

    inspected_root = inspect_project(tmp_path, ".")
    assert inspected_root["is_authorized_root"] is True
    assert inspected_root["directory_role"] == "PROJECT_ROOT"
    assert inspected_root["classification"] == "APP_PROJECT"
    assert len(inspected_root["services"]) == 2

    # Direct child inside a multi-service parent is identified as INTERNAL_SERVICE
    inspected_child = inspect_project(tmp_path, "frontend")
    assert inspected_child["directory_role"] == "INTERNAL_SERVICE"
    assert inspected_child["recommended_selected"] is False


def test_zero_service_folder_is_not_recommended_selected_by_default(tmp_path: Path):
    docs_only = tmp_path / "docs_and_scripts"
    (docs_only / "docs").mkdir(parents=True)
    (docs_only / "README.md").write_text("# notes\n", encoding="utf-8")

    inspected = inspect_project(tmp_path, "docs_and_scripts")
    assert inspected["services"] == []
    assert inspected["recommended_selected"] is False
    assert inspected["has_children"] is True


def test_opaque_directory_identity_matches_across_overlapping_roots_without_path_leak(tmp_path: Path):
    parent_root = tmp_path / "dev_root"
    child_root = parent_root / "nested"
    app_dir = child_root / "Health_Agent"
    app_dir.mkdir(parents=True)

    secret = b"0123456789abcdef0123456789abcdef"
    ws_id = "11111111-1111-1111-1111-111111111111"

    id_from_parent = directory_identity(
        parent_root, "nested/Health_Agent", workspace_id=ws_id, key_id="k12345678", secret=secret
    )
    id_from_child = directory_identity(
        child_root, "Health_Agent", workspace_id=ws_id, key_id="k12345678", secret=secret
    )
    id_of_parent = directory_identity(
        parent_root, "nested", workspace_id=ws_id, key_id="k12345678", secret=secret
    )

    assert id_from_parent["self"] == id_from_child["self"]
    assert id_of_parent["self"] in id_from_child["ancestors"]

    if os.name == "nt":
        id_lowercase = directory_identity(
            child_root, "health_agent", workspace_id=ws_id, key_id="k12345678", secret=secret
        )
        assert id_lowercase["self"] == id_from_child["self"]

    serialized = json.dumps(id_from_parent)
    assert "Health_Agent" not in serialized
    assert "dev_root" not in serialized
    assert str(tmp_path) not in serialized


def test_package_script_absolute_paths_not_exposed_and_portable_preserved(tmp_path: Path):
    # 1. Scripts with Windows, UNC, or POSIX multi-segment absolute paths (/srv, /tmp, /Users)
    #    must not leak raw paths and available_scripts must not be emitted.
    for name, dev_cmd in (
        ("win_app", r"vite --config C:\Users\alice\secret\vite.config.ts --port 5173"),
        ("unc_app", r"vite --config \\fileserver\share\vite.config.ts"),
        ("srv_app", "vite --config /srv/alice/vite.config.ts"),
        ("tmp_app", "node --env-file=/tmp/alice/rules.env server.js"),
    ):
        app_dir = tmp_path / name
        app_dir.mkdir()
        (app_dir / "package.json").write_text(
            json.dumps(
                {
                    "name": name,
                    "scripts": {
                        "dev": dev_cmd,
                        "lint": "eslint /Users/alice/private/rules.js",
                    },
                    "dependencies": {"vue": "^3.4.0", "vite": "^5.0.0"},
                }
            ),
            encoding="utf-8",
        )
        inspected = inspect_project(tmp_path, name)
        serialized = json.dumps(inspected)
        assert "alice" not in serialized
        assert "fileserver" not in serialized
        assert "/srv/" not in serialized
        assert "/tmp/" not in serialized
        assert "available_scripts" not in serialized
        assert "SCRIPT_CONTAINS_HOST_PATH" in inspected["signals"]
        assert inspected["services"] == []

    # 2. Portable scripts (relative paths, single-segment routes, HTTP URLs) remain intact
    ok_dir = tmp_path / "portable_app"
    ok_dir.mkdir()
    (ok_dir / "package.json").write_text(
        json.dumps(
            {
                "name": "portable-app",
                "scripts": {
                    "dev": "NEXT_PUBLIC_API=/api API_URL=http://127.0.0.1:8000 vite --config ./vite.config.ts",
                    "lint": "eslint /srv/should-not-appear/rules.js",
                },
                "dependencies": {"vue": "^3.4.0", "vite": "^5.0.0"},
            }
        ),
        encoding="utf-8",
    )
    ok_inspected = inspect_project(tmp_path, "portable_app")
    ok_serialized = json.dumps(ok_inspected)
    assert "should-not-appear" not in ok_serialized
    assert "available_scripts" not in ok_serialized
    assert len(ok_inspected["services"]) == 1
    assert ok_inspected["services"][0]["launch_profile_json"]["script_name"] == "dev"
