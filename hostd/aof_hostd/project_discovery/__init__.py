"""Project-level bounded static discovery, directory browsing, and host env inspection.

Zero repository code execution. Zero third-party dependencies. Never leaks absolute
host paths in returned payloads.
"""


from __future__ import annotations

import hashlib
import json
import shutil as shutil
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from time import monotonic
from typing import Any

from ..discovery import SKIP, jailed
from ..env_matcher import (
    extract_launch_script_hints,
    extract_launch_script_venv_paths,
)
from ..network_addrs import (
    detect_host_network_addresses as detect_host_network_addresses,
)
from ..port_inference import (
    apply_project_port_inference,
    strip_internal_service_keys,
)

from .constants_and_env import (
    _has_auxiliary_segment as _has_auxiliary_segment,
    PROJECT_MAX_DEPTH as PROJECT_MAX_DEPTH,
    AUXILIARY_DIR_TOKENS as AUXILIARY_DIR_TOKENS,
    BROWSE_MAX_ENTRIES as BROWSE_MAX_ENTRIES,
    DEADLINE_SECONDS as DEADLINE_SECONDS,
    DEV_SCRIPT_ORDER as DEV_SCRIPT_ORDER,
    FRONTEND_DEPS as FRONTEND_DEPS,
    INFRA_SERVICES as INFRA_SERVICES,
    INTERNAL_CODE_DIRS as INTERNAL_CODE_DIRS,
    JS_FRAMEWORKS as JS_FRAMEWORKS,
    JS_LOCKS as JS_LOCKS,
    MAX_DIRS as MAX_DIRS,
    MAX_PROJECTS as MAX_PROJECTS,
    NODE_BACKEND_DEPS as NODE_BACKEND_DEPS,
    PER_PROJECT_MAX_FILES as PER_PROJECT_MAX_FILES,
    PYTHON_FRAMEWORKS as PYTHON_FRAMEWORKS,
    PYTHON_INFRA_PACKAGES as PYTHON_INFRA_PACKAGES,
    PYTHON_LOCKS as PYTHON_LOCKS,
    REQ_NAME_RE as REQ_NAME_RE,
    SERVER_SCRIPT_HINTS as SERVER_SCRIPT_HINTS,
    _URL_SCHEME_RE as _URL_SCHEME_RE,
    _VENV_PYTHON_NAME_RE as _VENV_PYTHON_NAME_RE,
    _WIN_DRIVE_PATH_RE as _WIN_DRIVE_PATH_RE,
    _conda_env_names as _conda_env_names,
    _contains_absolute_path as _contains_absolute_path,
    _find_pm_available as _find_pm_available,
    _is_safe_python_exe as _is_safe_python_exe,
    _is_under as _is_under,
    _norm_rel as _norm_rel,
    _read_bounded as _read_bounded,
    _safe_lstat_kind as _safe_lstat_kind,
    _scan_dir_markers as _scan_dir_markers,
    _scan_dir_markers_cached as _scan_dir_markers_cached,
    _token_is_absolute_path as _token_is_absolute_path,
    _venv_python_exists as _venv_python_exists,
    detect_host_environments as detect_host_environments,
)
from .directory_browser import (
    _SHARED_ROOT_FILES as _SHARED_ROOT_FILES,
    _SHARED_ROOT_SUFFIXES as _SHARED_ROOT_SUFFIXES,
    _ancestor_structure as _ancestor_structure,
    _classify_directory_evidence as _classify_directory_evidence,
    _collect_directory_signals as _collect_directory_signals,
    _has_own_entry as _has_own_entry,
    _has_own_manifest as _has_own_manifest,
    _has_shared_root_clue as _has_shared_root_clue,
    _has_workspace_manifest as _has_workspace_manifest,
    _is_multi_python_service_parent as _is_multi_python_service_parent,
    _peek_children_structure as _peek_children_structure,
    browse_directory as browse_directory,
)
from .service_inspectors import (
    _add_infra as _add_infra,
    _apply_declared_python_targets as _apply_declared_python_targets,
    _assigned_fastapi_var as _assigned_fastapi_var,
    _build_python_launch as _build_python_launch,
    _collect_declared_python_targets as _collect_declared_python_targets,
    _detect_js_package_manager as _detect_js_package_manager,
    _entry_imports_top_pkg as _entry_imports_top_pkg,
    _explicit_vite_port as _explicit_vite_port,
    _extract_pyproject_deps as _extract_pyproject_deps,
    _extract_python_deps as _extract_python_deps,
    _func_creates_fastapi as _func_creates_fastapi,
    _infer_js_port as _infer_js_port,
    _inspect_depth2_python_subdirs as _inspect_depth2_python_subdirs,
    _inspect_js_dir as _inspect_js_dir,
    _inspect_python_dir as _inspect_python_dir,
    _inspect_service_subdir as _inspect_service_subdir,
    _is_fastapi_call as _is_fastapi_call,
    _is_python_backend_service as _is_python_backend_service,
    _is_zero_arg_callable as _is_zero_arg_callable,
    _match_service_to_declared as _match_service_to_declared,
    _merge_js_into as _merge_js_into,
    _node_imports_subdir as _node_imports_subdir,
    _parse_compose_services as _parse_compose_services,
    _parse_python_entry as _parse_python_entry,
    _peek_module_main_port as _peek_module_main_port,
    _resolve_python_effective_root as _resolve_python_effective_root,
    _scan_manifests_into as _scan_manifests_into,
    _select_dev_script as _select_dev_script,
    _service_matches_declared_target as _service_matches_declared_target,
)

def _is_fixed_script_port(svc: dict[str, Any]) -> bool:
    lp = svc.get("launch_profile_json") or {}
    return (
        lp.get("kind") == "package_script"
        and _explicit_vite_port(str(lp.get("script_command") or "")) is not None
    )


def _assign_dedup_port(svc: dict[str, Any], used_ports: set[int]) -> None:
    port = int(svc["launch_profile_json"]["port"])
    while port in used_ports and port < 65535:
        port += 1
    if port in used_ports:
        for cand in range(1024, 65536):
            if cand not in used_ports:
                port = cand
                break
    svc["launch_profile_json"]["port"] = port
    used_ports.add(port)


def _port_priority(svc: dict[str, Any]) -> int:
    if svc.get("_port_explicit"):
        return 0
    if svc.get("_port_inferred"):
        return 1
    return 2


def _deduplicate_services(services: list[dict[str, Any]]) -> None:
    used_names: set[str] = set()
    used_ports: set[int] = set()
    # Reserve explicitly fixed script ports first without mutating them (F04).
    for svc in services:
        base_name = svc["name"]
        name = base_name
        idx = 2
        while name in used_names:
            name = f"{base_name}-{idx}"
            idx += 1
        svc["name"] = name
        used_names.add(name)
        if _is_fixed_script_port(svc):
            used_ports.add(int(svc["launch_profile_json"]["port"]))
    # Assign non-fixed ports by confidence priority so fallback defaults never bump explicit ports.
    non_fixed = [svc for svc in services if not _is_fixed_script_port(svc)]
    for svc in sorted(non_fixed, key=_port_priority):
        _assign_dedup_port(svc, used_ports)


def inspect_project(
    root: Path,
    relative_path: str = ".",
    excluded_paths: tuple[str, ...] | list[str] = (),
    *,
    pinned_roots: tuple[str, ...] | list[str] = (),
    identity_fn: Callable[[str], dict[str, Any] | None] | None = None,
    _cache: dict[Path, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Deeply inspect a single folder using the shared structural classifier."""
    excluded = {_norm_rel(p) for p in excluded_paths if p}
    pinned = {_norm_rel(p) for p in pinned_roots if p}
    cache = _cache if _cache is not None else {}
    project_rel = _norm_rel(relative_path)
    folder = jailed(root, project_rel)
    root_markers = _scan_dir_markers_cached(folder, cache)
    child_struct = _peek_children_structure(folder, root_markers, cache=cache)
    has_ws = _has_workspace_manifest(root, project_rel, root_markers)
    has_git_anc, is_internal_parent = _ancestor_structure(root, project_rel, cache=cache)
    pre_cls = _classify_directory_evidence(
        project_rel,
        root_markers,
        child_struct,
        has_workspace_manifest=has_ws,
        pinned=pinned,
        has_git_ancestor=has_git_anc,
        is_internal_service_parent=is_internal_parent,
        services_known=False,
    )
    state: dict[str, Any] = {
        "hashes": {},
        "languages": set(),
        "frameworks": set(),
        "package_managers": set(),
        "external_deps": [],
        "seen_infra": set(),
        "services": [],
        "proxy_ports": [],
        "dir_port_hints": {},
        "compose_app_ports": [],
        "compose_python_targets": [],
        "has_workspaces": has_ws,
        "extra_signals": [],
        "subdir_venvs": [],
    }
    pkg_name: str | None = None
    external_venv_paths: list[Path] = []
    # Do not aggregate unrelated child services when the folder is classified as a container.
    if pre_cls["classification"] != "CONTAINER":
        external_venv_paths = extract_launch_script_venv_paths(
            root, project_rel, root_markers["files"], folder
        )
        _scan_manifests_into(root, project_rel, "", root_markers["files"], state, include_compose=True)
        for lock_name, pm in PYTHON_LOCKS:
            if lock_name in root_markers["files"]:
                state["languages"].add("Python")
                state["package_managers"].add(pm)

        if "package.json" in root_markers["files"]:
            js_info = _inspect_js_dir(root, project_rel, ".", root_markers, state["hashes"])
            _merge_js_into(js_info, state)
            pkg_name = js_info["pkg_name"]

        has_py_deps = bool({"pyproject.toml", "requirements.txt"} & root_markers["files"])
        root_py = _inspect_python_dir(
            root,
            project_rel,
            ".",
            root_markers,
            root_markers,
            state["package_managers"],
            has_py_deps,
            state["hashes"],
            external_venv_paths=external_venv_paths,
        )
        if root_py:
            state["languages"].add("Python")
            state["services"].extend(root_py)

        for dname in sorted(root_markers["dirs"], key=str.casefold):
            if len(state["hashes"]) >= PER_PROJECT_MAX_FILES:
                break
            low = dname.casefold()
            if low in SKIP or low in INTERNAL_CODE_DIRS or low in AUXILIARY_DIR_TOKENS:
                continue
            _inspect_service_subdir(
                root,
                project_rel,
                dname,
                root_markers,
                excluded,
                has_py_deps,
                state,
                external_venv_paths,
            )

    services = state["services"]
    for svc in services:
        for fw in svc.pop("_detected_frameworks", ()):
            state["frameworks"].add(fw)
    _apply_declared_python_targets(
        services,
        extract_launch_script_hints(root, project_rel, root_markers["files"]),
        state,
    )
    apply_project_port_inference(services, state)
    _deduplicate_services(services)
    strip_internal_service_keys(services)
    fe_names = [s["name"] for s in services if s["service_kind"] == "FRONTEND"]
    be_names = [s["name"] for s in services if s["service_kind"] == "BACKEND"]
    proxy_hint = state["proxy_ports"][0] if state["proxy_ports"] else None
    relations = [{"from": fe, "to": be, "proxy_port_hint": proxy_hint} for fe in fe_names for be in be_names]
    python_envs: list[dict[str, Any]] = [
        {"kind": "project_venv", "relative_dir": v}
        for v in (*root_markers["venv_dirs"], *state["subdir_venvs"])
    ]
    for ext_venv in external_venv_paths:
        python_envs.append({"kind": "external_venv", "venv_path": str(ext_venv)})
    if "uv" in state["package_managers"]:
        python_envs.append({"kind": "uv"})

    cls = _classify_directory_evidence(
        project_rel,
        root_markers,
        child_struct,
        has_workspace_manifest=bool(state["has_workspaces"]),
        pinned=pinned,
        has_git_ancestor=has_git_anc,
        is_internal_service_parent=is_internal_parent,
        services_known=True,
        service_count=len(services),
        has_pm_or_fw=bool(state["package_managers"] or state["frameworks"]),
    )

    digest = hashlib.sha256(
        json.dumps(state["hashes"], sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    leaf_name = project_rel.split("/")[-1] if project_rel != "." else root.name
    payload: dict[str, Any] = {
        "relative_path": project_rel,
        "suggested_name": leaf_name or "local-project",
        "pkg_name": pkg_name,
        "discovery_digest": digest,
        "is_authorized_root": cls["is_authorized_root"],
        "directory_role": cls["directory_role"],
        "classification": cls["classification"],
        "signals": list(dict.fromkeys([*cls["signals"], *state["extra_signals"]])),
        "recommended_selected": cls["recommended_selected"],
        "has_children": cls["has_children"],
        "has_git": root_markers["has_git"],
        "has_compose": root_markers["has_compose"],
        "has_env_file": ".env" in root_markers["files"],
        "has_env_example": ".env.example" in root_markers["files"],
        "languages": sorted(state["languages"]),
        "frameworks": sorted(state["frameworks"]),
        "package_managers": sorted(state["package_managers"]),
        "python_envs_detected": python_envs,
        "external_dependencies": state["external_deps"],
        "service_relations": relations,
        "services": services,
        "evidence_paths": sorted(state["hashes"]),
    }
    if identity_fn is not None:
        ident = identity_fn(project_rel)
        if ident is not None:
            payload["directory_identity"] = ident
    return payload


def _is_multi_service_parent(rel: str, markers: dict[str, Any], folder: Path) -> bool:
    del rel
    return bool(_peek_children_structure(folder, markers)["is_multi_service_parent"])


def _classify_projects(
    projects: list[dict[str, Any]],
    pinned: set[str],
) -> None:
    """Refine batch-discovered projects with cross-project signals (duplicate pkg / git clusters)."""
    git_roots = [p["relative_path"] for p in projects if p["has_git"]]
    parent_git_counts: dict[str, int] = {}
    for g in git_roots:
        parent = PurePosixPath(g).parent.as_posix()
        parent_git_counts[parent] = parent_git_counts.get(parent, 0) + 1
    active_pkg_names = {
        p["pkg_name"]
        for p in projects
        if p["has_git"] and p.get("pkg_name") and not _has_auxiliary_segment(p["relative_path"])
    }
    for proj in projects:
        rel = proj["relative_path"]
        parent = PurePosixPath(rel).parent.as_posix()
        signals = list(proj.get("signals") or [])
        is_nested_in_git = any(
            g != rel and _is_under(rel, g) for g in git_roots
        )
        in_repo_cluster = proj["has_git"] and parent_git_counts.get(parent, 0) >= 3 and not proj["services"]
        if is_nested_in_git and "NESTED_INSIDE_GIT_REPO" not in signals:
            signals.append("NESTED_INSIDE_GIT_REPO")
        if in_repo_cluster and "MULTI_REPO_CLUSTER" not in signals:
            signals.append("MULTI_REPO_CLUSTER")
        is_dup_pkg = bool(
            not proj["has_git"]
            and proj.get("pkg_name")
            and proj["pkg_name"] in active_pkg_names
        )
        if is_dup_pkg and "DUPLICATE_PACKAGE_NAME" not in signals:
            signals.append("DUPLICATE_PACKAGE_NAME")

        if rel in pinned:
            classification = "APP_PROJECT"
            directory_role = "PROJECT_ROOT"
            if "USER_PINNED" not in signals:
                signals.append("USER_PINNED")
        elif _has_auxiliary_segment(rel) or is_dup_pkg:
            classification = "AUXILIARY_OR_BACKUP"
            directory_role = "UNCERTAIN"
        elif is_nested_in_git or in_repo_cluster:
            classification = "NESTED_REPO"
            directory_role = "PROJECT_ROOT"
        elif not proj["services"]:
            classification = "LIBRARY_OR_CLI"
            directory_role = proj.get("directory_role", "PROJECT_ROOT")
        elif not proj["has_git"] and not proj["package_managers"] and not proj["frameworks"]:
            classification = "UNCERTAIN"
            directory_role = proj.get("directory_role", "UNCERTAIN")
        else:
            classification = "APP_PROJECT"
            directory_role = "PROJECT_ROOT"

        proj["directory_role"] = directory_role
        proj["classification"] = classification
        proj["signals"] = signals
        proj["recommended_selected"] = classification == "APP_PROJECT"


def _is_project_root_candidate(
    rel: str,
    folder: Path,
    markers: dict[str, Any],
    enclosing: str | None,
    pinned: set[str],
    *,
    root: Path | None = None,
    cache: dict[Path, dict[str, Any]] | None = None,
) -> bool:
    if rel in pinned or markers["has_git"]:
        return True
    if enclosing is not None:
        return False
    has_manifest = _has_own_manifest(markers)
    has_entry = _has_own_entry(markers)
    has_ws = _has_workspace_manifest(root, rel, markers) if root is not None else (
        "pnpm-workspace.yaml" in markers["files"]
    )
    child_summary = _peek_children_structure(folder, markers, cache=cache)
    has_standalone_entry = has_entry and (
        rel != "."
        or (
            child_summary["git_children"] == 0
            and child_summary["project_children"] < 2
        )
    )
    return (
        markers["has_compose"]
        or has_ws
        or has_manifest
        or child_summary["is_multi_service_parent"]
        or has_standalone_entry
    )


def _enqueue_children(
    root: Path,
    rel: str,
    markers: dict[str, Any],
    depth: int,
    enclosing: str | None,
    excluded: set[str],
    queue: list[tuple[Path, int, str | None]],
) -> None:
    for dname in sorted(markers["dirs"], key=str.casefold):
        low = dname.casefold()
        if low in SKIP or (enclosing is not None and low in INTERNAL_CODE_DIRS):
            continue
        child_rel = dname if rel == "." else f"{rel}/{dname}"
        if any(_is_under(child_rel, ex) for ex in excluded):
            continue
        try:
            queue.append((jailed(root, child_rel), depth + 1, enclosing))
        except ValueError:
            continue


def _collect_project_roots(
    root: Path,
    initial: Path,
    max_depth: int,
    deadline: float,
    excluded: set[str],
    pinned: set[str],
    cache: dict[Path, dict[str, Any]],
) -> tuple[list[str], bool]:
    queue: list[tuple[Path, int, str | None]] = [(initial, 0, None)]
    project_roots: list[str] = []
    seen_roots: set[str] = set()
    dir_count = 0
    truncated = False
    while queue:
        folder, depth, enclosing = queue.pop(0)
        if monotonic() >= deadline or dir_count >= MAX_DIRS or len(project_roots) >= MAX_PROJECTS:
            truncated = True
            break
        rel = _norm_rel(folder.relative_to(root).as_posix())
        if any(_is_under(rel, ex) for ex in excluded):
            continue
        dir_count += 1
        try:
            jailed(root, rel)
        except ValueError:
            continue
        markers = _scan_dir_markers_cached(folder, cache)
        next_enclosing = enclosing
        if (
            _is_project_root_candidate(
                rel, folder, markers, enclosing, pinned, root=root, cache=cache
            )
            and rel not in seen_roots
        ):
            seen_roots.add(rel)
            project_roots.append(rel)
            next_enclosing = rel
        if depth >= max_depth:
            truncated = truncated or any(d.casefold() not in SKIP for d in markers["dirs"])
            continue
        _enqueue_children(root, rel, markers, depth, next_enclosing, excluded, queue)
    return project_roots, truncated


def discover_projects(
    root: Path,
    max_depth: int = 5,
    relative_path: str = ".",
    *,
    excluded_paths: tuple[str, ...] | list[str] = (),
    pinned_roots: tuple[str, ...] | list[str] = (),
    identity_fn: Callable[[str], dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Two-phase bounded project-root-first static discovery."""
    if type(max_depth) is not int or not 1 <= max_depth <= PROJECT_MAX_DEPTH:
        raise ValueError("INVALID_DEPTH")
    deadline = monotonic() + DEADLINE_SECONDS
    excluded = {_norm_rel(p) for p in excluded_paths if p}
    pinned = {_norm_rel(p) for p in pinned_roots if p}
    cache: dict[Path, dict[str, Any]] = {}
    initial = jailed(root, relative_path)
    project_roots, truncated = _collect_project_roots(
        root, initial, max_depth, deadline, excluded, pinned, cache
    )
    projects: list[dict[str, Any]] = []
    for proj_rel in sorted(project_roots):
        if monotonic() >= deadline:
            truncated = True
            break
        try:
            projects.append(
                inspect_project(
                    root,
                    proj_rel,
                    excluded_paths=tuple(excluded),
                    pinned_roots=tuple(pinned),
                    identity_fn=identity_fn,
                    _cache=cache,
                )
            )
        except (ValueError, OSError):
            continue
    _classify_projects(projects, pinned)
    for proj in projects:
        proj.pop("pkg_name", None)
    digest = hashlib.sha256(
        json.dumps(
            {p["relative_path"]: p["discovery_digest"] for p in projects},
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    candidates = [
        {
            "relative_path": p["relative_path"],
            "services": p["services"],
            "evidence_paths": p["evidence_paths"],
            "languages": p["languages"],
            "frameworks": p["frameworks"],
        }
        for p in projects
    ]
    return {
        "mode": "projects",
        "discovery_digest": digest,
        "truncated": truncated,
        "projects": projects,
        "candidates": candidates,
        "host_environments": detect_host_environments(),
    }
