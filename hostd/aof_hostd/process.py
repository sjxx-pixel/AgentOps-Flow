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

CONDA_ENV_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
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


def _find_conda_env_dir(env_name: str) -> Path | None:
    if not CONDA_ENV_RE.fullmatch(env_name):
        return None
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
        if not found:
            continue
        base = Path(found).resolve().parent
        roots.extend([base / "envs", base.parent / "envs"])
    py_rel = Path("python.exe") if os.name == "nt" else Path("bin/python")
    seen: set[Path] = set()
    for envs_root in roots:
        resolved = envs_root.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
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
        if k == "conda":
            return k, raw.get("env_name")
        return k, None
    return "host_default", None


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


def _resolve_host_default_python() -> str:
    if not getattr(sys, "frozen", False):
        return sys.executable
    names = ("python.exe", "python") if os.name == "nt" else ("python3", "python")
    for name in names:
        found = shutil.which(name)
        if not found or not os.path.isabs(found):
            continue
        if _same_executable(found, sys.executable):
            continue
        return found
    raise ValueError("PYTHON_ENV_UNAVAILABLE")


def _resolve_venv_python(venv_dir: Path) -> Path | None:
    bin_sub = "Scripts" if os.name == "nt" else "bin"
    exe_name = "python.exe" if os.name == "nt" else "python"
    try:
        bin_dir = jailed(venv_dir, bin_sub, True)
    except (ValueError, OSError):
        return None
    py_path = bin_dir / exe_name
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
        if not isinstance(env_target, str) or not env_target or env_target == ".":
            raise ValueError("INVALID_LAUNCH_PROFILE")
        bases = (
            (project,)
            if ("/" in env_target or cwd == project)
            else (project, cwd)
        )
        venv_dir = None
        py_path: Path | None = None
        for base in bases:
            try:
                cand_dir = jailed(base, env_target)
            except (ValueError, OSError):
                continue
            resolved_py = _resolve_venv_python(cand_dir)
            if resolved_py is not None:
                venv_dir = cand_dir
                py_path = resolved_py
                break
        if venv_dir is None or py_path is None:
            raise ValueError("PYTHON_ENV_UNAVAILABLE")
        env["VIRTUAL_ENV"] = str(venv_dir)
        _prepend_path(env, [venv_dir / ("Scripts" if os.name == "nt" else "bin")])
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


def _pm_search_dirs(node_dir: Path) -> list[Path]:
    if os.name == "nt":
        dirs = [node_dir / "node_modules"]
        if os.environ.get("APPDATA"):
            dirs.append(Path(os.environ["APPDATA"]) / "npm" / "node_modules")
        return dirs
    return [
        node_dir / "node_modules",
        node_dir.parent / "lib" / "node_modules",
        Path("/usr/lib/node_modules"),
        Path("/usr/local/lib/node_modules"),
        Path("/usr/share/nodejs"),
    ]


def _locate_pm_command(pm: str) -> list[str]:
    node_exe = shutil.which("node.exe" if os.name == "nt" else "node")
    if not node_exe or not os.path.isabs(node_exe):
        raise ValueError("EXECUTABLE_UNAVAILABLE")
    if pm not in {"npm", "pnpm", "yarn"}:
        raise ValueError("INVALID_LAUNCH_PROFILE")
    if pm == "pnpm":
        native = shutil.which("pnpm.exe" if os.name == "nt" else "pnpm")
        if native and os.path.isabs(native) and (
            os.name != "nt" or native.lower().endswith(".exe")
        ):
            return [native]
    rel_scripts = {
        "npm": (Path("npm/bin/npm-cli.js"),),
        "pnpm": (Path("pnpm/bin/pnpm.cjs"), Path("corepack/dist/pnpm.js")),
        "yarn": (Path("yarn/bin/yarn.js"), Path("corepack/dist/yarn.js")),
    }[pm]
    for base in _pm_search_dirs(Path(node_exe).resolve().parent):
        for rel in rel_scripts:
            cli = base / rel
            if cli.is_file():
                return [node_exe, str(cli)]
    if os.name != "nt":
        native_posix = shutil.which(pm)
        if native_posix and os.path.isabs(native_posix):
            return [native_posix]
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

    argv = [*_locate_pm_command(pm), "run", script_name]
    if runner == "vite":
        extra = ["--host", address]
        if explicit_port is None:
            extra.extend(["--port", str(port)])
        extra.append("--strictPort")
        argv.extend(["--", *extra] if pm == "npm" else extra)
    elif runner == "vue-cli":
        extra = ["--host", address]
        if explicit_port is None:
            extra.extend(["--port", str(port)])
        argv.extend(["--", *extra] if pm == "npm" else extra)
    elif runner == "next":
        extra = ["-H", address]
        if explicit_port is None:
            extra.extend(["-p", str(port)])
        argv.extend(["--", *extra] if pm == "npm" else extra)
    env["BROWSER"] = "none"
    return argv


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
    if program != "node" and args[:2] == ["-m", "uvicorn"] and len(args) == 3:
        module, _, attribute = args[2].partition(":")
        if not all(
            part.isidentifier() for part in (*module.split("."), *attribute.split("."))
        ):
            raise ValueError("INVALID_ENTRYPOINT")
        module_path = module.replace(".", "/")
        try:
            jailed(cwd, module_path + ".py", False)
        except FileNotFoundError:
            jailed(cwd, module_path + "/__init__.py", False)
        py_prefix = _resolve_python_prefix(project, cwd, spec, env)
        return [*py_prefix, *args, "--host", address, "--port", str(port)]
    suffixes = (".js", ".mjs", ".cjs") if program == "node" else (".py",)
    if len(args) != 1 or args[0].startswith("-") or not args[0].endswith(suffixes):
        raise ValueError("INVALID_ENTRYPOINT")
    script = jailed(cwd, args[0], False)
    if program == "node":
        exe = shutil.which("node.exe" if os.name == "nt" else "node")
        if not exe or not os.path.isabs(exe):
            raise ValueError("EXECUTABLE_UNAVAILABLE")
        return [exe, str(script)]
    py_prefix = _resolve_python_prefix(project, cwd, spec, env)
    return [*py_prefix, str(script)]


def launch(root: Path, spec: dict[str, Any]) -> tuple[Path, list[str], dict[str, str]]:
    port, address = spec.get("port"), spec.get("bind_address")
    if (
        spec.get("shell") is not False
        or type(port) is not int
        or not 1 <= port <= 65535
        or address not in ("127.0.0.1", "::1")
    ):
        raise ValueError("INVALID_LAUNCH_PROFILE")
    project = jailed(root, spec["relative_path"])
    cwd = jailed(project, spec["relative_root"])
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("AOF_")}
    env.update(PORT=str(port), HOST=address, PYTHONUNBUFFERED="1")
    env.setdefault("PYTHONUTF8", "1")
    env.setdefault("PYTHONIOENCODING", "utf-8")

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
