"""Static zero-execution Python environment matching and launch-script hint extraction.

Reads bounded manifest files, entrypoint AST imports, site-packages metadata, and
optional launch scripts without ever executing repository code or reading `.env`.
"""

from __future__ import annotations

import ast
import os
import re
import stat
import sys
import tomllib
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from .discovery import MAX_FILE_BYTES, jailed

_REQ_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*")
_DIST_NAME_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9_.-]*?)(?:-[0-9].*)?\.(?:dist-info|egg-info)$", re.IGNORECASE)
_LAUNCH_SCRIPT_NAMES = (
    "launch_platform.bat",
    "launch_platform.ps1",
    "launch_platform.sh",
    "launch.bat",
    "launch.ps1",
    "launch.sh",
    "start.bat",
    "start.ps1",
    "start.sh",
    "run.bat",
    "run.ps1",
    "run.sh",
    "start_server.bat",
    "start_server.ps1",
    "start_server.sh",
)
_LAUNCH_SCRIPT_EXTS = (".bat", ".ps1", ".sh")
_MAX_LAUNCH_SCRIPTS = 8
_MAX_EXTERNAL_VENV_CANDIDATES = 6
_AUTO_MIN_COVERAGE = 0.80
_PY_MODULE_FLAG_RE = re.compile(
    r"(?:python(?:\d+(?:\.\d+)?)?(?:\.exe)?|[A-Za-z_][A-Za-z0-9_]*_PY(?:THON)?(?:_EXE)?%?[\"']?)\s+-m\s+([A-Za-z_][A-Za-z0-9_.]*)",
    re.IGNORECASE,
)
_PY_SCRIPT_WRAPPER_RE = re.compile(
    r"(?:python(?:\d+(?:\.\d+)?)?(?:\.exe)?|\"[^\"]*python(?:\d+(?:\.\d+)?)?(?:\.exe)?\")\s+[\"']?((?:[A-Za-z0-9_.-]+[\\/])?[A-Za-z0-9_.-]+\.py)[\"']?",
    re.IGNORECASE,
)
_UVICORN_CMD_RE = re.compile(r"\buvicorn\s+([A-Za-z_][A-Za-z0-9_.]*:[A-Za-z_][A-Za-z0-9_.]*)(?:\s+(--factory))?")
_UVICORN_QUOTED_TARGET_RE = re.compile(r"[\"']([A-Za-z_][A-Za-z0-9_.]*:[A-Za-z_][A-Za-z0-9_.]*)[\"']")
_PORT_ARG_RE = re.compile(r"""--port(?:=|['"]?\s*,\s*['"]?|\s+)(\d{2,5})\b""")
_HOST_ARG_RE = re.compile(r"--host(?:=|\s+)([0-9A-Za-z.:_-]+)")
_WIN_VENV_SCRIPTS_RE = re.compile(
    r"([A-Za-z]:[\\/][^\"'`<>\r\n|&;]+?)[\\/]Scripts[\\/](?:python(?:\d+(?:\.\d+)*)?\.exe|activate(?:\.bat|\.ps1)?)",
    re.IGNORECASE,
)
_WIN_VENV_ROOT_PY_RE = re.compile(
    r"([A-Za-z]:[\\/][^\"'`<>\r\n|&;]+?[\\/]\.?venv[^\"'`<>\r\n|&;\\/]*)[\\/]python\.exe",
    re.IGNORECASE,
)
_POSIX_VENV_BIN_RE = re.compile(
    r"(?:^|[\s\"'=`(])(/[^\"'`<>\r\n|&;\s]+?)/bin/(?:python(?:\d+(?:\.\d+)*)?|activate)\b"
)
_REL_VENV_BIN_RE = re.compile(
    r"(?:^|[\s\"'=`(])((?:\.\.?[\\/])+[^\"'`<>\r\n|&;\s]+?)[\\/](?:Scripts|bin)[\\/](?:python(?:\d+(?:\.\d+)*)?(?:\.exe)?|activate(?:\.bat|\.ps1)?)",
    re.IGNORECASE,
)
_BAT_SET_RE = re.compile(r'^\s*set\s+(?:"([A-Za-z_][A-Za-z0-9_]*)=([^"]*)"|([A-Za-z_][A-Za-z0-9_]*)=([^\r\n]+))', re.IGNORECASE)
_PS_VAR_RE = re.compile(r"""^\s*\$([A-Za-z_][A-Za-z0-9_]*)\s*=\s*["']([^"'\r\n]+)["']""")
_SH_VAR_RE = re.compile(r"""^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=["']?([^"'\r\n#]+?)["']?\s*$""")
_VENV_PYTHON_NAME_RE = re.compile(r"^python(?:\d+(?:\.\d+)*)?(?:\.exe)?$", re.IGNORECASE)

# Core runtime/framework/DB/server/workflow dependencies that must not be missing for AUTO.
_CORE_RUNTIME_DEPS: frozenset[str] = frozenset(
    {
        "fastapi",
        "starlette",
        "flask",
        "django",
        "uvicorn",
        "gunicorn",
        "aiohttp",
        "tornado",
        "streamlit",
        "gradio",
        "pydantic",
        "sqlalchemy",
        "alembic",
        "psycopg",
        "psycopg2",
        "psycopg2-binary",
        "psycopg-pool",
        "asyncpg",
        "pymysql",
        "mysqlclient",
        "aiomysql",
        "pymongo",
        "motor",
        "redis",
        "celery",
        "temporalio",
        "pika",
        "cryptography",
        "pyjwt",
        "python-jose",
        "langchain",
        "langchain-core",
        "langgraph",
        "llama-index",
        "mcp",
        "fastmcp",
        "openai",
        "anthropic",
        "httpx",
        "torch",
        "transformers",
        "pymilvus",
        "qdrant-client",
        "chromadb",
    }
)

# Maps common Python import module names to normalized PyPI distribution names.
_IMPORT_TO_DISTS: dict[str, tuple[str, ...]] = {
    "cv2": ("opencv-python", "opencv-python-headless", "opencv-contrib-python", "opencv-contrib-python-headless"),
    "pil": ("pillow",),
    "yaml": ("pyyaml",),
    "sklearn": ("scikit-learn",),
    "bs4": ("beautifulsoup4",),
    "dotenv": ("python-dotenv",),
    "dateutil": ("python-dateutil",),
    "jwt": ("pyjwt",),
    "jose": ("python-jose",),
    "psycopg2": ("psycopg2", "psycopg2-binary"),
    "mysqldb": ("mysqlclient",),
    "google": ("google-genai", "google-generativeai", "google-api-python-client"),
    "fitz": ("pymupdf",),
    "docx": ("python-docx",),
    "multipart": ("python-multipart",),
}

_STDLIB_MODULES: frozenset[str] = getattr(sys, "stdlib_module_names", frozenset()) | frozenset(
    {"__future__", "typing_extensions"}
)
_MAX_SITE_ENTRIES = 1500
_MAX_CONDA_CANDIDATES = 16


def _norm_pkg(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name.strip()).lower()


def _extract_imports_from_bytes(raw: bytes, local_modules: set[str]) -> set[str]:
    text = raw.decode("utf-8-sig", errors="replace")
    try:
        tree = ast.parse(text)
    except (SyntaxError, RecursionError, ValueError):
        return set()
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".", 1)[0]
                if top and top not in _STDLIB_MODULES and top not in local_modules:
                    found.add(top.lower())
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            top = node.module.split(".", 1)[0]
            if top and top not in _STDLIB_MODULES and top not in local_modules:
                found.add(top.lower())
    return found


def _extract_manifest_reqs(filename: str, raw: bytes) -> set[str]:
    text = raw.decode("utf-8-sig", errors="replace")
    pkgs: set[str] = set()
    if filename == "pyproject.toml":
        try:
            doc = tomllib.loads(text)
        except ValueError:
            return pkgs
        proj = doc.get("project") if isinstance(doc.get("project"), dict) else {}
        dep_lists: list[Any] = []
        if isinstance(proj.get("dependencies"), list):
            dep_lists.append(proj["dependencies"])
        opt = proj.get("optional-dependencies")
        if isinstance(opt, dict):
            for val in opt.values():
                if isinstance(val, list):
                    dep_lists.append(val)
        for items in dep_lists:
            for item in items:
                if isinstance(item, str) and (m := _REQ_NAME_RE.match(item.strip())):
                    pkgs.add(_norm_pkg(m.group(0)))
        return pkgs
    for line in text.splitlines():
        clean = line.split("#", 1)[0].strip()
        if not clean or clean.startswith("-"):
            continue
        if m := _REQ_NAME_RE.match(clean):
            pkgs.add(_norm_pkg(m.group(0)))
    return pkgs


def collect_project_python_requirements(
    read_fn: Callable[[str], bytes | None],
    project_rel: str,
    root_files: set[str],
    root_dirs: set[str],
    sub_rel: str,
    sub_files: set[str],
    entry_raw: bytes | None,
) -> set[str]:
    """Collect normalized required Python distributions/imports for a service (bounded, static)."""
    reqs: set[str] = set()
    local_modules = {d for d in root_dirs if d.isidentifier()}
    local_modules.update(f[:-3] for f in root_files if f.endswith(".py") and f[:-3].isidentifier())
    if sub_rel != ".":
        local_modules.add(sub_rel.split("/", 1)[0])

    # Manifest files at project root and service subdir (up to 4 requirements*.txt files)
    req_files = sorted(
        f for f in root_files if f == "pyproject.toml" or (f.startswith("requirements") and f.endswith(".txt"))
    )[:5]
    for fname in req_files:
        rel = fname if project_rel == "." else f"{project_rel}/{fname}"
        raw = read_fn(rel)
        if raw:
            reqs.update(_extract_manifest_reqs(fname, raw))

    if sub_rel != ".":
        dir_rel = sub_rel if project_rel == "." else f"{project_rel}/{sub_rel}"
        sub_req_files = sorted(
            f for f in sub_files if f == "pyproject.toml" or (f.startswith("requirements") and f.endswith(".txt"))
        )[:3]
        for fname in sub_req_files:
            raw = read_fn(f"{dir_rel}/{fname}")
            if raw:
                reqs.update(_extract_manifest_reqs(fname, raw))

    if entry_raw:
        for mod in _extract_imports_from_bytes(entry_raw, local_modules):
            reqs.add(_norm_pkg(mod))
    return reqs


def _site_packages_dir(env_dir: Path) -> Path | None:
    if os.name == "nt":
        cand = env_dir / "Lib" / "site-packages"
        return cand if cand.is_dir() else None
    lib_dir = env_dir / "lib"
    if not lib_dir.is_dir():
        return None
    try:
        for entry in lib_dir.iterdir():
            if entry.name.startswith("python"):
                sp = entry / "site-packages"
                if sp.is_dir():
                    return sp
    except OSError:
        pass
    return None


def _scan_installed_tokens(env_dir: Path) -> set[str] | None:
    """Statically list normalized dist names and top-level import names in site-packages."""
    sp = _site_packages_dir(env_dir)
    if sp is None:
        return None
    tokens: set[str] = set()
    try:
        with os.scandir(sp) as entries:
            for idx, entry in enumerate(entries):
                if idx >= _MAX_SITE_ENTRIES:
                    break
                name = entry.name
                if name.startswith("_") or name == "__pycache__":
                    continue
                m = _DIST_NAME_RE.match(name)
                if m:
                    tokens.add(_norm_pkg(m.group(1)))
                elif entry.is_dir(follow_symlinks=False):
                    tokens.add(_norm_pkg(name))
                elif name.endswith(".py"):
                    tokens.add(_norm_pkg(name[:-3]))
    except OSError:
        return None
    return tokens


def _requirement_satisfied(req: str, installed: set[str]) -> bool:
    if req in installed:
        return True
    aliases = _IMPORT_TO_DISTS.get(req)
    if aliases and any(alias in installed for alias in aliases):
        return True
    return False


def collect_entry_core_requirements(
    root_files: set[str],
    root_dirs: set[str],
    sub_rel: str,
    entry_raw: bytes | None,
) -> set[str]:
    """Return normalized top-level third-party imports directly required by an entrypoint."""
    if not entry_raw:
        return set()
    local_modules = {d for d in root_dirs if d.isidentifier()}
    local_modules.update(f[:-3] for f in root_files if f.endswith(".py") and f[:-3].isidentifier())
    if sub_rel != ".":
        local_modules.add(sub_rel.split("/", 1)[0])
        for part in sub_rel.split("/"):
            if part.isidentifier():
                local_modules.add(part)
    return {_norm_pkg(mod) for mod in _extract_imports_from_bytes(entry_raw, local_modules)}


def _score_env_full(reqs: set[str], installed: set[str]) -> tuple[int, int, list[str]]:
    if not reqs:
        return 0, 0, []
    missing = sorted(r for r in reqs if not _requirement_satisfied(r, installed))
    matched = len(reqs) - len(missing)
    return matched, len(reqs), missing


def _score_env(reqs: set[str], installed: set[str]) -> tuple[int, int, list[str]]:
    matched, total, missing = _score_env_full(reqs, installed)
    return matched, total, missing[:5]


def _missing_core_deps(missing_all: list[str], core_reqs: set[str]) -> list[str]:
    return [dep for dep in missing_all if dep in core_reqs]


def _list_conda_env_dirs() -> list[tuple[str, Path]]:
    from .process import _iter_conda_env_candidates

    direct_envs, roots = _iter_conda_env_candidates()
    py_rel = Path("python.exe") if os.name == "nt" else Path("bin/python")
    found: dict[str, Path] = {}
    for cand in direct_envs:
        if len(found) >= _MAX_CONDA_CANDIDATES:
            break
        if (
            cand.name
            and not cand.name.startswith(".")
            and cand.parent.name.lower() == "envs"
            and (cand / py_rel).is_file()
        ):
            found.setdefault(cand.name, cand)
    for envs_dir in roots:
        if len(found) >= _MAX_CONDA_CANDIDATES:
            break
        if not envs_dir.is_dir():
            continue
        try:
            with os.scandir(envs_dir) as entries:
                for entry in entries:
                    if len(found) >= _MAX_CONDA_CANDIDATES:
                        break
                    if not entry.name or entry.name.startswith("."):
                        continue
                    c = Path(entry.path)
                    if c.is_dir() and (c / py_rel).is_file():
                        found.setdefault(entry.name, c)
        except OSError:
            continue
    return sorted(found.items(), key=lambda pair: pair[0].casefold())


def _is_safe_python_exe_file(exe_path: Path) -> bool:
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


def _is_valid_external_venv(venv_dir: Path) -> bool:
    raw_str = str(venv_dir)
    if (
        not raw_str
        or len(raw_str) > 512
        or any(ord(ch) < 32 for ch in raw_str)
        or raw_str.startswith("\\\\")
        or raw_str.startswith("//")
        or not venv_dir.is_absolute()
        or ".." in venv_dir.parts
        or venv_dir.parent == venv_dir
    ):
        return False
    try:
        info = os.lstat(venv_dir)
    except OSError:
        return False
    if (
        stat.S_ISLNK(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & 0x0400
        or not stat.S_ISDIR(info.st_mode)
    ):
        return False
    has_env_marker = (
        (venv_dir / "pyvenv.cfg").is_file()
        or (venv_dir / "conda-meta").is_dir()
        or _site_packages_dir(venv_dir) is not None
    )
    if not has_env_marker:
        return False
    bin_sub = "Scripts" if os.name == "nt" else "bin"
    exe_name = "python.exe" if os.name == "nt" else "python"
    if _is_safe_python_exe_file(venv_dir / bin_sub / exe_name):
        return True
    if os.name == "nt":
        return _is_safe_python_exe_file(venv_dir / "python.exe")
    return False


def _decode_script_text(raw: bytes) -> str:
    try:
        return raw.decode("utf-8-sig", errors="strict")
    except UnicodeDecodeError:
        try:
            return raw.decode("gb18030", errors="strict")
        except UnicodeDecodeError:
            return raw.decode("utf-8-sig", errors="replace")


def _iter_launch_script_files(root_files: set[str]) -> list[str]:
    ordered: list[str] = []
    seen: set[str] = set()
    lower_map = {f.lower(): f for f in root_files}
    for name in _LAUNCH_SCRIPT_NAMES:
        actual = lower_map.get(name)
        if actual and actual not in seen:
            seen.add(actual)
            ordered.append(actual)
    for fname in sorted(root_files, key=str.casefold):
        if len(ordered) >= _MAX_LAUNCH_SCRIPTS:
            break
        if fname not in seen and fname.lower().endswith(_LAUNCH_SCRIPT_EXTS):
            seen.add(fname)
            ordered.append(fname)
    return ordered[:_MAX_LAUNCH_SCRIPTS]


def _expand_script_vars(text: str, project_folder: Path) -> str:
    """Statically resolve simple variable assignments in launch scripts (zero execution)."""
    folder_str = str(project_folder)
    env_vars: dict[str, str] = {}
    for line in text.splitlines()[:200]:
        if len(env_vars) >= 32:
            break
        bm = _BAT_SET_RE.match(line)
        if bm:
            key = (bm.group(1) or bm.group(3) or "").strip()
            val = (bm.group(2) or bm.group(4) or "").strip().strip('"')
            if key and val:
                env_vars[key.upper()] = val
            continue
        pm = _PS_VAR_RE.match(line)
        if pm:
            env_vars[pm.group(1).upper()] = pm.group(2).strip()
            continue
        sm = _SH_VAR_RE.match(line)
        if sm:
            env_vars[sm.group(1).upper()] = sm.group(2).strip()

    expanded = text.replace("%~dp0", folder_str + os.sep).replace("$PSScriptRoot", folder_str)
    for key, val in env_vars.items():
        resolved_val = val.replace("%~dp0", folder_str + os.sep).replace("$PSScriptRoot", folder_str)
        expanded = re.sub(rf"%{re.escape(key)}%", lambda _m, v=resolved_val: v, expanded, flags=re.IGNORECASE)
        expanded = re.sub(rf"\$\{{{re.escape(key)}\}}", lambda _m, v=resolved_val: v, expanded, flags=re.IGNORECASE)
        expanded = re.sub(rf"\${re.escape(key)}\b", lambda _m, v=resolved_val: v, expanded, flags=re.IGNORECASE)
    return expanded


def _extract_venv_dirs_from_script_text(text: str, project_folder: Path) -> list[Path]:
    expanded = _expand_script_vars(text, project_folder)
    raw_dirs: list[str] = []
    for rx in (_WIN_VENV_SCRIPTS_RE, _WIN_VENV_ROOT_PY_RE, _POSIX_VENV_BIN_RE, _REL_VENV_BIN_RE):
        for match in rx.finditer(expanded):
            val = match.group(1).strip().strip("\"'")
            if val:
                raw_dirs.append(val)
    results: list[Path] = []
    for raw_dir in raw_dirs:
        cleaned = raw_dir.rstrip("\\/")
        if not cleaned:
            continue
        cand = Path(cleaned)
        if not cand.is_absolute():
            try:
                cand = (project_folder / cand).resolve()
            except OSError:
                continue
        results.append(cand)
    return results


def extract_launch_script_venv_paths(
    root: Path,
    project_rel: str,
    root_files: set[str],
    project_folder: Path,
) -> list[Path]:
    """Statically parse explicit external venv paths from root launch scripts (.bat/.ps1/.sh)."""
    found: list[Path] = []
    seen: set[str] = set()
    try:
        proj_real = Path(os.path.realpath(project_folder, strict=True))
    except OSError:
        proj_real = project_folder
    local_root_venvs = {
        os.path.normcase(str(proj_real / name)) for name in (".venv", "venv")
    }
    for fname in _iter_launch_script_files(root_files):
        if len(found) >= _MAX_EXTERNAL_VENV_CANDIDATES:
            break
        rel = fname if project_rel == "." else f"{project_rel}/{fname}"
        raw = _read_bounded_safe(root, rel)
        if not raw:
            continue
        text = _decode_script_text(raw)
        for cand in _extract_venv_dirs_from_script_text(text, project_folder):
            if len(found) >= _MAX_EXTERNAL_VENV_CANDIDATES:
                break
            if not _is_valid_external_venv(cand):
                continue
            try:
                norm = os.path.normcase(os.path.realpath(cand, strict=True))
            except OSError:
                continue
            if norm in local_root_venvs or norm in seen:
                continue
            seen.add(norm)
            found.append(cand)
    return found


def _score_candidate_envs(
    requirements: set[str],
    core_reqs: set[str],
    external_venv_paths: Sequence[Path],
) -> tuple[dict[str, Any], float, int, int, list[str], list[str], dict[str, Any]] | None:
    """Score external venvs from launch scripts and host Conda envs against project requirements."""
    candidates: list[tuple[str, str, str, Path, int]] = []
    for venv_dir in external_venv_paths:
        label = f"external_venv:{venv_dir.parent.name}/{venv_dir.name}" if venv_dir.parent.name else f"external_venv:{venv_dir.name}"
        candidates.append(("external_venv", str(venv_dir), label, venv_dir, 1))
    for env_name, env_dir in _list_conda_env_dirs():
        candidates.append(("conda", env_name, f"conda:{env_name}", env_dir, 0))

    best_rank: tuple[int, float, int, int] | None = None
    best_result: tuple[dict[str, Any], float, int, int, list[str], list[str], dict[str, Any]] | None = None
    for kind, target, label, env_dir, priority in candidates:
        installed = _scan_installed_tokens(env_dir)
        if not installed:
            continue
        matched, total, missing_all = _score_env_full(requirements, installed)
        if matched <= 0:
            continue
        ratio = matched / max(1, total)
        missing_core = _missing_core_deps(missing_all, core_reqs)
        rank = (1 if not missing_core else 0, ratio, matched, priority)
        if best_rank is None or rank > best_rank:
            best_rank = rank
            py_env = (
                {"kind": "external_venv", "venv_path": target}
                if kind == "external_venv"
                else {"kind": "conda", "env_name": target}
            )
            match_info = {
                "source": kind,
                "label": label,
                "matched": matched,
                "total": total,
                "missing": missing_all[:5],
            }
            best_result = (py_env, ratio, matched, total, missing_all, missing_core, match_info)
    return best_result


def match_python_environment(
    project_folder: Path,
    root_markers: dict[str, Any],
    sub_markers: dict[str, Any],
    sub_rel: str,
    managers: set[str],
    has_python_deps: bool,
    requirements: set[str],
    *,
    external_venv_paths: Sequence[Path] = (),
    core_requirements: set[str] | None = None,
) -> tuple[dict[str, Any], str, dict[str, Any]]:
    """Select best Python environment by static site-packages matching (zero execution)."""
    effective_core = (requirements & _CORE_RUNTIME_DEPS) | (core_requirements or set())

    # 1. Check project-local virtualenvs first (strongest locality signal).
    local_venv: tuple[str, Path] | None = None
    if sub_rel != "." and sub_markers.get("venv_dirs"):
        rel_dir = f"{sub_rel}/{sub_markers['venv_dirs'][0]}"
        local_venv = (rel_dir, project_folder / rel_dir)
    elif root_markers.get("venv_dirs"):
        rel_dir = root_markers["venv_dirs"][0]
        local_venv = (rel_dir, project_folder / rel_dir)

    if local_venv is not None:
        rel_dir, venv_path = local_venv
        installed = _scan_installed_tokens(venv_path)
        if installed is None or not requirements:
            matched, total, missing_all = _score_env_full(requirements, installed or set())
            confidence = "AUTO"
        else:
            matched, total, missing_all = _score_env_full(requirements, installed)
            ratio = matched / max(1, total)
            missing_core = _missing_core_deps(missing_all, effective_core)
            confidence = "AUTO" if (ratio >= _AUTO_MIN_COVERAGE and not missing_core) else "NEEDS_SELECTION"
        return (
            {"kind": "project_venv", "relative_dir": rel_dir},
            confidence,
            {
                "source": "project_venv",
                "label": rel_dir,
                "matched": matched,
                "total": total,
                "missing": missing_all[:5],
            },
        )

    # 2. If uv lock/config is present and no local venv, prefer uv.
    if "uv" in managers:
        return (
            {"kind": "uv"},
            "AUTO",
            {"source": "uv", "label": "uv", "matched": 0, "total": len(requirements), "missing": []},
        )

    # 3. Score launch-script external venvs and host Conda environments against project dependencies.
    if requirements:
        scored = _score_candidate_envs(requirements, effective_core, external_venv_paths)
        if scored is not None:
            py_env, ratio, _matched, _total, _missing_all, missing_core, match_info = scored
            if ratio >= _AUTO_MIN_COVERAGE and not missing_core:
                return py_env, "AUTO", match_info
            if py_env["kind"] == "external_venv" and ratio >= 0.5:
                return py_env, "NEEDS_SELECTION", match_info
    elif external_venv_paths:
        first_ext = external_venv_paths[0]
        label = (
            f"external_venv:{first_ext.parent.name}/{first_ext.name}"
            if first_ext.parent.name
            else f"external_venv:{first_ext.name}"
        )
        return (
            {"kind": "external_venv", "venv_path": str(first_ext)},
            ("NEEDS_SELECTION" if has_python_deps else "AUTO"),
            {"source": "external_venv", "label": label, "matched": 0, "total": 0, "missing": []},
        )

    return (
        {"kind": "host_default"},
        ("NEEDS_SELECTION" if has_python_deps else "AUTO"),
        {
            "source": "host_default",
            "label": "host_default",
            "matched": 0,
            "total": len(requirements),
            "missing": sorted(requirements)[:5],
        },
    )


def _read_bounded_safe(root: Path, rel: str) -> bytes | None:
    try:
        target = jailed(root, rel, False)
        info = os.lstat(target)
        if stat.S_ISLNK(info.st_mode) or info.st_size > MAX_FILE_BYTES:
            return None
        with target.open("rb") as stream:
            return stream.read(MAX_FILE_BYTES)
    except (ValueError, OSError):
        return None


def _parse_hints_from_text(text: str, hints: dict[str, Any]) -> None:
    if hints["uvicorn_target"] is None:
        um = _UVICORN_CMD_RE.search(text)
        if um:
            hints["uvicorn_target"] = um.group(1)
            hints["uvicorn_factory"] = bool(um.group(2))
        elif "uvicorn" in text.lower():
            qm = _UVICORN_QUOTED_TARGET_RE.search(text)
            if qm:
                hints["uvicorn_target"] = qm.group(1)
    if hints["module"] is None:
        for mm in _PY_MODULE_FLAG_RE.finditer(text):
            mod = mm.group(1)
            if mod.lower() not in {"pip", "venv", "pytest", "ruff", "mypy", "uvicorn"}:
                hints["module"] = mod
                break
    if hints["port"] is None:
        pm = _PORT_ARG_RE.search(text)
        if pm:
            p = int(pm.group(1))
            if 1 <= p <= 65535:
                hints["port"] = p
    if hints["host"] is None:
        hm = _HOST_ARG_RE.search(text)
        if hm:
            hints["host"] = hm.group(1)


def extract_launch_script_hints(
    root: Path, project_rel: str, root_files: set[str]
) -> dict[str, Any]:
    """Statically parse root launch scripts (.bat/.ps1/.sh) for port/module/uvicorn hints."""
    hints: dict[str, Any] = {
        "module": None,
        "uvicorn_target": None,
        "uvicorn_factory": False,
        "port": None,
        "host": None,
    }
    for fname in _iter_launch_script_files(root_files):
        rel = fname if project_rel == "." else f"{project_rel}/{fname}"
        raw = _read_bounded_safe(root, rel)
        if not raw:
            continue
        text = _decode_script_text(raw)
        _parse_hints_from_text(text, hints)
        # Follow a single bounded relative Python wrapper script (e.g. `python scripts/launch.py`).
        if hints["uvicorn_target"] is None or hints["port"] is None:
            wm = _PY_SCRIPT_WRAPPER_RE.search(text)
            if wm:
                wrapper_rel = wm.group(1).replace("\\", "/").lstrip("./")
                full_wrapper = wrapper_rel if project_rel == "." else f"{project_rel}/{wrapper_rel}"
                wraw = _read_bounded_safe(root, full_wrapper)
                if wraw:
                    _parse_hints_from_text(_decode_script_text(wraw), hints)
        if hints["port"] is not None and (hints["module"] or hints["uvicorn_target"]):
            break
    return hints
