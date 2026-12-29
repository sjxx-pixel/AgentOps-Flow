"""Project-level bounded static discovery, directory browsing, and host env inspection.

Zero repository code execution. Zero third-party dependencies. Never leaks absolute
host paths in returned payloads.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import shutil
import stat
import tomllib
from collections.abc import Callable
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath
from time import monotonic
from typing import Any

from .compose_deps import extract_compose_infra_hints
from .dep_catalog import (
    JS_INFRA_PACKAGES,
    PYTHON_INFRA_PACKAGES as CATALOG_PYTHON_INFRA_PACKAGES,
)
from .discovery import MAX_FILE_BYTES, NODE, PYTHON, SKIP, jailed
from .env_matcher import (
    collect_entry_core_requirements,
    collect_project_python_requirements,
    extract_launch_script_hints,
    extract_launch_script_venv_paths,
    match_python_environment,
)
from .network_addrs import detect_host_network_addresses
from .port_inference import (
    apply_project_port_inference,
    extract_compose_app_ports,
    extract_compose_python_targets,
    extract_js_config_ports,
    extract_node_entry_port,
    extract_python_entry_port,
    extract_script_soft_port,
    scan_dir_port_hints,
    strip_internal_service_keys,
)

PROJECT_MAX_DEPTH = 6
MAX_DIRS = 2000
MAX_PROJECTS = 48
PER_PROJECT_MAX_FILES = 24
BROWSE_MAX_ENTRIES = 200
DEADLINE_SECONDS = 10.0

_WIN_DRIVE_PATH_RE = re.compile(r"^[A-Za-z]:[\\/]")
_URL_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")


def _token_is_absolute_path(value: str) -> bool:
    """Detect Windows drive, UNC, or multi-segment POSIX absolute path structurally."""
    cleaned = value.strip().strip("'\"`")
    if not cleaned or _URL_SCHEME_RE.match(cleaned):
        return False
    if _WIN_DRIVE_PATH_RE.match(cleaned) or cleaned.startswith("\\\\"):
        return True
    if cleaned.startswith("/") and not cleaned.startswith("//"):
        return "/" in cleaned[1:]
    return False


def _contains_absolute_path(cmd: str) -> bool:
    """Return True when a package script embeds a host absolute filesystem path."""
    for raw_tok in re.split(r"[\s|&;]+", cmd):
        tok = raw_tok.strip("'\"`")
        if not tok:
            continue
        if _token_is_absolute_path(tok):
            return True
        if "=" in tok:
            _, rhs = tok.split("=", 1)
            if _token_is_absolute_path(rhs):
                return True
    return False

INTERNAL_CODE_DIRS = frozenset(
    {
        "mock",
        "mocks",
        "test",
        "tests",
        "__tests__",
        "spec",
        "specs",
        "lib",
        "libs",
        "docs",
        "doc",
        "scripts",
        "script",
        "fixtures",
        "static",
        "public",
        "assets",
        "deploy",
        "migrations",
        "alembic",
    }
)
AUXILIARY_DIR_TOKENS = frozenset({"tmp", "temp", "backup", "backups", "bak", "old", "archive"})
FRONTEND_DEPS = frozenset(
    {
        "vue",
        "react",
        "vite",
        "next",
        "nuxt",
        "@vue/cli-service",
        "svelte",
        "@sveltejs/kit",
        "astro",
        "react-scripts",
        "angular",
        "@angular/core",
    }
)
NODE_BACKEND_DEPS = frozenset(
    {"express", "fastify", "koa", "hono", "@nestjs/core", "socket.io"}
)
JS_LOCKS = (
    ("pnpm-lock.yaml", "pnpm"),
    ("yarn.lock", "yarn"),
    ("package-lock.json", "npm"),
)
PYTHON_LOCKS = (
    ("uv.lock", "uv"),
    ("poetry.lock", "poetry"),
    ("Pipfile", "pip"),
)
INFRA_SERVICES = frozenset(
    {
        "mysql",
        "mariadb",
        "postgres",
        "postgresql",
        "db",
        "database",
        "redis",
        "mongo",
        "mongodb",
        "milvus",
        "etcd",
        "minio",
        "rabbitmq",
        "kafka",
        "elasticsearch",
        "opensearch",
        "qdrant",
        "weaviate",
        "chromadb",
        "clickhouse",
        "neo4j",
    }
)
PYTHON_INFRA_PACKAGES = dict(CATALOG_PYTHON_INFRA_PACKAGES)
PYTHON_FRAMEWORKS = {
    "fastapi": "FastAPI",
    "flask": "Flask",
    "django": "Django",
    "starlette": "Starlette",
    "streamlit": "Streamlit",
    "gradio": "Gradio",
    "langchain": "LangChain",
    "langchain-core": "LangChain",
    "langgraph": "LangGraph",
    "llama-index": "LlamaIndex",
    "mcp": "MCP",
    "fastmcp": "MCP",
}
JS_FRAMEWORKS = {
    "vue": "Vue",
    "vite": "Vite",
    "react": "React",
    "next": "Next.js",
    "nuxt": "Nuxt",
    "@vue/cli-service": "Vue CLI",
    "express": "Express",
    "fastify": "Fastify",
    "svelte": "Svelte",
    "astro": "Astro",
}
REQ_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*")
DEV_SCRIPT_ORDER = ("dev", "serve", "start")
SERVER_SCRIPT_HINTS = (
    "vite",
    "next",
    "nuxt",
    "vue-cli-service",
    "react-scripts",
    "astro",
    "svelte",
    "webpack",
    "nodemon",
    "tsx",
    "ts-node",
    "node ",
    "serve",
)


def _norm_rel(path: str) -> str:
    cleaned = PurePosixPath(path).as_posix()
    return "." if cleaned in ("", ".") else cleaned.strip("/")


def _is_under(path: str, prefix: str) -> bool:
    if prefix == ".":
        return True
    return path == prefix or path.startswith(prefix + "/")


def _safe_lstat_kind(path: Path) -> str | None:
    try:
        info = os.lstat(path)
    except OSError:
        return None
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x0400:
        return None
    if stat.S_ISDIR(info.st_mode):
        return "dir"
    if stat.S_ISREG(info.st_mode):
        return "file"
    return None


def _read_bounded(root: Path, relative: str) -> bytes | None:
    try:
        target = jailed(root, relative, False)
        if os.lstat(target).st_size > MAX_FILE_BYTES:
            return None
        with target.open("rb") as stream:
            return stream.read(MAX_FILE_BYTES)
    except (ValueError, OSError):
        return None


def _conda_env_names() -> list[str]:
    from .process import _iter_conda_env_candidates

    names: set[str] = set()
    py_rel = Path("python.exe") if os.name == "nt" else Path("bin/python")
    direct_envs, roots = _iter_conda_env_candidates()
    for cand in direct_envs:
        if (
            cand.name
            and not cand.name.startswith(".")
            and cand.parent.name.lower() == "envs"
            and _safe_lstat_kind(cand) == "dir"
            and _safe_lstat_kind(cand / py_rel) == "file"
        ):
            names.add(cand.name)
    for envs_dir in set(roots):
        if _safe_lstat_kind(envs_dir) != "dir":
            continue
        try:
            with os.scandir(envs_dir) as entries:
                for entry in entries:
                    if not entry.name or entry.name.startswith("."):
                        continue
                    candidate = Path(entry.path)
                    if _safe_lstat_kind(candidate) == "dir" and _safe_lstat_kind(
                        candidate / py_rel
                    ) == "file":
                        names.add(entry.name)
        except OSError:
            continue
    return sorted(names)


def _find_pm_available() -> list[str]:
    available: list[str] = []
    node_exe = shutil.which("node.exe" if os.name == "nt" else "node")
    if node_exe:
        npm_cli = Path(node_exe).resolve().parent / "node_modules" / "npm" / "bin" / "npm-cli.js"
        if npm_cli.is_file() or shutil.which("npm"):
            available.append("npm")
    elif shutil.which("npm"):
        available.append("npm")
    for pm in ("pnpm", "yarn"):
        if shutil.which(pm):
            available.append(pm)
        elif pm == "pnpm" and os.name == "nt":
            for env_key, rel in (("PNPM_HOME", "pnpm.exe"), ("LOCALAPPDATA", "pnpm/pnpm.exe")):
                base = os.environ.get(env_key)
                if base and _safe_lstat_kind(Path(base) / rel) == "file":
                    available.append(pm)
                    break
    return available


def detect_host_environments() -> dict[str, Any]:
    """Return host toolchain availability using opaque names only (zero host paths)."""
    return {
        "conda_envs": _conda_env_names(),
        "has_uv": bool(shutil.which("uv")),
        "has_node": bool(shutil.which("node.exe" if os.name == "nt" else "node")),
        "package_managers": _find_pm_available(),
        "network_addresses": detect_host_network_addresses(),
    }


def _scan_dir_markers(folder: Path) -> dict[str, Any]:
    names: set[str] = set()
    dir_names: set[str] = set()
    has_git = False
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                kind = _safe_lstat_kind(Path(entry.path))
                if not kind:
                    continue
                if entry.name == ".git":
                    has_git = True
                    continue
                if kind == "dir":
                    dir_names.add(entry.name)
                else:
                    names.add(entry.name)
    except OSError:
        return {
            "files": set(),
            "dirs": set(),
            "has_git": False,
            "has_compose": False,
            "has_venv": False,
            "venv_dirs": [],
        }
    has_compose = any(
        fnmatchcase(n.lower(), pat) for n in names for pat in ("docker-compose*.y*ml", "compose*.y*ml")
    )
    venv_dirs = [d for d in (".venv", "venv") if d in dir_names and _venv_python_exists(folder / d)]
    return {
        "files": names,
        "dirs": dir_names,
        "has_git": has_git,
        "has_compose": has_compose,
        "has_venv": bool(venv_dirs),
        "venv_dirs": venv_dirs,
    }


_VENV_PYTHON_NAME_RE = re.compile(
    r"^python(?:\d+(?:\.\d+)*)?(?:\.exe)?$", re.IGNORECASE
)


def _is_safe_python_exe(exe_path: Path) -> bool:
    try:
        info = os.lstat(exe_path)
    except OSError:
        return False
    if stat.S_ISLNK(info.st_mode):
        try:
            target = Path(os.path.realpath(exe_path, strict=True))
            tinfo = os.stat(target)
        except OSError:
            return False
        return stat.S_ISREG(tinfo.st_mode) and bool(
            _VENV_PYTHON_NAME_RE.fullmatch(target.name)
        )
    if getattr(info, "st_file_attributes", 0) & 0x0400:
        return False
    return stat.S_ISREG(info.st_mode)


def _venv_python_exists(venv_path: Path) -> bool:
    bin_dir = venv_path / ("Scripts" if os.name == "nt" else "bin")
    if _safe_lstat_kind(bin_dir) == "dir":
        exe_path = bin_dir / ("python.exe" if os.name == "nt" else "python")
        if _is_safe_python_exe(exe_path):
            return True
    # Windows Conda-in-prefix `.venv` places `python.exe` at the environment root.
    if os.name == "nt":
        return _is_safe_python_exe(venv_path / "python.exe")
    return False


def _scan_dir_markers_cached(
    folder: Path, cache: dict[Path, dict[str, Any]] | None
) -> dict[str, Any]:
    if cache is not None and folder in cache:
        return cache[folder]
    markers = _scan_dir_markers(folder)
    if cache is not None:
        cache[folder] = markers
    return markers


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


def _is_zero_arg_callable(fn: ast.FunctionDef) -> bool:
    args = fn.args
    if len(args.posonlyargs) + len(args.args) > len(args.defaults):
        return False
    return all(default is not None for default in args.kw_defaults)


def _node_imports_subdir(node: ast.stmt, subdir: str | None) -> bool:
    if not subdir:
        return False
    dotted = subdir.replace("/", ".")
    top = subdir.split("/", 1)[0]
    prefixes = {dotted, top}
    if isinstance(node, ast.ImportFrom):
        if node.level > 0:
            return True
        return bool(
            node.module
            and any(node.module == p or node.module.startswith(p + ".") for p in prefixes)
        )
    if isinstance(node, ast.Import):
        return any(
            alias.name == p or alias.name.startswith(p + ".")
            for alias in node.names
            for p in prefixes
        )
    return False


def _entry_imports_top_pkg(raw: bytes, top_pkg: str) -> bool:
    try:
        tree = ast.parse(raw.decode("utf-8-sig", errors="replace"))
    except (SyntaxError, RecursionError, ValueError):
        return False
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            if node.module == top_pkg or node.module.startswith(top_pkg + "."):
                return True
        elif isinstance(node, ast.Import):
            if any(
                alias.name == top_pkg or alias.name.startswith(top_pkg + ".")
                for alias in node.names
            ):
                return True
    return False


def _parse_python_entry(raw: bytes, subdir: str | None) -> dict[str, Any]:
    """Statically inspect a Python entrypoint with stdlib AST (zero execution)."""
    text = raw.decode("utf-8-sig", errors="replace")
    has_health_route = '"/health"' in text or "'/health'" in text
    try:
        tree = ast.parse(text)
    except (SyntaxError, RecursionError, ValueError):
        return {
            "kind": "script",
            "app_var": None,
            "imports_subdir": False,
            "port": extract_python_entry_port(text, None),
            "has_health_route": has_health_route,
        }
    fastapi_vars: list[str] = []
    factory_funcs: set[str] = set()
    zero_arg_factories: list[str] = []
    imports_subdir = False
    for node in tree.body:
        if _node_imports_subdir(node, subdir):
            imports_subdir = True
        elif isinstance(node, ast.FunctionDef) and _func_creates_fastapi(node):
            factory_funcs.add(node.name)
            if _is_zero_arg_callable(node):
                zero_arg_factories.append(node.name)
        elif isinstance(node, ast.Assign):
            var = _assigned_fastapi_var(node, factory_funcs)
            if var:
                fastapi_vars.append(var)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value:
            if _is_fastapi_call(node.value) or (
                isinstance(node.value, ast.Call)
                and isinstance(node.value.func, ast.Name)
                and node.value.func.id in factory_funcs
            ):
                fastapi_vars.append(node.target.id)
    port = extract_python_entry_port(text, tree)
    if fastapi_vars:
        return {
            "kind": "uvicorn",
            "app_var": fastapi_vars[-1],
            "imports_subdir": imports_subdir,
            "port": port,
            "has_health_route": has_health_route,
        }
    if zero_arg_factories:
        return {
            "kind": "uvicorn_factory",
            "app_var": zero_arg_factories[-1],
            "imports_subdir": imports_subdir,
            "port": port,
            "has_health_route": has_health_route,
        }
    return {
        "kind": "script",
        "app_var": None,
        "imports_subdir": imports_subdir,
        "port": port,
        "has_health_route": has_health_route,
    }


def _is_fastapi_call(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if isinstance(func, ast.Name) and func.id == "FastAPI":
        return True
    return isinstance(func, ast.Attribute) and func.attr == "FastAPI"


def _func_creates_fastapi(fn: ast.FunctionDef) -> bool:
    for child in ast.walk(fn):
        if _is_fastapi_call(child):
            return True
    return False


def _assigned_fastapi_var(node: ast.Assign, factories: set[str]) -> str | None:
    if len(node.targets) != 1 or not isinstance(node.targets[0], ast.Name):
        return None
    if _is_fastapi_call(node.value):
        return node.targets[0].id
    if isinstance(node.value, ast.Call):
        func = node.value.func
        if isinstance(func, ast.Name) and func.id in factories:
            return node.targets[0].id
    return None


def _parse_compose_services(text: str) -> list[dict[str, Any]]:
    """Classify Compose services using 4-layer structural evidence (zero substring false positives)."""
    return extract_compose_infra_hints(text)


def _extract_pyproject_deps(text: str) -> tuple[set[str], set[str]]:
    pkg_names: set[str] = set()
    managers: set[str] = set()
    try:
        doc = tomllib.loads(text)
    except ValueError:
        return pkg_names, managers
    tool = doc.get("tool") if isinstance(doc.get("tool"), dict) else {}
    if "uv" in tool:
        managers.add("uv")
    if "poetry" in tool:
        managers.add("poetry")
    proj = doc.get("project") if isinstance(doc.get("project"), dict) else {}
    dep_lists: list[Any] = []
    if isinstance(proj.get("dependencies"), list):
        dep_lists.append(proj["dependencies"])
    opt = proj.get("optional-dependencies")
    if isinstance(opt, dict):
        dep_lists.extend(val for val in opt.values() if isinstance(val, list))
    for items in dep_lists:
        for item in items:
            if isinstance(item, str) and (m := REQ_NAME_RE.match(item.strip())):
                pkg_names.add(re.sub(r"[-_.]+", "-", m.group(0)).lower())
    if proj and not managers:
        managers.add("pip")
    return pkg_names, managers


def _extract_python_deps(filename: str, raw: bytes) -> tuple[set[str], set[str], set[str]]:
    """Return (frameworks, infra_deps, package_managers) from pyproject/requirements."""
    frameworks: set[str] = set()
    infra: set[str] = set()
    text = raw.decode("utf-8-sig", errors="replace")
    if filename == "pyproject.toml":
        pkg_names, managers = _extract_pyproject_deps(text)
    else:
        managers = {"pip"}
        pkg_names = {
            re.sub(r"[-_.]+", "-", m.group(0)).lower()
            for line in text.splitlines()
            if (clean := line.split("#", 1)[0].strip())
            if (m := REQ_NAME_RE.match(clean))
        }
    for pkg in pkg_names:
        if pkg in PYTHON_FRAMEWORKS:
            frameworks.add(PYTHON_FRAMEWORKS[pkg])
        if pkg in PYTHON_INFRA_PACKAGES:
            infra.add(PYTHON_INFRA_PACKAGES[pkg])
    return frameworks, infra, managers


def _detect_js_package_manager(files: set[str], doc: dict[str, Any]) -> str:
    for lock_name, pm in JS_LOCKS:
        if lock_name in files:
            return pm
    raw_pm = doc.get("packageManager")
    if isinstance(raw_pm, str):
        prefix = raw_pm.partition("@")[0].strip().lower()
        if prefix in {"npm", "pnpm", "yarn"}:
            return prefix
    return "npm"


def _select_dev_script(scripts: dict[str, Any], deps: set[str]) -> tuple[str, str] | None:
    for key in DEV_SCRIPT_ORDER:
        val = scripts.get(key)
        if not isinstance(val, str) or not val.strip():
            continue
        cmd = val.strip()
        if key in ("dev", "serve"):
            return key, cmd
        low = cmd.lower()
        if any(h in low for h in SERVER_SCRIPT_HINTS) or bool(deps & (FRONTEND_DEPS | NODE_BACKEND_DEPS)):
            return key, cmd
    return None


def _explicit_vite_port(script_cmd: str) -> int | None:
    if re.search(r"[&|;<>`]", script_cmd):
        return None
    tokens = script_cmd.strip().split()
    if not tokens:
        return None
    if tokens[0] == "vite":
        start = 1
    elif len(tokens) >= 2 and (
        (tokens[0] == "vue-cli-service" and tokens[1] == "serve")
        or (tokens[0] == "next" and tokens[1] == "dev")
    ):
        start = 2
    else:
        return None
    for idx, tok in enumerate(tokens[start:], start=start):
        val: str | None = None
        if tok in ("--port", "-p") and idx + 1 < len(tokens):
            val = tokens[idx + 1]
        elif tok.startswith("--port="):
            val = tok.split("=", 1)[1]
        elif tok.startswith("-p="):
            val = tok.split("=", 1)[1]
        if val is not None:
            cleaned = val.strip("'\"")
            if cleaned.isdecimal():
                num = int(cleaned)
                if 1 <= num <= 65535:
                    return num
    return None


def _infer_js_port(script_cmd: str, deps: set[str], config_port: int | None) -> tuple[int, bool]:
    explicit = _explicit_vite_port(script_cmd)
    if explicit is not None:
        return explicit, True
    soft = extract_script_soft_port(script_cmd)
    if soft is not None:
        return soft, True
    if config_port is not None:
        return config_port, True
    low = script_cmd.lower()
    if "vite" in low or "vite" in deps:
        return 5173, False
    if "vue-cli-service" in low or "@vue/cli-service" in deps:
        return 8080, False
    if "astro" in low:
        return 4321, False
    return 3000, False


def _inspect_js_dir(
    root: Path,
    project_rel: str,
    sub_rel: str,
    markers: dict[str, Any],
    hashes: dict[str, str],
) -> dict[str, Any]:
    dir_rel = project_rel if sub_rel == "." else (sub_rel if project_rel == "." else f"{project_rel}/{sub_rel}")
    pkg_rel = "package.json" if dir_rel == "." else f"{dir_rel}/package.json"
    raw = _read_bounded(root, pkg_rel)
    if not raw:
        return {"services": [], "languages": set(), "frameworks": set(), "package_managers": set(), "proxy_ports": [], "pkg_name": None, "has_workspaces": False}
    hashes[pkg_rel] = hashlib.sha256(raw).hexdigest()
    try:
        doc = json.loads(raw.decode("utf-8-sig", errors="replace"))
    except ValueError:
        return {"services": [], "languages": set(), "frameworks": set(), "package_managers": set(), "proxy_ports": [], "pkg_name": None, "has_workspaces": False}
    if not isinstance(doc, dict):
        return {"services": [], "languages": set(), "frameworks": set(), "package_managers": set(), "proxy_ports": [], "pkg_name": None, "has_workspaces": False}
    deps = set()
    for section in ("dependencies", "devDependencies", "peerDependencies"):
        sec = doc.get(section)
        if isinstance(sec, dict):
            deps.update(str(k) for k in sec)
    langs = {"TypeScript"} if "typescript" in deps else {"JavaScript"}
    fws = {JS_FRAMEWORKS[d] for d in deps if d in JS_FRAMEWORKS}
    js_infra = {
        JS_INFRA_PACKAGES[d.lower()]
        for d in deps
        if d.lower() in JS_INFRA_PACKAGES
    }
    pm = _detect_js_package_manager(markers["files"], doc)
    scripts = doc.get("scripts") if isinstance(doc.get("scripts"), dict) else {}
    chosen = _select_dev_script(scripts, deps)
    config_port, proxy_ports = extract_js_config_ports(
        lambda rel: _read_bounded(root, rel), dir_rel, markers["files"], doc
    )
    services: list[dict[str, Any]] = []
    extra_signals: list[str] = []
    if chosen:
        script_name, script_cmd = chosen
        if _contains_absolute_path(script_cmd):
            extra_signals.append("SCRIPT_CONTAINS_HOST_PATH")
        else:
            is_fe = bool(deps & FRONTEND_DEPS) or any(
                k in script_cmd.lower() for k in ("vite", "vue-cli-service", "next", "nuxt", "react-scripts", "astro")
            )
            is_be = bool(deps & NODE_BACKEND_DEPS)
            kind = "FULLSTACK" if (is_fe and is_be) else ("FRONTEND" if is_fe else "BACKEND")
            port, port_explicit = _infer_js_port(script_cmd, deps, config_port)
            base = sub_rel.replace("/", "-")
            role = kind.lower()
            svc_name = (
                ("frontend" if kind == "FRONTEND" else "web")
                if sub_rel == "."
                else (base if base.casefold() == role or base.casefold().endswith("-" + role) else f"{base}-{role}")
            )
            services.append(
                {
                    "name": svc_name,
                    "service_kind": kind,
                    "relative_root": sub_rel,
                    "launch_profile_json": {
                        "kind": "package_script",
                        "executable": pm,
                        "script_name": script_name,
                        "script_command": script_cmd,
                        "script_sha256": hashlib.sha256(script_cmd.strip().encode("utf-8")).hexdigest(),
                        "port": port,
                        "shell": False,
                    },
                    "health_probe_json": {"kind": "TCP", "interval_seconds": 5, "timeout_seconds": 2},
                    "has_node_modules": "node_modules" in markers["dirs"],
                    "_port_explicit": port_explicit,
                    "_source_dir": sub_rel,
                }
            )
    else:
        entry = next((n for n in NODE if n in markers["files"]), None)
        if entry:
            entry_rel = entry if dir_rel == "." else f"{dir_rel}/{entry}"
            entry_raw = _read_bounded(root, entry_rel)
            entry_port = (
                extract_node_entry_port(entry_raw.decode("utf-8-sig", errors="replace"))
                if entry_raw
                else None
            )
            is_node_be = bool(deps & NODE_BACKEND_DEPS) and not bool(deps & FRONTEND_DEPS)
            services.append(
                {
                    "name": f"{sub_rel.replace('/', '-')}-node" if sub_rel != "." else "node",
                    "service_kind": "BACKEND" if is_node_be else "FRONTEND",
                    "relative_root": sub_rel,
                    "launch_profile_json": {
                        "executable": "node",
                        "args": [entry],
                        "port": entry_port or 3000,
                        "shell": False,
                    },
                    "health_probe_json": {"kind": "TCP", "interval_seconds": 5, "timeout_seconds": 2},
                    "_port_explicit": entry_port is not None,
                    "_source_dir": sub_rel,
                }
            )
    return {
        "services": services,
        "languages": langs,
        "frameworks": fws,
        "infra": js_infra,
        "source_label": "package.json" if sub_rel == "." else f"{sub_rel}/package.json",
        "package_managers": {pm},
        "proxy_ports": proxy_ports,
        "pkg_name": doc.get("name") if isinstance(doc.get("name"), str) else None,
        "has_workspaces": bool(doc.get("workspaces")) or "pnpm-workspace.yaml" in markers["files"],
        "extra_signals": extra_signals,
    }


def _peek_module_main_port(
    root: Path, dir_rel: str, files: set[str], hashes: dict[str, str]
) -> tuple[int | None, bool]:
    """Read sibling `__main__.py` (bounded) to extract CLI port default and server hint."""
    if "__main__.py" not in files:
        return None, False
    mrel = "__main__.py" if dir_rel == "." else f"{dir_rel}/__main__.py"
    raw = _read_bounded(root, mrel)
    if raw is None:
        return None, False
    hashes[mrel] = hashlib.sha256(raw).hexdigest()
    text = raw.decode("utf-8-sig", errors="replace")
    try:
        tree: ast.AST | None = ast.parse(text)
    except (SyntaxError, RecursionError, ValueError):
        tree = None
    port = extract_python_entry_port(text, tree)
    low = text.lower()
    is_server = any(
        tok in low for tok in ("uvicorn", "fastapi", "flask", "starlette", "aiohttp", "tornado", "serve(", ".run(")
    )
    return port, is_server


def _build_python_launch(
    parsed: dict[str, Any],
    script: str,
    sub_rel: str,
    effective_root: str,
) -> tuple[list[str], dict[str, Any]]:
    tcp_probe = {"kind": "TCP", "interval_seconds": 5, "timeout_seconds": 2}
    http_probe = {"kind": "HTTP", "path": "/health", "interval_seconds": 5, "timeout_seconds": 2}
    if effective_root == ".":
        rel_from_cwd = sub_rel
    elif sub_rel == effective_root:
        rel_from_cwd = "."
    elif sub_rel.startswith(effective_root + "/"):
        rel_from_cwd = sub_rel[len(effective_root) + 1 :]
    else:
        rel_from_cwd = "."
    if parsed["kind"] in ("uvicorn", "uvicorn_factory") and parsed["app_var"]:
        mod_base = (
            f"{rel_from_cwd.replace('/', '.')}.{script[:-3]}"
            if rel_from_cwd != "."
            else script[:-3]
        )
        args = ["-m", "uvicorn", f"{mod_base}:{parsed['app_var']}"]
        if parsed["kind"] == "uvicorn_factory":
            args.append("--factory")
        return args, (http_probe if parsed.get("has_health_route") else tcp_probe)
    if parsed["kind"] == "module":
        mod_target = rel_from_cwd.replace("/", ".") if rel_from_cwd != "." else sub_rel.replace("/", ".")
        return ["-m", mod_target], tcp_probe
    script_arg = f"{rel_from_cwd}/{script}" if rel_from_cwd != "." else script
    return [script_arg], tcp_probe


def _is_python_backend_service(svc: dict[str, Any]) -> bool:
    return svc.get("service_kind") == "BACKEND" and (svc.get("launch_profile_json") or {}).get(
        "executable"
    ) in ("python", "python3")


def _service_matches_declared_target(svc: dict[str, Any], target_spec: dict[str, Any]) -> bool:
    args = (svc.get("launch_profile_json") or {}).get("args") or []
    kind = target_spec.get("kind")
    target = target_spec.get("target")
    if not isinstance(target, str) or not target:
        return False
    if kind == "uvicorn":
        return len(args) >= 3 and args[0] == "-m" and args[1] == "uvicorn" and args[2] == target
    if kind == "module":
        return args == ["-m", target]
    if kind == "script":
        return len(args) == 1 and str(args[0]).replace("\\", "/").lstrip("./") == target
    return False


def _collect_declared_python_targets(
    launch_hints: dict[str, Any], state: dict[str, Any]
) -> list[dict[str, Any]]:
    declared: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    def _add(item: dict[str, Any]) -> None:
        kind = str(item.get("kind") or "")
        target = str(item.get("target") or "")
        if not kind or not target or (kind, target) in seen:
            return
        seen.add((kind, target))
        declared.append(item)

    if launch_hints:
        if isinstance(launch_hints.get("uvicorn_target"), str) and launch_hints["uvicorn_target"]:
            _add(
                {
                    "kind": "uvicorn",
                    "target": launch_hints["uvicorn_target"],
                    "factory": bool(launch_hints.get("uvicorn_factory")),
                    "port": launch_hints.get("port"),
                }
            )
        elif isinstance(launch_hints.get("module"), str) and launch_hints["module"]:
            _add(
                {
                    "kind": "module",
                    "target": launch_hints["module"],
                    "factory": False,
                    "port": launch_hints.get("port"),
                }
            )
    root_df_targets = (state.get("dir_port_hints") or {}).get(".", {}).get("dockerfile_targets") or []
    for item in root_df_targets:
        _add(item)
    for item in state.get("compose_python_targets") or []:
        _add(item)
    return declared


def _match_service_to_declared(
    svc: dict[str, Any], declared: list[dict[str, Any]]
) -> tuple[int, dict[str, Any]] | None:
    for idx, spec in enumerate(declared):
        if _service_matches_declared_target(svc, spec):
            return idx, spec
    return None


def _apply_declared_python_targets(
    services: list[dict[str, Any]], hints: dict[str, Any], state: dict[str, Any]
) -> None:
    declared = _collect_declared_python_targets(hints, state)
    py_services = [svc for svc in services if _is_python_backend_service(svc)]
    if not py_services:
        return

    matched_by_id: dict[int, tuple[int, dict[str, Any]]] = {}
    matched_roots: set[str] = set()
    for svc in py_services:
        hit = _match_service_to_declared(svc, declared)
        if hit is None:
            continue
        matched_by_id[id(svc)] = hit
        matched_roots.add(str(svc.get("relative_root") or "."))
        spec = hit[1]
        if spec.get("port") is not None and not svc.get("_port_explicit"):
            svc["launch_profile_json"]["port"] = int(spec["port"])
            svc["_port_inferred"] = True

    # Prune unreferenced same-root sibling/legacy entrypoints when authoritative manifests
    # explicitly declare active Python entrypoint(s) for that root.
    if matched_roots:
        kept: list[dict[str, Any]] = []
        for svc in services:
            if (
                _is_python_backend_service(svc)
                and str(svc.get("relative_root") or ".") in matched_roots
                and id(svc) not in matched_by_id
                and not svc.get("_has_own_manifest")
            ):
                continue
            kept.append(svc)
        services[:] = kept

    # Promote matched services to the front in declared priority order.
    if matched_by_id:
        matched_svcs = [svc for svc in services if id(svc) in matched_by_id]
        matched_svcs.sort(key=lambda s: matched_by_id[id(s)][0])
        others = [svc for svc in services if id(svc) not in matched_by_id]
        services[:] = [*matched_svcs, *others]

    # Single-Python-service launch-script port fallback when script omitted explicit target.
    hint_port = hints.get("port") if hints else None
    remaining_py = [svc for svc in services if _is_python_backend_service(svc)]
    if hint_port is not None and len(remaining_py) == 1:
        sole = remaining_py[0]
        if not sole.get("_port_explicit") and not sole.get("_port_inferred"):
            sole["launch_profile_json"]["port"] = hint_port
            sole["_port_inferred"] = True


def _resolve_python_effective_root(
    sub_rel: str,
    parsed: dict[str, Any],
    root_markers: dict[str, Any],
    sub_markers: dict[str, Any],
    *,
    entry_raw: bytes | None = None,
    parent_rel: str | None = None,
    parent_markers: dict[str, Any] | None = None,
) -> tuple[str, dict[str, Any], str]:
    """Return (effective_root, env_sub_markers, env_sub_rel) for depth-1 or depth-2 Python services."""
    sub_has_own_manifest = bool({"pyproject.toml", "requirements.txt"} & sub_markers["files"]) or sub_markers["has_venv"]
    root_has_manifest = bool({"pyproject.toml", "requirements.txt"} & root_markers["files"]) or root_markers["has_venv"]
    if parent_rel and parent_markers is not None:
        parent_has_manifest = (
            bool({"pyproject.toml", "requirements.txt"} & parent_markers["files"])
            or parent_markers["has_venv"]
        )
        imports_parent = bool(entry_raw and _entry_imports_top_pkg(entry_raw, parent_rel))
        if parent_has_manifest and not imports_parent:
            return parent_rel, parent_markers, parent_rel
        return ".", (parent_markers if parent_markers["has_venv"] else sub_markers), (
            parent_rel if parent_markers["has_venv"] else sub_rel
        )
    run_from_root = sub_rel != "." and (
        parsed["imports_subdir"]
        or parsed["kind"] == "module"
        or (root_has_manifest and not sub_has_own_manifest)
    )
    return ("." if run_from_root else sub_rel), sub_markers, sub_rel


def _inspect_python_dir(
    root: Path,
    project_rel: str,
    sub_rel: str,
    root_markers: dict[str, Any],
    sub_markers: dict[str, Any],
    managers: set[str],
    has_python_deps: bool,
    hashes: dict[str, str],
    *,
    external_venv_paths: list[Path] | tuple[Path, ...] = (),
    parent_rel: str | None = None,
    parent_markers: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    dir_rel = project_rel if sub_rel == "." else (sub_rel if project_rel == "." else f"{project_rel}/{sub_rel}")
    script = next((n for n in PYTHON if n in sub_markers["files"]), None)
    main_port, main_is_server = _peek_module_main_port(root, dir_rel, sub_markers["files"], hashes)
    entry_raw: bytes | None = None
    is_valid_pkg = (
        sub_rel != "."
        and "__init__.py" in sub_markers["files"]
        and all(part.isidentifier() for part in sub_rel.split("/"))
    )
    if script:
        file_rel = script if dir_rel == "." else f"{dir_rel}/{script}"
        entry_raw = _read_bounded(root, file_rel)
        if entry_raw is None:
            return []
        hashes[file_rel] = hashlib.sha256(entry_raw).hexdigest()
        parsed = _parse_python_entry(entry_raw, sub_rel if sub_rel != "." else None)
        if parsed["port"] is None and main_port is not None:
            parsed["port"] = main_port
        # A package entrypoint with relative imports and a server __main__.py cannot run as a bare script.
        if parsed["kind"] == "script" and parsed["imports_subdir"] and is_valid_pkg and main_is_server:
            parsed["kind"] = "module"
    elif is_valid_pkg and main_is_server:
        script = "__main__.py"
        entry_raw = _read_bounded(root, f"{dir_rel}/__main__.py")
        parsed = {"kind": "module", "app_var": None, "imports_subdir": True, "port": main_port}
    else:
        return []
    effective_root, env_sub_markers, env_sub_rel = _resolve_python_effective_root(
        sub_rel,
        parsed,
        root_markers,
        sub_markers,
        entry_raw=entry_raw,
        parent_rel=parent_rel,
        parent_markers=parent_markers,
    )
    req_sub_rel = parent_rel if (parent_rel and parent_markers is not None) else sub_rel
    req_sub_files = parent_markers["files"] if (parent_rel and parent_markers is not None) else sub_markers["files"]
    reqs = collect_project_python_requirements(
        lambda rel: _read_bounded(root, rel),
        project_rel,
        root_markers["files"],
        root_markers["dirs"],
        req_sub_rel,
        req_sub_files,
        entry_raw,
    )
    core_reqs = collect_entry_core_requirements(
        root_markers["files"],
        root_markers["dirs"],
        sub_rel,
        entry_raw,
    )
    project_folder = jailed(root, project_rel)
    py_env, env_conf, env_match = match_python_environment(
        project_folder,
        root_markers,
        env_sub_markers,
        env_sub_rel,
        managers,
        has_python_deps,
        reqs,
        external_venv_paths=external_venv_paths,
        core_requirements=core_reqs,
    )
    args, probe_spec = _build_python_launch(parsed, script, sub_rel, effective_root)
    profile: dict[str, Any] = {
        "executable": "python",
        "args": args,
        "port": parsed["port"] or 8000,
        "shell": False,
    }
    if py_env["kind"] != "host_default":
        profile["python_env"] = py_env
    leaf = sub_rel.rsplit("/", 1)[-1]
    svc_name = "backend" if leaf in (".", "api", "backend", "server", "app") else f"{sub_rel.replace('/', '-')}-python"
    detected_fws = ["FastAPI"] if parsed["kind"] in ("uvicorn", "uvicorn_factory") else []
    own_markers = parent_markers if (parent_rel and parent_markers is not None) else sub_markers
    has_own_manifest = sub_rel != "." and (
        bool({"pyproject.toml", "requirements.txt"} & own_markers["files"]) or own_markers["has_venv"]
    )
    return [
        {
            "name": svc_name,
            "service_kind": "BACKEND",
            "relative_root": effective_root,
            "launch_profile_json": profile,
            "health_probe_json": probe_spec,
            "env_confidence": env_conf,
            "env_match": env_match,
            "_port_explicit": parsed["port"] is not None,
            "_source_dir": sub_rel,
            "_detected_frameworks": detected_fws,
            "_has_own_manifest": has_own_manifest,
        }
    ]


def _add_infra(
    deps: list[dict[str, Any]], seen: set[str], name: str, kind: str, source: str
) -> None:
    key = name.lower()
    if key not in seen:
        seen.add(key)
        deps.append({"name": name, "kind": kind, "source": source})


def _scan_manifests_into(
    root: Path,
    dir_rel: str,
    prefix: str,
    files: set[str],
    state: dict[str, Any],
    *,
    include_compose: bool,
) -> None:
    hashes = state["hashes"]
    for fname in sorted(files):
        if len(hashes) >= PER_PROJECT_MAX_FILES:
            break
        frel = fname if dir_rel == "." else f"{dir_rel}/{fname}"
        source_label = f"{prefix}{fname}"
        if fname == "pyproject.toml" or (fname.startswith("requirements") and fname.endswith(".txt")):
            raw = _read_bounded(root, frel)
            if raw is None:
                continue
            hashes[frel] = hashlib.sha256(raw).hexdigest()
            state["languages"].add("Python")
            fws, infras, pms = _extract_python_deps(fname, raw)
            state["frameworks"].update(fws)
            state["package_managers"].update(pms)
            for inf in sorted(infras):
                _add_infra(state["external_deps"], state["seen_infra"], inf, "PYTHON_DEPENDENCY", source_label)
        elif include_compose and any(
            fnmatchcase(fname.lower(), pat) for pat in ("docker-compose*.y*ml", "compose*.y*ml")
        ):
            raw = _read_bounded(root, frel)
            if raw is None:
                continue
            hashes[frel] = hashlib.sha256(raw).hexdigest()
            compose_text = raw.decode("utf-8-sig", errors="replace")
            for item in _parse_compose_services(compose_text):
                _add_infra(state["external_deps"], state["seen_infra"], item["name"], item["kind"], source_label)
            for app_svc, app_port in extract_compose_app_ports(compose_text, INFRA_SERVICES):
                state["compose_app_ports"].append((app_svc, app_port))
            state["compose_python_targets"].extend(
                extract_compose_python_targets(compose_text, INFRA_SERVICES)
            )
    dir_key = prefix.rstrip("/") if prefix else "."
    state["dir_port_hints"][dir_key] = scan_dir_port_hints(
        lambda rel: _read_bounded(root, rel), dir_rel, files, hashes, PER_PROJECT_MAX_FILES
    )


def _merge_js_into(js_info: dict[str, Any], state: dict[str, Any]) -> None:
    state["services"].extend(js_info["services"])
    state["languages"].update(js_info["languages"])
    state["frameworks"].update(js_info["frameworks"])
    state["package_managers"].update(js_info["package_managers"])
    src_label = str(js_info.get("source_label") or "package.json")
    for inf in sorted(js_info.get("infra") or ()):
        _add_infra(state["external_deps"], state["seen_infra"], inf, "NODE_DEPENDENCY", src_label)
    for port in js_info.get("proxy_ports") or []:
        if port not in state["proxy_ports"]:
            state["proxy_ports"].append(port)
    if js_info.get("has_workspaces"):
        state["has_workspaces"] = True
    for sig in js_info.get("extra_signals") or []:
        if sig not in state["extra_signals"]:
            state["extra_signals"].append(sig)


def _inspect_depth2_python_subdirs(
    root: Path,
    project_rel: str,
    dname: str,
    root_markers: dict[str, Any],
    sub_markers: dict[str, Any],
    excluded: set[str],
    sub_has_py: bool,
    state: dict[str, Any],
    external_venv_paths: list[Path] | tuple[Path, ...],
) -> None:
    """Structurally inspect depth-2 Python packages (<dir>/<pkg>/<entry>.py)."""
    if "package.json" in sub_markers["files"] and not sub_has_py:
        return
    scanned = 0
    for child_name in sorted(sub_markers["dirs"], key=str.casefold):
        if scanned >= 16 or len(state["hashes"]) >= PER_PROJECT_MAX_FILES:
            break
        low = child_name.casefold()
        if (
            child_name.startswith(".")
            or low in SKIP
            or low in INTERNAL_CODE_DIRS
            or low in AUXILIARY_DIR_TOKENS
        ):
            continue
        nested_sub = f"{dname}/{child_name}"
        full_rel = nested_sub if project_rel == "." else f"{project_rel}/{nested_sub}"
        if any(_is_under(full_rel, ex) for ex in excluded):
            continue
        try:
            nested_path = jailed(root, full_rel)
        except ValueError:
            continue
        scanned += 1
        nested_markers = _scan_dir_markers(nested_path)
        if nested_markers["has_git"]:
            continue
        nested_py = _inspect_python_dir(
            root,
            project_rel,
            nested_sub,
            root_markers,
            nested_markers,
            state["package_managers"],
            sub_has_py,
            state["hashes"],
            external_venv_paths=external_venv_paths,
            parent_rel=dname,
            parent_markers=sub_markers,
        )
        if nested_py:
            state["languages"].add("Python")
            state["services"].extend(nested_py)


def _inspect_service_subdir(
    root: Path,
    project_rel: str,
    dname: str,
    root_markers: dict[str, Any],
    excluded: set[str],
    has_root_py_deps: bool,
    state: dict[str, Any],
    external_venv_paths: list[Path] | tuple[Path, ...] = (),
) -> None:
    sub_rel = dname if project_rel == "." else f"{project_rel}/{dname}"
    if any(_is_under(sub_rel, ex) for ex in excluded):
        return
    try:
        sub_path = jailed(root, sub_rel)
    except ValueError:
        return
    sub_markers = _scan_dir_markers(sub_path)
    if sub_markers["has_git"]:
        return
    for vdir in sub_markers["venv_dirs"]:
        state["subdir_venvs"].append(f"{dname}/{vdir}")
    _scan_manifests_into(root, sub_rel, f"{dname}/", sub_markers["files"], state, include_compose=False)
    if "package.json" in sub_markers["files"]:
        _merge_js_into(_inspect_js_dir(root, project_rel, dname, sub_markers, state["hashes"]), state)
    sub_has_py = has_root_py_deps or bool({"pyproject.toml", "requirements.txt"} & sub_markers["files"])
    sub_py = _inspect_python_dir(
        root,
        project_rel,
        dname,
        root_markers,
        sub_markers,
        state["package_managers"],
        sub_has_py,
        state["hashes"],
        external_venv_paths=external_venv_paths,
    )
    if sub_py:
        state["languages"].add("Python")
        state["services"].extend(sub_py)
    else:
        _inspect_depth2_python_subdirs(
            root,
            project_rel,
            dname,
            root_markers,
            sub_markers,
            excluded,
            sub_has_py,
            state,
            external_venv_paths,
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


def _has_auxiliary_segment(rel: str) -> bool:
    for part in PurePosixPath(rel).parts:
        low = part.casefold()
        tokens = set(re.split(r"[-_.\s]+", low))
        if low in AUXILIARY_DIR_TOKENS or bool(tokens & AUXILIARY_DIR_TOKENS):
            return True
    return False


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
