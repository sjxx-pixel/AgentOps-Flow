"""Bounded directory browsing and project/workspace evidence classification."""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from time import monotonic
from typing import Any

from ..discovery import NODE, PYTHON, SKIP, jailed

from .constants_and_env import (
    _has_auxiliary_segment,
    AUXILIARY_DIR_TOKENS,
    BROWSE_MAX_ENTRIES,
    DEADLINE_SECONDS,
    INTERNAL_CODE_DIRS,
    _is_under,
    _norm_rel,
    _read_bounded,
    _safe_lstat_kind,
    _scan_dir_markers_cached,
    detect_host_environments,
)

def _has_own_manifest(markers: dict[str, Any]) -> bool:
    return bool({"package.json", "pyproject.toml", "requirements.txt"} & markers["files"])


def _has_own_entry(markers: dict[str, Any]) -> bool:
    return bool((set(PYTHON) | set(NODE)) & markers["files"])


def _has_workspace_manifest(root: Path, rel: str, markers: dict[str, Any]) -> bool:
    if "pnpm-workspace.yaml" in markers["files"]:
        return True
    if "package.json" not in markers["files"]:
        return False
    pkg_rel = "package.json" if rel == "." else f"{rel}/package.json"
    raw = _read_bounded(root, pkg_rel)
    if not raw:
        return False
    try:
        doc = json.loads(raw.decode("utf-8-sig", errors="replace"))
    except ValueError:
        return False
    return isinstance(doc, dict) and bool(doc.get("workspaces"))


_SHARED_ROOT_FILES = frozenset({".env", ".env.example", "Dockerfile", "Makefile", "README.md"})
_SHARED_ROOT_SUFFIXES = (".bat", ".sh", ".ps1", ".py")


def _has_shared_root_clue(markers: dict[str, Any]) -> bool:
    if markers["has_venv"] or (_SHARED_ROOT_FILES & markers["files"]):
        return True
    return any(f.lower().endswith(_SHARED_ROOT_SUFFIXES) for f in markers["files"])


def _is_multi_python_service_parent(
    markers: dict[str, Any],
    *,
    git_children: int,
    project_children: int,
    py_service_dirs: set[str],
    js_service_dirs: set[str],
    py_dirs_with_manifest: set[str],
    py_dirs_with_venv: set[str],
) -> bool:
    """Detect a multi-Python-service project (no JS, no nested git repos) without hardcoding names."""
    if git_children != 0 or js_service_dirs or len(py_service_dirs) < 2:
        return False
    if project_children != len(py_service_dirs):
        return False
    if _has_shared_root_clue(markers) or len(py_dirs_with_manifest) < len(py_service_dirs):
        return True
    return len(py_service_dirs) <= 4 and not py_dirs_with_venv


def _peek_children_structure(
    folder: Path,
    markers: dict[str, Any],
    *,
    cache: dict[Path, dict[str, Any]] | None = None,
    deadline: float | None = None,
) -> dict[str, Any]:
    """Bounded one-level structural summary of direct child directories."""
    visible_dirs = [
        d
        for d in sorted(markers["dirs"], key=str.casefold)
        if d.casefold() not in SKIP and d != ".git"
    ]
    git_children = 0
    project_children = 0
    py_service_dirs: set[str] = set()
    js_service_dirs: set[str] = set()
    py_dirs_with_manifest: set[str] = set()
    py_dirs_with_venv: set[str] = set()
    truncated = False
    for idx, dname in enumerate(visible_dirs):
        if idx >= 48 or (deadline is not None and monotonic() >= deadline):
            truncated = True
            break
        low = dname.casefold()
        if low in INTERNAL_CODE_DIRS or low in AUXILIARY_DIR_TOKENS:
            continue
        sub = folder / dname
        if _safe_lstat_kind(sub) != "dir":
            continue
        sub_m = _scan_dir_markers_cached(sub, cache)
        if sub_m["has_git"]:
            git_children += 1
            project_children += 1
            continue
        sub_has_js = "package.json" in sub_m["files"]
        sub_has_py_manifest = bool({"pyproject.toml", "requirements.txt"} & sub_m["files"])
        sub_has_py = sub_has_py_manifest or bool(set(PYTHON) & sub_m["files"])
        if sub_m["has_compose"] or sub_has_js or sub_has_py or _has_own_entry(sub_m):
            project_children += 1
        if sub_has_js:
            js_service_dirs.add(dname)
        if sub_has_py:
            py_service_dirs.add(dname)
            if sub_has_py_manifest:
                py_dirs_with_manifest.add(dname)
            if sub_m["has_venv"]:
                py_dirs_with_venv.add(dname)
    # Recognize both complementary (Python + JS) and multi-Python-service projects.
    complementary_parent = (
        git_children == 0
        and bool(py_service_dirs)
        and bool(js_service_dirs)
        and any(p != j for p in py_service_dirs for j in js_service_dirs)
    )
    multi_py_parent = _is_multi_python_service_parent(
        markers,
        git_children=git_children,
        project_children=project_children,
        py_service_dirs=py_service_dirs,
        js_service_dirs=js_service_dirs,
        py_dirs_with_manifest=py_dirs_with_manifest,
        py_dirs_with_venv=py_dirs_with_venv,
    )
    is_multi_service_parent = complementary_parent or multi_py_parent
    return {
        "has_children": bool(visible_dirs),
        "git_children": git_children,
        "project_children": project_children,
        "is_multi_service_parent": is_multi_service_parent,
        "truncated": truncated,
    }


def _ancestor_structure(
    root: Path,
    rel: str,
    *,
    cache: dict[Path, dict[str, Any]] | None = None,
) -> tuple[bool, bool]:
    """Return (has_git_ancestor, is_internal_service_of_parent)."""
    if rel == ".":
        return False, False
    parts = PurePosixPath(rel).parts
    has_git_ancestor = False
    for depth in range(len(parts) - 1, -1, -1):
        anc_rel = "." if depth == 0 else "/".join(parts[:depth])
        try:
            anc_path = jailed(root, anc_rel)
        except ValueError:
            continue
        anc_m = _scan_dir_markers_cached(anc_path, cache)
        if anc_m["has_git"]:
            has_git_ancestor = True
            if depth == len(parts) - 1:
                return True, True
        if depth == len(parts) - 1 and (
            anc_m["has_compose"]
            or _has_workspace_manifest(root, anc_rel, anc_m)
            or _peek_children_structure(anc_path, anc_m, cache=cache)["is_multi_service_parent"]
        ):
            return has_git_ancestor, True
    return has_git_ancestor, False


def _collect_directory_signals(
    rel: str,
    markers: dict[str, Any],
    child_summary: dict[str, Any],
    *,
    has_workspace_manifest: bool,
    has_git_ancestor: bool,
    services_known: bool,
    service_count: int,
    duplicate_pkg_name: bool,
) -> tuple[list[str], bool, bool]:
    is_root = rel == "."
    has_standalone_root_entry = _has_own_entry(markers) and (
        not is_root
        or (
            child_summary["git_children"] == 0
            and child_summary["project_children"] < 2
        )
    )
    has_own_project_signal = (
        bool(markers["has_git"])
        or bool(markers["has_compose"])
        or has_workspace_manifest
        or _has_own_manifest(markers)
        or bool(child_summary["is_multi_service_parent"])
        or has_standalone_root_entry
    )
    flag_pairs = (
        (is_root, "AUTHORIZED_ROOT"),
        (bool(markers["has_git"]), "GIT_BOUNDARY"),
        (bool(markers["has_compose"]), "HAS_DOCKER_COMPOSE"),
        (has_workspace_manifest, "WORKSPACE_MONOREPO"),
        (bool(child_summary["is_multi_service_parent"]), "MULTI_SERVICE_PROJECT"),
        (has_git_ancestor, "NESTED_INSIDE_GIT_REPO"),
        (_has_auxiliary_segment(rel), "AUXILIARY_PATH_SEGMENT"),
        (duplicate_pkg_name, "DUPLICATE_PACKAGE_NAME"),
        (services_known and service_count == 0, "NO_RUNNABLE_SERVICE"),
    )
    signals = [label for cond, label in flag_pairs if cond]
    is_container = (
        not has_own_project_signal
        and bool(child_summary["has_children"])
        and (
            child_summary["git_children"] >= 1
            or child_summary["project_children"] >= 2
            or is_root
        )
    )
    if is_container:
        signals.append("MULTI_PROJECT_CONTAINER")
    return signals, has_own_project_signal, is_container


def _classify_directory_evidence(
    rel: str,
    markers: dict[str, Any],
    child_summary: dict[str, Any],
    *,
    has_workspace_manifest: bool,
    pinned: set[str],
    has_git_ancestor: bool = False,
    is_internal_service_parent: bool = False,
    services_known: bool = False,
    service_count: int = 0,
    has_pm_or_fw: bool = True,
    duplicate_pkg_name: bool = False,
) -> dict[str, Any]:
    """Single authoritative structural classifier shared across browse, inspect, and batch."""
    is_root = rel == "."
    has_git = bool(markers["has_git"])
    has_children = bool(child_summary["has_children"])
    signals, has_own_project_signal, is_container = _collect_directory_signals(
        rel,
        markers,
        child_summary,
        has_workspace_manifest=has_workspace_manifest,
        has_git_ancestor=has_git_ancestor,
        services_known=services_known,
        service_count=service_count,
        duplicate_pkg_name=duplicate_pkg_name,
    )

    def _result(role: str, classification: str, recommended: bool) -> dict[str, Any]:
        return {
            "is_authorized_root": is_root,
            "directory_role": role,
            "classification": classification,
            "signals": signals,
            "recommended_selected": recommended,
            "has_children": has_children,
        }

    if rel in pinned:
        signals.append("USER_PINNED")
        return _result("PROJECT_ROOT", "APP_PROJECT", True)
    if _has_auxiliary_segment(rel) or duplicate_pkg_name:
        return _result("UNCERTAIN", "AUXILIARY_OR_BACKUP", False)
    if has_git_ancestor and has_git:
        return _result("PROJECT_ROOT", "NESTED_REPO", False)
    if is_container:
        return _result("CONTAINER", "CONTAINER", False)
    if is_internal_service_parent and not has_git:
        signals.append("INTERNAL_SERVICE_DIR")
        return _result("INTERNAL_SERVICE", "UNCERTAIN", False)
    if not has_own_project_signal:
        return _result("UNCERTAIN", "UNCERTAIN", False)
    if services_known and service_count == 0:
        return _result("PROJECT_ROOT", "LIBRARY_OR_CLI", False)
    if services_known and not has_git and not has_pm_or_fw:
        return _result("UNCERTAIN", "UNCERTAIN", False)
    return _result("PROJECT_ROOT", "APP_PROJECT", True)


def browse_directory(
    root: Path,
    relative_path: str = ".",
    excluded_paths: tuple[str, ...] | list[str] = (),
    *,
    pinned_roots: tuple[str, ...] | list[str] = (),
    identity_fn: Callable[[str], dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """List direct child directories under an authorized root with unified classification."""
    deadline = monotonic() + DEADLINE_SECONDS
    excluded = {_norm_rel(p) for p in excluded_paths if p}
    pinned = {_norm_rel(p) for p in pinned_roots if p}
    cache: dict[Path, dict[str, Any]] = {}
    target = jailed(root, relative_path)
    base_rel = _norm_rel(target.relative_to(root).as_posix())
    current = _scan_dir_markers_cached(target, cache)
    current_children = _peek_children_structure(target, current, cache=cache, deadline=deadline)
    curr_git_anc, curr_internal = _ancestor_structure(root, base_rel, cache=cache)
    current_cls = _classify_directory_evidence(
        base_rel,
        current,
        current_children,
        has_workspace_manifest=_has_workspace_manifest(root, base_rel, current),
        pinned=pinned,
        has_git_ancestor=curr_git_anc,
        is_internal_service_parent=curr_internal,
        services_known=False,
    )
    entries: list[dict[str, Any]] = []
    truncated = bool(current_children["truncated"])
    try:
        raw_children = sorted(os.scandir(target), key=lambda e: e.name.casefold())
    except OSError:
        raw_children = []
    parent_is_project_boundary = current["has_git"] or current["has_compose"] or _has_workspace_manifest(
        root, base_rel, current
    ) or current_children["is_multi_service_parent"]
    for entry in raw_children:
        if entry.name.casefold() in SKIP or entry.name == ".git":
            continue
        if len(entries) >= BROWSE_MAX_ENTRIES or monotonic() >= deadline:
            truncated = True
            break
        child = Path(entry.path)
        if _safe_lstat_kind(child) != "dir":
            continue
        child_rel = _norm_rel(child.relative_to(root).as_posix())
        try:
            jailed(root, child_rel)
        except ValueError:
            continue
        markers = _scan_dir_markers_cached(child, cache)
        child_struct = _peek_children_structure(child, markers, cache=cache, deadline=deadline)
        if child_struct["truncated"]:
            truncated = True
        cls = _classify_directory_evidence(
            child_rel,
            markers,
            child_struct,
            has_workspace_manifest=_has_workspace_manifest(root, child_rel, markers),
            pinned=pinned,
            has_git_ancestor=curr_git_anc or current["has_git"],
            is_internal_service_parent=parent_is_project_boundary,
            services_known=False,
        )
        row: dict[str, Any] = {
            "name": entry.name,
            "relative_path": child_rel,
            "has_git": markers["has_git"],
            "has_package_json": "package.json" in markers["files"],
            "has_pyproject": bool({"pyproject.toml", "requirements.txt"} & markers["files"]),
            "has_compose": markers["has_compose"],
            "has_venv": markers["has_venv"],
            "is_excluded": any(_is_under(child_rel, ex) for ex in excluded),
            "has_children": cls["has_children"],
            "is_authorized_root": False,
            "directory_role": cls["directory_role"],
            "classification": cls["classification"],
            "signals": cls["signals"],
            "recommended_selected": cls["recommended_selected"],
        }
        if identity_fn is not None:
            ident = identity_fn(child_rel)
            if ident is not None:
                row["directory_identity"] = ident
        entries.append(row)
    result: dict[str, Any] = {
        "mode": "browse",
        "relative_path": base_rel,
        "truncated": truncated,
        "is_authorized_root": current_cls["is_authorized_root"],
        "directory_role": current_cls["directory_role"],
        "classification": current_cls["classification"],
        "signals": current_cls["signals"],
        "recommended_selected": current_cls["recommended_selected"],
        "has_children": current_cls["has_children"],
        "current_markers": {
            "has_git": current["has_git"],
            "has_package_json": "package.json" in current["files"],
            "has_pyproject": bool({"pyproject.toml", "requirements.txt"} & current["files"]),
            "has_compose": current["has_compose"],
            "has_venv": current["has_venv"],
        },
        "entries": entries,
        "host_environments": detect_host_environments(),
    }
    if identity_fn is not None:
        curr_ident = identity_fn(base_rel)
        if curr_ident is not None:
            result["directory_identity"] = curr_ident
    return result

