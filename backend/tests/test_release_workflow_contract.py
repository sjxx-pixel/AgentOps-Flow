"""Mechanical contract checks for the automated Windows installer & SLSA provenance workflow."""

from __future__ import annotations

import json
from pathlib import Path
import re
import tomllib

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "release-windows.yml"


def test_workspace_manifests_share_identical_semver() -> None:
    backend_ver = tomllib.loads((REPO_ROOT / "backend" / "pyproject.toml").read_text("utf-8"))["project"]["version"]
    hostd_ver = tomllib.loads((REPO_ROOT / "hostd" / "pyproject.toml").read_text("utf-8"))["project"]["version"]
    frontend_ver = json.loads((REPO_ROOT / "frontend" / "package.json").read_text("utf-8"))["version"]
    desktop_ver = json.loads((REPO_ROOT / "desktop" / "package.json").read_text("utf-8"))["version"]
    cargo_ver = tomllib.loads((REPO_ROOT / "desktop" / "src-tauri" / "Cargo.toml").read_text("utf-8"))["package"]["version"]
    tauri_ver = json.loads((REPO_ROOT / "desktop" / "src-tauri" / "tauri.conf.json").read_text("utf-8"))["version"]

    proto_txt = (REPO_ROOT / "backend" / "app" / "mcp" / "protocol.py").read_text("utf-8")
    match = re.search(r'_SERVER_INFO\s*=\s*\{[^}]*"version"\s*:\s*"([^"]+)"', proto_txt)
    assert match is not None, "MCP _SERVER_INFO version missing"
    mcp_ver = match.group(1)

    versions = {
        "backend/pyproject.toml": backend_ver,
        "hostd/pyproject.toml": hostd_ver,
        "frontend/package.json": frontend_ver,
        "desktop/package.json": desktop_ver,
        "desktop/src-tauri/Cargo.toml": cargo_ver,
        "desktop/src-tauri/tauri.conf.json": tauri_ver,
        "backend/app/mcp/protocol.py": mcp_ver,
    }
    assert re.fullmatch(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?", backend_ver)
    assert len(set(versions.values())) == 1, f"Workspace version drift detected: {versions!r}"


def test_release_windows_workflow_enforces_protected_branch_hostd_sha256_and_provenance() -> None:
    assert WORKFLOW_PATH.is_file(), "Missing .github/workflows/release-windows.yml"
    raw = WORKFLOW_PATH.read_text("utf-8")
    doc = yaml.safe_load(raw)

    # PyYAML parses bare `on:` as boolean True in YAML 1.1
    triggers = doc.get("on") or doc.get(True)
    assert isinstance(triggers, dict)
    tag_patterns = triggers["push"]["tags"]
    assert any("v[0-9]+" in pat for pat in tag_patterns)

    job = doc["jobs"]["release-windows"]
    assert job["runs-on"] == "windows-latest"
    assert "refs/tags/v" in job["if"]

    perms = job["permissions"]
    assert perms["contents"] == "write"
    assert perms["id-token"] == "write"
    assert perms["attestations"] == "write"

    steps = job["steps"]
    all_runs = "\n".join(str(step.get("run", "")) for step in steps)
    all_uses = [str(step.get("uses", "")) for step in steps if step.get("uses")]

    # 1. Only allow tags from protected main branch
    assert "merge-base --is-ancestor" in all_runs
    assert "refs/remotes/origin/main" in all_runs
    assert "/branches/main" in all_runs and ".protected" in all_runs

    # 2. Bundle unified Python companion (backend + aof-hostd + mcp), not just Tauri shell
    assert "./hostd" in all_runs and "./backend" in all_runs and "pyinstaller" in all_runs
    assert "build:sidecar" in all_runs
    assert '"hostd"' in all_runs and "aof-sidecar.exe" in all_runs

    # 3. Publish SHA256SUMS.txt alongside .exe and .msi
    assert "SHA256SUMS.txt" in all_runs
    assert "_x64-setup.exe" in all_runs
    assert "_x64_en-US.msi" in all_runs

    # 4. Attest SLSA build provenance & honestly distinguish from Authenticode / SmartScreen
    assert any(u.startswith("actions/attest-build-provenance@") for u in all_uses)
    assert "gh attestation verify" in all_runs
    assert "SmartScreen" in all_runs and "Authenticode" in all_runs


def test_readmes_document_provenance_verification_and_smartscreen_distinction() -> None:
    readme_en = (REPO_ROOT / "README.md").read_text("utf-8")
    readme_zh = (REPO_ROOT / "README.zh-CN.md").read_text("utf-8")
    for text in (readme_en, readme_zh):
        assert "gh attestation verify" in text
        assert "SHA256SUMS.txt" in text
        assert "SmartScreen" in text
        assert "Authenticode" in text
