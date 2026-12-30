"""Validated, shell-free launch argument resolution for hostd managed runtimes.

Note on execution security boundary:
- Direct Python/Node profiles avoid an intermediate command interpreter (`shell=False`).
- Confirmed `package_script` profiles execute `npm`/`pnpm`/`yarn run <script>` via
  `CreateProcess(..., shell=False)` inside the Win32 Job Object and pin the confirmed
  `package.json` script definition with `script_sha256` against silent drift; however,
  package scripts themselves execute project-defined commands under the local OS user
  and are strictly for trusted local developer projects only.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from .discovery import MAX_FILE_BYTES, jailed
from .network_addrs import normalize_bind_address

CONDA_ENV_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
ENV_VAR_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
BLOCKED_ENV_KEYS = frozenset(
    {
        "PATH",
        "PATHEXT",
        "PYTHONPATH",
        "PYTHONHOME",
        "PYTHONSTARTUP",
        "PYTHONUSERBASE",
        "LD_PRELOAD",
        "LD_LIBRARY_PATH",
        "DYLD_INSERT_LIBRARIES",
        "DYLD_LIBRARY_PATH",
        "VIRTUAL_ENV",
        "CONDA_PREFIX",
        "COMSPEC",
        "SYSTEMROOT",
    }
)
SCRIPT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9:._/@-]{0,79}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
SHELL_META_RE = re.compile(r"[&|;<>`]")
VENV_PYTHON_NAME_RE = re.compile(
    r"^python(?:\d+(?:\.\d+)*)?(?:\.exe)?$", re.IGNORECASE
)


@dataclass(frozen=True)
class ManagedProcessIdentity:
    pid: int
    process_started_at: str
    job_name: str


class ProcessManager(Protocol):
    def spawn(self, root: Path, spec: dict) -> ManagedProcessIdentity: ...
    def inspect(self, identity: ManagedProcessIdentity) -> str: ...
    def terminate(self, identity: ManagedProcessIdentity) -> str: ...
    def check_port_available(self, bind_address: str, port: int) -> bool: ...


def _is_regular_file(path: Path) -> bool:
    try:
        info = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x0400:
        return False
    return stat.S_ISREG(info.st_mode)


def _prepend_path(env: dict[str, str], entries: list[Path]) -> None:
    existing = [str(p) for p in entries if p.is_dir()]
    if not existing:
        return
    current = env.get("PATH", "")
    env["PATH"] = os.pathsep.join(existing + ([current] if current else []))


def _read_conda_registry_envs(home: Path) -> list[Path]:
    reg_file = home / ".conda" / "environments.txt"
    if not _is_regular_file(reg_file):
        return []
    try:
        return [
            Path(line.strip())
            for line in reg_file.read_text(encoding="utf-8", errors="ignore").splitlines()
            if line.strip()
        ]
    except OSError:
        return []


def _standard_conda_envs_roots(home: Path) -> list[Path]:
    roots = [
        home / sub / "envs"
        for sub in ("miniconda3", "anaconda3", "miniforge3", "mambaforge", ".conda")
    ]
    if os.name == "nt":
        for env_key in ("LOCALAPPDATA", "ProgramData"):
            raw_base = os.environ.get(env_key)
            if raw_base:
                roots.extend(
                    Path(raw_base) / sub / "envs"
                    for sub in ("miniconda3", "anaconda3", "miniforge3", "mambaforge")
                )
    else:
        roots.append(Path("/opt/conda/envs"))
    return roots


def _iter_conda_env_candidates() -> tuple[list[Path], list[Path]]:
    """Return (direct_env_dirs_from_registry, envs_parent_roots) across PATH and standard installs."""
    home = Path.home()
    direct_envs = _read_conda_registry_envs(home)
    roots: list[Path] = []
    for env_var in ("CONDA_PREFIX", "CONDA_EXE"):
        raw = os.environ.get(env_var)
        if not raw:
            continue
        p = Path(raw)
        if env_var == "CONDA_EXE":
            roots.append(p.parent.parent / "envs")
        elif p.parent.name.lower() == "envs":
            roots.append(p.parent)
        else:
            roots.append(p / "envs")
    for cmd in ("conda", "python"):
        found = shutil.which(cmd)
        if found:
            base = Path(found).resolve().parent
            roots.extend([base / "envs", base.parent / "envs"])
    roots.extend(_standard_conda_envs_roots(home))
    return direct_envs, roots


def _find_conda_env_dir(env_name: str) -> Path | None:
    if not CONDA_ENV_RE.fullmatch(env_name):
        return None
    direct_envs, roots = _iter_conda_env_candidates()
    py_rel = Path("python.exe") if os.name == "nt" else Path("bin/python")
    seen_envs: set[Path] = set()
    for candidate in direct_envs:
        try:
            resolved_cand = candidate.resolve()
        except OSError:
            continue
        if resolved_cand in seen_envs or resolved_cand.name != env_name:
            continue
        seen_envs.add(resolved_cand)
        if _is_regular_file(resolved_cand / py_rel):
            return resolved_cand
    seen_roots: set[Path] = set()
    for envs_root in roots:
        try:
            resolved = envs_root.resolve()
        except OSError:
            continue
        if resolved in seen_roots:
            continue
        seen_roots.add(resolved)
        candidate = resolved / env_name
        if _is_regular_file(candidate / py_rel):
            return candidate
    return None


def _extract_python_env(spec: dict[str, Any]) -> tuple[str, str | None]:
    kind = spec.get("python_env_kind")
    target = spec.get("python_env_target")
    if isinstance(kind, str) and kind:
        return kind, target if isinstance(target, str) else None
    raw = spec.get("python_env")
    if isinstance(raw, dict) and isinstance(raw.get("kind"), str):
        k = raw["kind"]
        if k == "project_venv":
            return k, raw.get("relative_dir")
        if k == "external_venv":
            return k, raw.get("venv_path")
        if k == "conda":
            return k, raw.get("env_name")
        return k, None
    return "host_default", None


def _is_windows_app_alias(path: str) -> bool:
    if os.name != "nt":
        return False
    return "\\microsoft\\windowsapps\\" in os.path.normcase(path)


def _same_executable(candidate: str, current: str) -> bool:
    try:
        if os.path.normcase(os.path.abspath(candidate)) == os.path.normcase(
            os.path.abspath(current)
        ):
            return True
        return os.path.normcase(os.path.realpath(candidate)) == os.path.normcase(
            os.path.realpath(current)
        )
    except OSError:
        return os.path.normcase(candidate) == os.path.normcase(current)


def _iter_path_executables(names: tuple[str, ...]) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for raw_dir in os.environ.get("PATH", "").split(os.pathsep):
        cleaned = raw_dir.strip().strip('"')
        if not cleaned:
            continue
        base = Path(cleaned)
        for name in names:
            cand = base / name
            cand_str = str(cand)
            norm = os.path.normcase(cand_str)
            if norm in seen or _is_windows_app_alias(cand_str):
                continue
            if cand.is_file():
                seen.add(norm)
                found.append(cand_str)
    return found


def _resolve_host_default_python() -> str:
    if not getattr(sys, "frozen", False):
        return sys.executable
    names = ("python.exe", "python") if os.name == "nt" else ("python3", "python")
    saw_windows_alias = False
    for name in names:
        found = shutil.which(name)
        if not found or not os.path.isabs(found):
            continue
        if _is_windows_app_alias(found):
            saw_windows_alias = True
            continue
        if _same_executable(found, sys.executable):
            continue
        return found
    if saw_windows_alias:
        for cand in _iter_path_executables(names):
            if os.path.isabs(cand) and not _same_executable(cand, sys.executable):
                return cand
        local_app = os.environ.get("LOCALAPPDATA")
        if local_app:
            py_root = Path(local_app) / "Programs" / "Python"
            if py_root.is_dir():
                for child in sorted(py_root.iterdir(), reverse=True):
                    exe = child / "python.exe"
                    if _is_regular_file(exe) and not _same_executable(str(exe), sys.executable):
                        return str(exe)
    raise ValueError("PYTHON_ENV_UNAVAILABLE")


def _looks_like_python_env_dir(venv_dir: Path) -> bool:
    if _is_regular_file(venv_dir / "pyvenv.cfg"):
        return True
    if (venv_dir / "conda-meta").is_dir():
        return True
    if os.name == "nt":
        return (venv_dir / "Lib" / "site-packages").is_dir()
    lib_dir = venv_dir / "lib"
    if lib_dir.is_dir():
        try:
            for entry in lib_dir.iterdir():
                if entry.name.startswith("python") and (entry / "site-packages").is_dir():
                    return True
        except OSError:
            pass
    return False


def _validate_external_venv_dir(raw_path: Any) -> Path:
    if (
        not isinstance(raw_path, str)
        or not raw_path.strip()
        or len(raw_path) > 512
        or any(ord(ch) < 32 for ch in raw_path)
    ):
        raise ValueError("INVALID_LAUNCH_PROFILE")
    cleaned = raw_path.strip()
    if cleaned.startswith("\\\\") or cleaned.startswith("//"):
        raise ValueError("UNSAFE_PATH")
    candidate = Path(cleaned)
    if not candidate.is_absolute() or ".." in candidate.parts or candidate.parent == candidate:
        raise ValueError("INVALID_LAUNCH_PROFILE")
    try:
        info = os.lstat(candidate)
    except OSError as exc:
        raise ValueError("PYTHON_ENV_UNAVAILABLE") from exc
    if (
        stat.S_ISLNK(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & 0x0400
        or not stat.S_ISDIR(info.st_mode)
    ):
        raise ValueError("UNSAFE_PATH")
    if not _looks_like_python_env_dir(candidate):
        raise ValueError("PYTHON_ENV_UNAVAILABLE")
    return candidate


def _validate_python_exe_file(py_path: Path) -> Path | None:
    try:
        info = os.lstat(py_path)
    except OSError:
        return None
    if stat.S_ISLNK(info.st_mode):
        try:
            target = Path(os.path.realpath(py_path, strict=True))
            tinfo = os.stat(target)
        except OSError:
            return None
        if not stat.S_ISREG(tinfo.st_mode) or not VENV_PYTHON_NAME_RE.fullmatch(
            target.name
        ):
            return None
        return py_path
    if getattr(info, "st_file_attributes", 0) & 0x0400 or not stat.S_ISREG(
        info.st_mode
    ):
        return None
    return py_path


def _resolve_venv_python(venv_dir: Path) -> Path | None:
    bin_sub = "Scripts" if os.name == "nt" else "bin"
    exe_name = "python.exe" if os.name == "nt" else "python"
    try:
        bin_dir = jailed(venv_dir, bin_sub, True)
        found = _validate_python_exe_file(bin_dir / exe_name)
        if found is not None:
            return found
    except (ValueError, OSError):
        pass
    # Windows Conda-in-prefix `.venv` places `python.exe` at the environment root.
    if os.name == "nt":
        try:
            root_py = jailed(venv_dir, "python.exe", False)
            return _validate_python_exe_file(root_py)
        except (ValueError, OSError):
            return None
    return None


def _apply_venv_env(venv_dir: Path, env: dict[str, str]) -> None:
    env["VIRTUAL_ENV"] = str(venv_dir)
    if (venv_dir / "conda-meta").is_dir():
        env["CONDA_PREFIX"] = str(venv_dir)
        if os.name == "nt":
            _prepend_path(
                env, [venv_dir, venv_dir / "Scripts", venv_dir / "Library" / "bin"]
            )
            return
    _prepend_path(env, [venv_dir / ("Scripts" if os.name == "nt" else "bin")])


def _resolve_project_venv_prefix(
    project: Path, cwd: Path, env_target: str | None, env: dict[str, str]
) -> list[str]:
    if not isinstance(env_target, str) or not env_target or env_target == ".":
        raise ValueError("INVALID_LAUNCH_PROFILE")
    bases = (project,) if ("/" in env_target or cwd == project) else (project, cwd)
    for base in bases:
        try:
            cand_dir = jailed(base, env_target)
        except (ValueError, OSError):
            continue
        resolved_py = _resolve_venv_python(cand_dir)
        if resolved_py is not None:
            _apply_venv_env(cand_dir, env)
            return [str(resolved_py)]
    raise ValueError("PYTHON_ENV_UNAVAILABLE")


def _resolve_python_prefix(
    project: Path, cwd: Path, spec: dict[str, Any], env: dict[str, str]
) -> list[str]:
    env_kind, env_target = _extract_python_env(spec)
    if env_kind == "host_default":
        return [_resolve_host_default_python()]
    if env_kind == "uv":
        uv_exe = shutil.which("uv.exe" if os.name == "nt" else "uv")
        if not uv_exe or not os.path.isabs(uv_exe):
            raise ValueError("PYTHON_ENV_UNAVAILABLE")
        return [uv_exe, "run", "--no-sync", "python"]
    if env_kind == "project_venv":
        return _resolve_project_venv_prefix(project, cwd, env_target, env)
    if env_kind == "external_venv":
        venv_dir = _validate_external_venv_dir(env_target)
        py_path = _resolve_venv_python(venv_dir)
        if py_path is None:
            raise ValueError("PYTHON_ENV_UNAVAILABLE")
        _apply_venv_env(venv_dir, env)
        return [str(py_path)]
    if env_kind == "conda":
        if not isinstance(env_target, str) or not CONDA_ENV_RE.fullmatch(env_target):
            raise ValueError("INVALID_LAUNCH_PROFILE")
        conda_dir = _find_conda_env_dir(env_target)
        if conda_dir is None:
            raise ValueError("PYTHON_ENV_UNAVAILABLE")
        py_path = conda_dir / ("python.exe" if os.name == "nt" else "bin/python")
        env["CONDA_PREFIX"] = str(conda_dir)
        env["CONDA_DEFAULT_ENV"] = env_target
        if os.name == "nt":
            _prepend_path(
                env, [conda_dir, conda_dir / "Scripts", conda_dir / "Library" / "bin"]
            )
        else:
            _prepend_path(env, [conda_dir / "bin"])
        return [str(py_path)]
    raise ValueError("INVALID_LAUNCH_PROFILE")


def _append_unique_dir(dirs: list[Path], seen: set[str], path: Path) -> None:
    try:
        key = os.path.normcase(str(path.resolve()))
    except OSError:
        key = os.path.normcase(str(path))
    if key not in seen:
        seen.add(key)
        dirs.append(path)


def _pm_search_dirs(node_dir: Path, pm: str = "") -> list[Path]:
    dirs: list[Path] = []
    seen: set[str] = set()
    which_names = (f"{pm}.cmd", f"{pm}.exe", pm) if (pm and os.name == "nt") else ((pm,) if pm else ())
    for name in which_names:
        found = shutil.which(name)
        if not found or _is_windows_app_alias(found):
            continue
        p = Path(found).parent
        _append_unique_dir(dirs, seen, p / "node_modules")
        _append_unique_dir(dirs, seen, p.parent / "lib" / "node_modules")
    for env_key in ("NPM_CONFIG_PREFIX", "npm_config_prefix", "PNPM_HOME"):
        raw = os.environ.get(env_key)
        if not raw:
            continue
        p = Path(raw)
        _append_unique_dir(dirs, seen, p / "node_modules")
        if os.name != "nt":
            _append_unique_dir(dirs, seen, p / "lib" / "node_modules")
    if os.name == "nt":
        if os.environ.get("APPDATA"):
            _append_unique_dir(dirs, seen, Path(os.environ["APPDATA"]) / "npm" / "node_modules")
        _append_unique_dir(dirs, seen, node_dir / "node_modules")
        return dirs
    for cand in (
        node_dir / "node_modules",
        node_dir.parent / "lib" / "node_modules",
        Path("/usr/local/lib/node_modules"),
        Path("/usr/lib/node_modules"),
        Path("/usr/share/nodejs"),
    ):
        _append_unique_dir(dirs, seen, cand)
    return dirs


def _locate_native_pnpm() -> str | None:
    if os.name != "nt":
        return None
    native = shutil.which("pnpm.exe")
    if (
        native
        and os.path.isabs(native)
        and not _is_windows_app_alias(native)
        and native.lower().endswith(".exe")
    ):
        return native
    candidates: list[Path] = []
    if os.environ.get("PNPM_HOME"):
        candidates.append(Path(os.environ["PNPM_HOME"]) / "pnpm.exe")
    if os.environ.get("LOCALAPPDATA"):
        candidates.append(Path(os.environ["LOCALAPPDATA"]) / "pnpm" / "pnpm.exe")
    for cand in candidates:
        if _is_regular_file(cand):
            return str(cand)
    return None


def _locate_pm_command(pm: str) -> list[str]:
    node_exe = shutil.which("node.exe" if os.name == "nt" else "node")
    if not node_exe or not os.path.isabs(node_exe):
        raise ValueError("EXECUTABLE_UNAVAILABLE")
    if pm not in {"npm", "pnpm", "yarn"}:
        raise ValueError("INVALID_LAUNCH_PROFILE")
    if pm == "pnpm":
        native_pnpm = _locate_native_pnpm()
        if native_pnpm is not None:
            return [native_pnpm]
    direct_scripts = {
        "npm": (Path("npm/bin/npm-cli.js"),),
        "pnpm": (Path("pnpm/bin/pnpm.cjs"), Path("pnpm/bin/pnpm.js")),
        "yarn": (Path("yarn/bin/yarn.js"),),
    }[pm]
    corepack_scripts = {
        "npm": (),
        "pnpm": (Path("corepack/dist/pnpm.js"),),
        "yarn": (Path("corepack/dist/yarn.js"),),
    }[pm]
    search_dirs = _pm_search_dirs(Path(node_exe).resolve().parent, pm)
    # Always prefer real installed package manager CLIs across ALL prefixes before Corepack.
    for rel in direct_scripts:
        for base in search_dirs:
            cli = base / rel
            if cli.is_file():
                return [node_exe, str(cli)]
    if os.name != "nt":
        native_posix = shutil.which(pm)
        if (
            native_posix
            and os.path.isabs(native_posix)
            and "corepack" not in os.path.realpath(native_posix).lower()
        ):
            return [native_posix]
    for rel in corepack_scripts:
        for base in search_dirs:
            cli = base / rel
            if cli.is_file():
                return [node_exe, str(cli)]
    raise ValueError("PACKAGE_MANAGER_UNAVAILABLE")


def _extract_flag_port(tokens: list[str], start_idx: int = 1) -> int | None:
    for idx, tok in enumerate(tokens[start_idx:], start=start_idx):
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


def _explicit_vite_port(script_cmd: str) -> int | None:
    if SHELL_META_RE.search(script_cmd):
        return None
    tokens = script_cmd.strip().split()
    if not tokens or tokens[0] != "vite":
        return None
    return _extract_flag_port(tokens, 1)


def _explicit_script_port(script_cmd: str) -> tuple[str | None, int | None]:
    """Return (framework_runner, explicit_port) for known shell-free dev server CLIs."""
    if SHELL_META_RE.search(script_cmd):
        return None, None
    tokens = script_cmd.strip().split()
    if not tokens:
        return None, None
    if tokens[0] == "vite":
        return "vite", _extract_flag_port(tokens, 1)
    if len(tokens) >= 2 and tokens[0] == "vue-cli-service" and tokens[1] == "serve":
        return "vue-cli", _extract_flag_port(tokens, 2)
    if len(tokens) >= 2 and tokens[0] == "next" and tokens[1] == "dev":
        return "next", _extract_flag_port(tokens, 2)
    return None, None


def _resolve_package_script(
    cwd: Path, spec: dict[str, Any], address: str, port: int, env: dict[str, str]
) -> list[str]:
    pm = str(spec.get("executable", "")).casefold()
    script_name = spec.get("script_name")
    expected_sha = spec.get("script_sha256")
    if (
        pm not in {"npm", "pnpm", "yarn"}
        or not isinstance(script_name, str)
        or not SCRIPT_NAME_RE.fullmatch(script_name)
        or not isinstance(expected_sha, str)
        or not SHA256_RE.fullmatch(expected_sha)
    ):
        raise ValueError("INVALID_LAUNCH_PROFILE")
    try:
        pkg_path = jailed(cwd, "package.json", False)
        if os.lstat(pkg_path).st_size > MAX_FILE_BYTES:
            raise ValueError("SCRIPT_CHANGED_RECONFIRM_REQUIRED")
        doc = json.loads(pkg_path.read_bytes().decode("utf-8-sig"))
    except ValueError:
        raise
    except OSError as exc:
        raise ValueError("SCRIPT_CHANGED_RECONFIRM_REQUIRED") from exc
    scripts = doc.get("scripts") if isinstance(doc, dict) else None
    raw_cmd = scripts.get(script_name) if isinstance(scripts, dict) else None
    if not isinstance(raw_cmd, str) or not raw_cmd.strip():
        raise ValueError("SCRIPT_CHANGED_RECONFIRM_REQUIRED")
    actual_sha = hashlib.sha256(raw_cmd.strip().encode("utf-8")).hexdigest()
    if actual_sha != expected_sha:
        raise ValueError("SCRIPT_CHANGED_RECONFIRM_REQUIRED")

    runner, explicit_port = _explicit_script_port(raw_cmd)
    if explicit_port is not None and explicit_port != port:
        raise ValueError("INVALID_LAUNCH_PROFILE")

    pm_argv = _locate_pm_command(pm)
    if any("corepack" in part.lower() for part in pm_argv):
        env.setdefault("COREPACK_ENABLE_DOWNLOAD_PROMPT", "0")
    argv = [*pm_argv, "run", script_name]
    extra = _framework_script_extra_args(
        runner, address, port, explicit_port, _validated_extra_args(spec.get("extra_args"))
    )
    if extra:
        argv.extend(["--", *extra] if pm == "npm" else extra)
    env["BROWSER"] = "none"
    return argv


def _framework_script_extra_args(
    runner: str | None,
    address: str,
    port: int,
    explicit_port: int | None,
    user_extra: list[str],
) -> list[str]:
    if runner == "vite":
        extra = ["--host", address]
        if explicit_port is None:
            extra.extend(["--port", str(port)])
        extra.append("--strictPort")
        return [*extra, *user_extra]
    if runner == "vue-cli":
        extra = ["--host", address]
        if explicit_port is None:
            extra.extend(["--port", str(port)])
        return [*extra, *user_extra]
    if runner == "next":
        extra = ["-H", address]
        if explicit_port is None:
            extra.extend(["-p", str(port)])
        return [*extra, *user_extra]
    return user_extra


def _validated_extra_args(raw: Any) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, (list, tuple)) or len(raw) > 16:
        raise ValueError("INVALID_LAUNCH_PROFILE")
    out: list[str] = []
    for item in raw:
        if (
            not isinstance(item, str)
            or not item
            or len(item) > 256
            or any(ord(ch) < 32 for ch in item)
            or SHELL_META_RE.search(item)
        ):
            raise ValueError("INVALID_LAUNCH_PROFILE")
        out.append(item)
    return out


def _apply_user_env_vars(raw: Any, env: dict[str, str]) -> None:
    if raw is None:
        return
    pairs: list[tuple[Any, Any]]
    if isinstance(raw, dict):
        pairs = list(raw.items())
    elif isinstance(raw, (list, tuple)):
        pairs = []
        for item in raw:
            if not isinstance(item, (list, tuple)) or len(item) != 2:
                raise ValueError("INVALID_LAUNCH_PROFILE")
            pairs.append((item[0], item[1]))
    else:
        raise ValueError("INVALID_LAUNCH_PROFILE")
    if len(pairs) > 32:
        raise ValueError("INVALID_LAUNCH_PROFILE")
    for k, v in pairs:
        if (
            not isinstance(k, str)
            or not isinstance(v, str)
            or not ENV_VAR_KEY_RE.fullmatch(k)
            or k.upper().startswith("AOF_")
            or k.upper() in BLOCKED_ENV_KEYS
            or len(v) > 1024
            or any(ch in v for ch in ("\x00", "\r", "\n"))
        ):
            raise ValueError("INVALID_LAUNCH_PROFILE")
        env[k] = v


def _verify_project_module_exists(cwd: Path, module: str, *, require_main: bool = False) -> None:
    module_path = module.replace(".", "/")
    candidates = (
        (module_path + "/__main__.py", module_path + ".py")
        if require_main
        else (module_path + ".py", module_path + "/__init__.py")
    )
    for rel in candidates:
        try:
            jailed(cwd, rel, False)
            return
        except FileNotFoundError:
            continue
    raise ValueError("INVALID_ENTRYPOINT")


def _resolve_direct_argv(
    project: Path,
    cwd: Path,
    program: str,
    args: list[str],
    address: str,
    port: int,
    spec: dict[str, Any],
    env: dict[str, str],
) -> list[str]:
    user_extra = _validated_extra_args(spec.get("extra_args"))
    is_uvicorn = (
        program != "node"
        and args[:2] == ["-m", "uvicorn"]
        and (len(args) == 3 or (len(args) == 4 and args[3] == "--factory"))
    )
    if is_uvicorn:
        module, _, attribute = args[2].partition(":")
        if not all(
            part.isidentifier() for part in (*module.split("."), *attribute.split("."))
        ):
            raise ValueError("INVALID_ENTRYPOINT")
        _verify_project_module_exists(cwd, module)
        py_prefix = _resolve_python_prefix(project, cwd, spec, env)
        reload_flag = ["--reload"] if spec.get("reload") is True else []
        return [*py_prefix, *args, "--host", address, "--port", str(port), *reload_flag, *user_extra]
    if program != "node" and len(args) == 2 and args[0] == "-m":
        module = args[1]
        if not module or not all(part.isidentifier() for part in module.split(".")):
            raise ValueError("INVALID_ENTRYPOINT")
        _verify_project_module_exists(cwd, module, require_main=True)
        py_prefix = _resolve_python_prefix(project, cwd, spec, env)
        return [*py_prefix, "-m", module, *user_extra]
    suffixes = (".js", ".mjs", ".cjs") if program == "node" else (".py",)
    if len(args) != 1 or args[0].startswith("-") or not args[0].endswith(suffixes):
        raise ValueError("INVALID_ENTRYPOINT")
    script = jailed(cwd, args[0], False)
    if program == "node":
        exe = shutil.which("node.exe" if os.name == "nt" else "node")
        if not exe or not os.path.isabs(exe):
            raise ValueError("EXECUTABLE_UNAVAILABLE")
        return [exe, str(script), *user_extra]
    py_prefix = _resolve_python_prefix(project, cwd, spec, env)
    return [*py_prefix, str(script), *user_extra]


def launch(root: Path, spec: dict[str, Any]) -> tuple[Path, list[str], dict[str, str]]:
    port = spec.get("port")
    address = normalize_bind_address(spec.get("bind_address"))
    if (
        spec.get("shell") is not False
        or type(port) is not int
        or not 1 <= port <= 65535
        or address is None
    ):
        raise ValueError("INVALID_LAUNCH_PROFILE")
    project = jailed(root, spec["relative_path"])
    cwd = jailed(project, spec["relative_root"])
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("AOF_")}
    env.update(PORT=str(port), HOST=address, PYTHONUNBUFFERED="1")
    env.setdefault("PYTHONUTF8", "1")
    env.setdefault("PYTHONIOENCODING", "utf-8")
    _apply_user_env_vars(spec.get("env_vars"), env)

    if spec.get("kind") == "package_script":
        argv = _resolve_package_script(cwd, spec, address, port, env)
        return cwd, argv, env

    executable = spec.get("executable")
    args = spec.get("args")
    if (
        not isinstance(executable, str)
        or not isinstance(args, list)
        or not all(isinstance(a, str) for a in args)
    ):
        raise ValueError("INVALID_LAUNCH_PROFILE")
    program = executable.casefold().removesuffix(".exe")
    if program not in {"node", "python", "python3"}:
        raise ValueError("INVALID_LAUNCH_PROFILE")
    argv = _resolve_direct_argv(project, cwd, program, args, address, port, spec, env)
    return cwd, argv, env
