"""Discovery limits, framework catalogs, path guards, and host Python/Node environment probes."""

from __future__ import annotations

import os
import re
import shutil
import stat
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath
from typing import Any

from ..dep_catalog import (
    PYTHON_INFRA_PACKAGES as CATALOG_PYTHON_INFRA_PACKAGES,
)
from ..discovery import MAX_FILE_BYTES, jailed
from ..network_addrs import detect_host_network_addresses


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
        "eval",
        "evals",
        "example",
        "examples",
        "sample",
        "samples",
        "benchmark",
        "benchmarks",
        "tutorial",
        "tutorials",
        "cookbook",
        "cookbooks",
        "lib",
        "libs",
        "docs",
        "doc",
        "docs-website",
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
    ("bun.lockb", "bun"),
    ("bun.lock", "bun"),
    ("pnpm-lock.yaml", "pnpm"),
    ("pnpm-workspace.yaml", "pnpm"),
    ("yarn.lock", "yarn"),
    ("package-lock.json", "npm"),
)
PYTHON_LOCKS = (
    ("uv.lock", "uv"),
    ("poetry.lock", "poetry"),
    ("pdm.lock", "pdm"),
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
    "litestar": "Litestar",
    "streamlit": "Streamlit",
    "gradio": "Gradio",
    "chainlit": "Chainlit",
    "langchain": "LangChain",
    "langchain-core": "LangChain",
    "langgraph": "LangGraph",
    "llama-index": "LlamaIndex",
    "pydantic-ai": "PydanticAI",
    "openai-agents": "OpenAI Agents",
    "crewai": "CrewAI",
    "autogen": "AutoGen",
    "autogen-agentchat": "AutoGen",
    "dspy": "DSPy",
    "agno": "Agno",
    "smolagents": "Smolagents",
    "haystack-ai": "Haystack",
    "mcp": "MCP",
    "fastmcp": "MCP",
    "mem0ai": "Mem0",
    "litellm": "LiteLLM",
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
    "hono": "Hono",
    "@nestjs/core": "NestJS",
    "ai": "Vercel AI SDK",
    "@mastra/core": "Mastra",
    "@modelcontextprotocol/sdk": "MCP",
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


def _has_auxiliary_segment(rel: str) -> bool:
    for part in PurePosixPath(rel).parts:
        low = part.casefold()
        tokens = set(re.split(r"[-_.\s]+", low))
        if low in AUXILIARY_DIR_TOKENS or bool(tokens & AUXILIARY_DIR_TOKENS):
            return True
    return False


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
    from ..process import _iter_conda_env_candidates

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

