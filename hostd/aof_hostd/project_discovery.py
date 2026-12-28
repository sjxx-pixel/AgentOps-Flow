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

from .discovery import MAX_FILE_BYTES, NODE, PYTHON, SKIP, jailed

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
        "src",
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
PYTHON_INFRA_PACKAGES = {
    "pymysql": "mysql",
    "mysqlclient": "mysql",
    "aiomysql": "mysql",
    "mysql-connector-python": "mysql",
    "psycopg": "postgresql",
    "psycopg2": "postgresql",
    "psycopg2-binary": "postgresql",
    "asyncpg": "postgresql",
    "redis": "redis",
    "pymongo": "mongodb",
    "motor": "mongodb",
    "pymilvus": "milvus",
    "qdrant-client": "qdrant",
    "chromadb": "chromadb",
    "pika": "rabbitmq",
    "celery": "celery",
    "elasticsearch": "elasticsearch",
}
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
VITE_PORT_RE = re.compile(r"\bserver\s*:\s*\{[^{}]{0,400}?\bport\s*:\s*(\d{2,5})", re.S)
VITE_PROXY_TARGET_RE = re.compile(
    r"(?:target\s*:\s*['\"]|https?://(?:localhost|127\.0\.0\.1):)(\d{2,5})"
)
UVICORN_PORT_RE = re.compile(r"uvicorn\.run\([^)]{0,300}?\bport\s*=\s*(\d{2,5})", re.S)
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
    roots: set[Path] = set()
    for env_var in ("CONDA_PREFIX", "CONDA_EXE"):
        raw = os.environ.get(env_var)
        if not raw:
            continue
        p = Path(raw)
        if env_var == "CONDA_EXE":
            roots.add(p.parent.parent / "envs")
        elif p.parent.name.lower() == "envs":
            roots.add(p.parent)
        else:
            roots.add(p / "envs")
    for cmd in ("conda", "python"):
        found = shutil.which(cmd)
        if not found:
            continue
        base = Path(found).resolve().parent
        roots.add(base / "envs")
        roots.add(base.parent / "envs")
    names: set[str] = set()
    py_rel = Path("python.exe") if os.name == "nt" else Path("bin/python")
    for envs_dir in roots:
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
    return available


def detect_host_environments() -> dict[str, Any]:
    """Return host toolchain availability using opaque names only (zero host paths)."""
    return {
        "conda_envs": _conda_env_names(),
        "has_uv": bool(shutil.which("uv")),
        "has_node": bool(shutil.which("node.exe" if os.name == "nt" else "node")),
        "package_managers": _find_pm_available(),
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


def _venv_python_exists(venv_path: Path) -> bool:
    bin_dir = venv_path / ("Scripts" if os.name == "nt" else "bin")
    if _safe_lstat_kind(bin_dir) != "dir":
        return False
    exe_path = bin_dir / ("python.exe" if os.name == "nt" else "python")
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
        sub_has_py = bool(
            ({"pyproject.toml", "requirements.txt"} | set(PYTHON)) & sub_m["files"]
        )
        if sub_m["has_compose"] or sub_has_js or sub_has_py or _has_own_entry(sub_m):
            project_children += 1
        if sub_has_js:
            js_service_dirs.add(dname)
        if sub_has_py:
            py_service_dirs.add(dname)
    # Require distinct complementary directories for multi-service parent detection.
    is_multi_service_parent = (
        git_children == 0
        and bool(py_service_dirs)
        and bool(js_service_dirs)
        and any(p != j for p in py_service_dirs for j in js_service_dirs)
    )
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
    has_own_project_signal = (
        bool(markers["has_git"])
        or bool(markers["has_compose"])
        or has_workspace_manifest
        or _has_own_manifest(markers)
        or bool(child_summary["is_multi_service_parent"])
        or (_has_own_entry(markers) and not is_root)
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


def _parse_python_entry(raw: bytes, subdir: str | None) -> dict[str, Any]:
    """Statically inspect a Python entrypoint with stdlib AST (zero execution)."""
    text = raw.decode("utf-8-sig", errors="replace")
    try:
        tree = ast.parse(text)
    except (SyntaxError, RecursionError, ValueError):
        return {"kind": "script", "app_var": None, "imports_subdir": False, "port": None}
    fastapi_vars: list[str] = []
    factory_funcs: set[str] = set()
    imports_subdir = False
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module and subdir:
            if node.module == subdir or node.module.startswith(subdir + "."):
                imports_subdir = True
        elif isinstance(node, ast.Import) and subdir:
            for alias in node.names:
                if alias.name == subdir or alias.name.startswith(subdir + "."):
                    imports_subdir = True
        elif isinstance(node, ast.FunctionDef):
            if _func_creates_fastapi(node):
                factory_funcs.add(node.name)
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
    port_match = UVICORN_PORT_RE.search(text)
    port = int(port_match.group(1)) if port_match and 1 <= int(port_match.group(1)) <= 65535 else None
    if fastapi_vars:
        return {
            "kind": "uvicorn",
            "app_var": fastapi_vars[-1],
            "imports_subdir": imports_subdir,
            "port": port,
        }
    return {
        "kind": "script",
        "app_var": None,
        "imports_subdir": imports_subdir,
        "port": port,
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
    """Lightweight stdlib parser for docker-compose services: top-level keys."""
    deps: list[dict[str, Any]] = []
    in_services = False
    service_indent: int | None = None
    seen: set[str] = set()
    for raw_line in text.splitlines():
        stripped = raw_line.split("#", 1)[0].rstrip()
        if not stripped.strip():
            continue
        indent = len(stripped) - len(stripped.lstrip(" "))
        content = stripped.strip()
        if indent == 0:
            in_services = content == "services:"
            service_indent = None
            continue
        if not in_services:
            continue
        if service_indent is None and content.endswith(":"):
            service_indent = indent
        if service_indent is not None and indent == service_indent and content.endswith(":"):
            name = content[:-1].strip().strip("'\"")
            low = name.lower()
            if name and low not in seen and any(tok in low for tok in INFRA_SERVICES):
                seen.add(low)
                deps.append({"name": name, "kind": "COMPOSE_SERVICE"})
    return deps


def _extract_python_deps(filename: str, raw: bytes) -> tuple[set[str], set[str], set[str]]:
    """Return (frameworks, infra_deps, package_managers) from pyproject/requirements."""
    frameworks: set[str] = set()
    infra: set[str] = set()
    managers: set[str] = set()
    text = raw.decode("utf-8-sig", errors="replace")
    pkg_names: set[str] = set()
    if filename == "pyproject.toml":
        try:
            doc = tomllib.loads(text)
        except ValueError:
            doc = {}
        tool = doc.get("tool") if isinstance(doc.get("tool"), dict) else {}
        if "uv" in tool:
            managers.add("uv")
        if "poetry" in tool:
            managers.add("poetry")
        proj = doc.get("project") if isinstance(doc.get("project"), dict) else {}
        raw_deps = proj.get("dependencies") if isinstance(proj.get("dependencies"), list) else []
        for item in raw_deps:
            if isinstance(item, str) and (m := REQ_NAME_RE.match(item.strip())):
                pkg_names.add(re.sub(r"[-_.]+", "-", m.group(0)).lower())
    else:
        managers.add("pip")
        for line in text.splitlines():
            clean = line.split("#", 1)[0].strip()
            if clean and (m := REQ_NAME_RE.match(clean)):
                pkg_names.add(re.sub(r"[-_.]+", "-", m.group(0)).lower())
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


def _detect_vite_hints(root: Path, dir_rel: str, files: set[str]) -> tuple[int | None, int | None]:
    for cfg in ("vite.config.ts", "vite.config.js", "vite.config.mjs", "vite.config.cjs"):
        if cfg not in files:
            continue
        rel = cfg if dir_rel == "." else f"{dir_rel}/{cfg}"
        raw = _read_bounded(root, rel)
        if not raw:
            continue
        text = raw.decode("utf-8-sig", errors="replace")
        port_m = VITE_PORT_RE.search(text)
        proxy_m = VITE_PROXY_TARGET_RE.search(text)
        port = int(port_m.group(1)) if port_m and 1 <= int(port_m.group(1)) <= 65535 else None
        proxy_port = (
            int(proxy_m.group(1)) if proxy_m and 1 <= int(proxy_m.group(1)) <= 65535 else None
        )
        return port, proxy_port
    return None, None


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


def _infer_js_port(script_cmd: str, deps: set[str], vite_port: int | None) -> int:
    explicit = _explicit_vite_port(script_cmd)
    if explicit is not None:
        return explicit
    if vite_port is not None:
        return vite_port
    low = script_cmd.lower()
    if "vite" in low or "vite" in deps:
        return 5173
    if "vue-cli-service" in low or "@vue/cli-service" in deps:
        return 8080
    if "astro" in low:
        return 4321
    return 3000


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
        return {"services": [], "languages": set(), "frameworks": set(), "package_managers": set(), "proxy_port": None, "pkg_name": None, "has_workspaces": False}
    hashes[pkg_rel] = hashlib.sha256(raw).hexdigest()
    try:
        doc = json.loads(raw.decode("utf-8-sig", errors="replace"))
    except ValueError:
        return {"services": [], "languages": set(), "frameworks": set(), "package_managers": set(), "proxy_port": None, "pkg_name": None, "has_workspaces": False}
    if not isinstance(doc, dict):
        return {"services": [], "languages": set(), "frameworks": set(), "package_managers": set(), "proxy_port": None, "pkg_name": None, "has_workspaces": False}
    deps = set()
    for section in ("dependencies", "devDependencies", "peerDependencies"):
        sec = doc.get(section)
        if isinstance(sec, dict):
            deps.update(str(k) for k in sec)
    langs = {"TypeScript"} if "typescript" in deps else {"JavaScript"}
    fws = {JS_FRAMEWORKS[d] for d in deps if d in JS_FRAMEWORKS}
    pm = _detect_js_package_manager(markers["files"], doc)
    scripts = doc.get("scripts") if isinstance(doc.get("scripts"), dict) else {}
    chosen = _select_dev_script(scripts, deps)
    vite_port, proxy_port = _detect_vite_hints(root, dir_rel, markers["files"])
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
            port = _infer_js_port(script_cmd, deps, vite_port)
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
                }
            )
    else:
        entry = next((n for n in NODE if n in markers["files"]), None)
        if entry:
            services.append(
                {
                    "name": f"{sub_rel.replace('/', '-')}-node" if sub_rel != "." else "node",
                    "service_kind": "FRONTEND",
                    "relative_root": sub_rel,
                    "launch_profile_json": {
                        "executable": "node",
                        "args": [entry],
                        "port": 3000,
                        "shell": False,
                    },
                    "health_probe_json": {"kind": "TCP", "interval_seconds": 5, "timeout_seconds": 2},
                }
            )
    return {
        "services": services,
        "languages": langs,
        "frameworks": fws,
        "package_managers": {pm},
        "proxy_port": proxy_port,
        "pkg_name": doc.get("name") if isinstance(doc.get("name"), str) else None,
        "has_workspaces": bool(doc.get("workspaces")) or "pnpm-workspace.yaml" in markers["files"],
        "extra_signals": extra_signals,
    }


def _choose_python_env(
    root_markers: dict[str, Any],
    sub_markers: dict[str, Any],
    sub_rel: str,
    managers: set[str],
    has_python_deps: bool,
) -> tuple[dict[str, Any], str]:
    if sub_rel != "." and sub_markers["venv_dirs"]:
        return {
            "kind": "project_venv",
            "relative_dir": f"{sub_rel}/{sub_markers['venv_dirs'][0]}",
        }, "AUTO"
    if root_markers["venv_dirs"]:
        return {"kind": "project_venv", "relative_dir": root_markers["venv_dirs"][0]}, "AUTO"
    if "uv" in managers:
        return {"kind": "uv"}, "AUTO"
    return {"kind": "host_default"}, ("NEEDS_SELECTION" if has_python_deps else "AUTO")


def _inspect_python_dir(
    root: Path,
    project_rel: str,
    sub_rel: str,
    root_markers: dict[str, Any],
    sub_markers: dict[str, Any],
    managers: set[str],
    has_python_deps: bool,
    hashes: dict[str, str],
) -> list[dict[str, Any]]:
    script = next((n for n in PYTHON if n in sub_markers["files"]), None)
    if not script:
        return []
    dir_rel = project_rel if sub_rel == "." else (sub_rel if project_rel == "." else f"{project_rel}/{sub_rel}")
    file_rel = script if dir_rel == "." else f"{dir_rel}/{script}"
    raw = _read_bounded(root, file_rel)
    if raw is None:
        return []
    hashes[file_rel] = hashlib.sha256(raw).hexdigest()
    parsed = _parse_python_entry(raw, sub_rel if sub_rel != "." else None)
    sub_has_own_manifest = bool({"pyproject.toml", "requirements.txt"} & sub_markers["files"]) or sub_markers["has_venv"]
    root_has_manifest = bool({"pyproject.toml", "requirements.txt"} & root_markers["files"]) or root_markers["has_venv"]
    run_from_root = sub_rel != "." and (
        parsed["imports_subdir"] or (root_has_manifest and not sub_has_own_manifest)
    )
    effective_root = "." if run_from_root else sub_rel
    py_env, env_conf = _choose_python_env(
        root_markers, sub_markers, sub_rel, managers, has_python_deps
    )
    if parsed["kind"] == "uvicorn" and parsed["app_var"]:
        mod_base = f"{sub_rel.replace('/', '.')}.{script[:-3]}" if run_from_root else script[:-3]
        args = ["-m", "uvicorn", f"{mod_base}:{parsed['app_var']}"]
        probe_spec = {"kind": "HTTP", "path": "/health", "interval_seconds": 5, "timeout_seconds": 2}
    else:
        script_arg = f"{sub_rel}/{script}" if run_from_root else script
        args = [script_arg]
        probe_spec = {"kind": "TCP", "interval_seconds": 5, "timeout_seconds": 2}
    profile: dict[str, Any] = {
        "executable": "python",
        "args": args,
        "port": parsed["port"] or 8000,
        "shell": False,
    }
    if py_env["kind"] != "host_default":
        profile["python_env"] = py_env
    svc_name = "backend" if sub_rel in (".", "api", "backend", "server", "app") else f"{sub_rel.replace('/', '-')}-python"
    return [
        {
            "name": svc_name,
            "service_kind": "BACKEND",
            "relative_root": effective_root,
            "launch_profile_json": profile,
            "health_probe_json": probe_spec,
            "env_confidence": env_conf,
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
        if fname in ("pyproject.toml", "requirements.txt"):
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
            for item in _parse_compose_services(raw.decode("utf-8-sig", errors="replace")):
                _add_infra(state["external_deps"], state["seen_infra"], item["name"], item["kind"], source_label)


def _merge_js_into(js_info: dict[str, Any], state: dict[str, Any]) -> None:
    state["services"].extend(js_info["services"])
    state["languages"].update(js_info["languages"])
    state["frameworks"].update(js_info["frameworks"])
    state["package_managers"].update(js_info["package_managers"])
    if js_info["proxy_port"]:
        state["proxy_ports"].append(js_info["proxy_port"])
    if js_info.get("has_workspaces"):
        state["has_workspaces"] = True
    for sig in js_info.get("extra_signals") or []:
        if sig not in state["extra_signals"]:
            state["extra_signals"].append(sig)


def _inspect_service_subdir(
    root: Path,
    project_rel: str,
    dname: str,
    root_markers: dict[str, Any],
    excluded: set[str],
    has_root_py_deps: bool,
    state: dict[str, Any],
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
        root, project_rel, dname, root_markers, sub_markers, state["package_managers"], sub_has_py, state["hashes"]
    )
    if sub_py:
        state["languages"].add("Python")
        state["services"].extend(sub_py)


def _is_fixed_script_port(svc: dict[str, Any]) -> bool:
    lp = svc.get("launch_profile_json") or {}
    return (
        lp.get("kind") == "package_script"
        and _explicit_vite_port(str(lp.get("script_command") or "")) is not None
    )


def _deduplicate_services(services: list[dict[str, Any]]) -> None:
    used_names: set[str] = set()
    used_ports: set[int] = set()
    # Reserve explicitly fixed script ports first without mutating them (F04).
    for svc in services:
        if _is_fixed_script_port(svc):
            used_ports.add(int(svc["launch_profile_json"]["port"]))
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
            continue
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
        "has_workspaces": has_ws,
        "extra_signals": [],
        "subdir_venvs": [],
    }
    pkg_name: str | None = None
    # Do not aggregate unrelated child services when the folder is classified as a container.
    if pre_cls["classification"] != "CONTAINER":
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
            root, project_rel, ".", root_markers, root_markers, state["package_managers"], has_py_deps, state["hashes"]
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
            _inspect_service_subdir(root, project_rel, dname, root_markers, excluded, has_py_deps, state)

    services = state["services"]
    _deduplicate_services(services)
    fe_names = [s["name"] for s in services if s["service_kind"] == "FRONTEND"]
    be_names = [s["name"] for s in services if s["service_kind"] == "BACKEND"]
    proxy_hint = state["proxy_ports"][0] if state["proxy_ports"] else None
    relations = [{"from": fe, "to": be, "proxy_port_hint": proxy_hint} for fe in fe_names for be in be_names]
    python_envs: list[dict[str, Any]] = [
        {"kind": "project_venv", "relative_dir": v}
        for v in (*root_markers["venv_dirs"], *state["subdir_venvs"])
    ]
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
    return (
        markers["has_compose"]
        or has_ws
        or has_manifest
        or _peek_children_structure(folder, markers, cache=cache)["is_multi_service_parent"]
        or (has_entry and rel != ".")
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
