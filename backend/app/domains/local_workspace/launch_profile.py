"""Shell-free launch profile, bind address, environment, and port-override validation."""

from __future__ import annotations

import hashlib
import ipaddress
import re
from typing import Any


from app.core.errors import ServiceError
from app.schemas import local_workspace as schemas

from .ownership import (
    normalize_relative_path as normalize_relative_path,
)
from .state_machine import set_health as set_health
from .state_machine import transition as transition


def _invalid_profile(detail: str | None = None) -> ServiceError:
    return ServiceError(
        422,
        "INVALID_LAUNCH_PROFILE",
        detail or "Expected a direct, shell-free launch profile",
    )


CONDA_ENV_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
SCRIPT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9:._/@-]{0,79}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
SHELL_META_RE = re.compile(r"[&|;<>`]")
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


def _validate_bind_address(raw: Any) -> str:
    if not isinstance(raw, str):
        raise ServiceError(422, "INVALID_ADDRESS", "Expected a valid IPv4 or IPv6 bind address")
    cleaned = raw.strip()
    if not cleaned or len(cleaned) > 64 or "%" in cleaned or "/" in cleaned:
        raise ServiceError(422, "INVALID_ADDRESS", "Expected a valid IPv4 or IPv6 bind address")
    try:
        addr = ipaddress.ip_address(cleaned)
    except ValueError as exc:
        raise ServiceError(422, "INVALID_ADDRESS", "Expected a valid IPv4 or IPv6 bind address") from exc
    if addr.is_multicast:
        raise ServiceError(422, "INVALID_ADDRESS", "Multicast bind addresses are not allowed")
    return str(addr)


def _bind_addrs_conflict(a: str, b: str) -> bool:
    try:
        ip_a = ipaddress.ip_address(a)
        ip_b = ipaddress.ip_address(b)
    except ValueError:
        return a == b
    if isinstance(ip_a, ipaddress.IPv6Address) and ip_a.ipv4_mapped is not None:
        ip_a = ip_a.ipv4_mapped
    if isinstance(ip_b, ipaddress.IPv6Address) and ip_b.ipv4_mapped is not None:
        ip_b = ip_b.ipv4_mapped
    if ip_a.version == ip_b.version:
        wild = "0.0.0.0" if ip_a.version == 4 else "::"
        return str(ip_a) == wild or str(ip_b) == wild or ip_a == ip_b
    return str(ip_a) == "::" or str(ip_b) == "::"


def _validate_extra_args(raw: Any) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list) or len(raw) > 16:
        raise _invalid_profile("Extra CLI arguments must be a list of at most 16 safe arguments")
    out: list[str] = []
    for item in raw:
        if (
            not isinstance(item, str)
            or not item
            or len(item) > 256
            or any(ord(ch) < 32 for ch in item)
            or SHELL_META_RE.search(item)
        ):
            raise _invalid_profile(
                "Extra CLI arguments cannot contain control characters or shell metacharacters (& | ; < > `)"
            )
        out.append(item)
    return tuple(out)


def _validate_env_vars(raw: Any) -> tuple[tuple[str, str], ...]:
    if raw is None:
        return ()
    if not isinstance(raw, dict) or len(raw) > 32:
        raise _invalid_profile("Environment variables must be a mapping of at most 32 entries")
    items: list[tuple[str, str]] = []
    for k, v in sorted(raw.items()):
        if (
            not isinstance(k, str)
            or not isinstance(v, str)
            or not ENV_VAR_KEY_RE.fullmatch(k)
            or k.upper().startswith("AOF_")
            or k.upper() in BLOCKED_ENV_KEYS
        ):
            raise _invalid_profile(
                "Environment variable name is invalid or reserved (PATH/PYTHONPATH/AOF_* cannot be overridden)"
            )
        if len(v) > 1024 or any(ch in v for ch in ("\x00", "\r", "\n")):
            raise _invalid_profile("Environment variable values must be single-line strings (<= 1024 chars)")
        items.append((k, v))
    return tuple(items)


_WIN_ABS_VENV_RE = re.compile(r"^[A-Za-z]:[\\/].+")


def _validate_external_venv_path(raw_path: Any) -> str:
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise _invalid_profile("External virtualenv path is required")
    if len(raw_path) > 512 or any(ord(ch) < 32 for ch in raw_path):
        raise _invalid_profile(
            "External virtualenv path must be an absolute local directory path without '..'"
        )
    cleaned = raw_path.strip()
    if cleaned.startswith("\\\\") or cleaned.startswith("//"):
        raise _invalid_profile(
            "External virtualenv path must be an absolute local directory path without '..'"
        )
    parts = [p for p in re.split(r"[\\/]+", cleaned) if p]
    if ".." in parts:
        raise _invalid_profile(
            "External virtualenv path must be an absolute local directory path without '..'"
        )
    if _WIN_ABS_VENV_RE.fullmatch(cleaned):
        normalized = cleaned.rstrip("\\/")
        if len(normalized) <= 2:
            raise _invalid_profile(
                "External virtualenv path must be an absolute local directory path without '..'"
            )
        return normalized
    if cleaned.startswith("/"):
        normalized = "/" + "/".join(parts)
        if normalized == "/":
            raise _invalid_profile(
                "External virtualenv path must be an absolute local directory path without '..'"
            )
        return normalized
    raise _invalid_profile(
        "External virtualenv path must be an absolute local directory path without '..'"
    )


def _validate_python_env(raw: Any) -> tuple[str | None, str | None]:
    if raw is None:
        return None, None
    if not isinstance(raw, dict):
        raise _invalid_profile()
    env_kind = raw.get("kind")
    if env_kind == "host_default" and set(raw) == {"kind"}:
        return "host_default", None
    if env_kind == "uv" and set(raw) == {"kind"}:
        return "uv", None
    if env_kind == "project_venv" and set(raw) == {"kind", "relative_dir"}:
        rel_dir = normalize_relative_path(raw["relative_dir"])
        if rel_dir == ".":
            raise _invalid_profile(
                "Project virtualenv directory must be a safe relative subdirectory (e.g. .venv)"
            )
        return "project_venv", rel_dir
    if env_kind == "external_venv" and set(raw) == {"kind", "venv_path"}:
        return "external_venv", _validate_external_venv_path(raw["venv_path"])
    if env_kind == "conda" and set(raw) == {"kind", "env_name"}:
        env_name = raw["env_name"]
        if not isinstance(env_name, str) or not env_name.strip():
            raise _invalid_profile("Conda environment name is required")
        if not CONDA_ENV_RE.fullmatch(env_name):
            raise _invalid_profile(
                "Conda environment name must start with a letter or digit and contain only letters, digits, dots, underscores, or hyphens"
            )
        return "conda", env_name
    raise _invalid_profile()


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


def _explicit_script_port(script_cmd: str) -> tuple[str | None, int | None]:
    if re.search(r"[&|;<>`]", script_cmd):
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


def _explicit_vite_port(script_cmd: str) -> int | None:
    runner, port = _explicit_script_port(script_cmd)
    return port if runner == "vite" else None


def classify_port_override(
    profile: dict[str, Any], service_kind: str = "OTHER"
) -> schemas.PortOverrideCapabilityView:
    """Classify framework port-override capability using generic profile structure."""
    downstream = service_kind in {"BACKEND", "FULLSTACK", "AGENT"}
    if not isinstance(profile, dict):
        return schemas.PortOverrideCapabilityView(
            mode="UNSUPPORTED",
            supported=False,
            reason_code="INVALID_LAUNCH_PROFILE",
            downstream_impact_hint=downstream,
        )
    if profile.get("kind") == "package_script":
        script_cmd = str(profile.get("script_command") or "")
        runner, explicit_port = _explicit_script_port(script_cmd)
        if explicit_port is not None:
            return schemas.PortOverrideCapabilityView(
                mode="UNSUPPORTED",
                supported=False,
                reason_code="PORT_FIXED_IN_SCRIPT",
                downstream_impact_hint=downstream,
            )
        if runner == "vite":
            return schemas.PortOverrideCapabilityView(
                mode="CLI_FLAG",
                supported=True,
                reason_code="PORT_OVERRIDE_CLI_VITE",
                downstream_impact_hint=downstream,
            )
        if runner == "vue-cli":
            return schemas.PortOverrideCapabilityView(
                mode="CLI_FLAG",
                supported=True,
                reason_code="PORT_OVERRIDE_CLI_VUE_CLI",
                downstream_impact_hint=downstream,
            )
        if runner == "next":
            return schemas.PortOverrideCapabilityView(
                mode="CLI_FLAG",
                supported=True,
                reason_code="PORT_OVERRIDE_CLI_NEXT",
                downstream_impact_hint=downstream,
            )
        return schemas.PortOverrideCapabilityView(
            mode="ENV_PORT",
            supported=True,
            reason_code="PORT_OVERRIDE_ENV_BEST_EFFORT",
            downstream_impact_hint=downstream,
        )
    executable = str(profile.get("executable") or "").casefold().removesuffix(".exe")
    raw_args = profile.get("args")
    args: list[Any] = raw_args if isinstance(raw_args, list) else []
    if executable in {"python", "python3"} and args[:2] == ["-m", "uvicorn"]:
        return schemas.PortOverrideCapabilityView(
            mode="CLI_FLAG",
            supported=True,
            reason_code="PORT_OVERRIDE_CLI_UVICORN",
            downstream_impact_hint=downstream,
        )
    return schemas.PortOverrideCapabilityView(
        mode="ENV_PORT",
        supported=True,
        reason_code="PORT_OVERRIDE_ENV_BEST_EFFORT",
        downstream_impact_hint=downstream,
    )


def _validate_package_script_profile(
    profile: dict[str, Any],
) -> tuple[str, tuple[str, ...], int, dict[str, Any]]:
    required_keys = {
        "kind",
        "executable",
        "script_name",
        "script_command",
        "script_sha256",
        "port",
        "shell",
    }
    optional_keys = {"bind_address", "extra_args", "env_vars"}
    keys = set(profile)
    if not required_keys <= keys or not keys <= (required_keys | optional_keys):
        raise _invalid_profile()
    executable = profile["executable"]
    script_name = profile["script_name"]
    script_command = profile["script_command"]
    script_sha256 = profile["script_sha256"]
    port = profile["port"]
    if (
        profile["shell"] is not False
        or not isinstance(executable, str)
        or executable.casefold() not in {"npm", "pnpm", "yarn"}
        or not isinstance(script_name, str)
        or not SCRIPT_NAME_RE.fullmatch(script_name)
        or not isinstance(script_command, str)
        or not script_command.strip()
        or len(script_command) > 1024
        or "\x00" in script_command
        or not isinstance(script_sha256, str)
        or not SHA256_RE.fullmatch(script_sha256)
        or type(port) is not int
        or not 1 <= port <= 65535
    ):
        raise _invalid_profile()
    expected_sha = hashlib.sha256(script_command.strip().encode("utf-8")).hexdigest()
    if script_sha256 != expected_sha:
        raise _invalid_profile()
    _, explicit_port = _explicit_script_port(script_command)
    if explicit_port is not None and explicit_port != port:
        raise _invalid_profile(
            "Package script port must match the fixed port declared in the script command"
        )
    bind_addr = (
        _validate_bind_address(profile["bind_address"])
        if profile.get("bind_address") is not None
        else "127.0.0.1"
    )
    extra_args = _validate_extra_args(profile.get("extra_args"))
    env_vars = _validate_env_vars(profile.get("env_vars"))
    return (
        executable.casefold(),
        ("run", script_name),
        port,
        {
            "kind": "package_script",
            "bind_address": bind_addr,
            "python_env_kind": None,
            "python_env_target": None,
            "script_name": script_name,
            "script_sha256": script_sha256,
            "reload": False,
            "extra_args": extra_args,
            "env_vars": env_vars,
        },
    )


def validate_launch_profile_full(
    profile: dict[str, Any],
) -> tuple[str, tuple[str, ...], int, dict[str, Any]]:
    """Validate direct Python/ASGI/Node or user-confirmed package_script profiles."""
    if not isinstance(profile, dict):
        raise _invalid_profile()
    if profile.get("kind") == "package_script":
        return _validate_package_script_profile(profile)
    keys = set(profile)
    required = {"executable", "args", "port", "shell"}
    optional = {"kind", "python_env", "bind_address", "reload", "extra_args", "env_vars"}
    if not required <= keys or not keys <= (required | optional):
        raise _invalid_profile()
    if "kind" in profile and profile["kind"] != "direct":
        raise _invalid_profile()
    executable, args, port = profile["executable"], profile["args"], profile["port"]
    if (
        profile["shell"] is not False
        or not isinstance(executable, str)
        or not isinstance(args, list)
        or not args
        or type(port) is not int
        or not 1 <= port <= 65535
    ):
        raise _invalid_profile()
    program = executable.casefold().removesuffix(".exe")
    env_kind, env_target = _validate_python_env(profile.get("python_env"))
    if program == "node" and env_kind is not None:
        raise _invalid_profile()
    bind_addr = (
        _validate_bind_address(profile["bind_address"])
        if profile.get("bind_address") is not None
        else "127.0.0.1"
    )
    reload_raw = profile.get("reload", False)
    if type(reload_raw) is not bool:
        raise _invalid_profile("reload must be a boolean")
    extra_args = _validate_extra_args(profile.get("extra_args"))
    env_vars = _validate_env_vars(profile.get("env_vars"))
    if program in {"python", "python3"} and args[:2] == ["-m", "uvicorn"]:
        valid_len = len(args) == 3 or (len(args) == 4 and args[3] == "--factory")
        if not valid_len or not isinstance(args[2], str):
            raise _invalid_profile(
                "Uvicorn entrypoint must be in 'module:app' format (e.g. app.main:app)"
            )
        module, _, attribute = args[2].partition(":")
        if not all(
            part.isidentifier() for part in (*module.split("."), *attribute.split("."))
        ):
            raise _invalid_profile(
                "Uvicorn entrypoint must be in 'module:app' format (e.g. app.main:app)"
            )
    elif program in {"python", "python3"} and len(args) == 2 and args[0] == "-m":
        if not isinstance(args[1], str) or not args[1] or not all(
            part.isidentifier() for part in args[1].split(".")
        ):
            raise _invalid_profile(
                "Python module entrypoint must be a valid dotted module name (e.g. app.server)"
            )
    else:
        suffixes = {
            "node": (".js", ".mjs", ".cjs"),
            "python": (".py",),
            "python3": (".py",),
        }
        if len(args) != 1 or not isinstance(args[0], str):
            raise _invalid_profile(
                "Script entrypoint must be a relative file path matching the selected runtime"
            )
        script = normalize_relative_path(args[0])
        if script.startswith("-") or not script.endswith(suffixes.get(program, ())):
            raise _invalid_profile(
                "Script entrypoint must be a relative file path matching the selected runtime"
            )
        args = [script]
    return (
        executable,
        tuple(args),
        port,
        {
            "kind": "direct",
            "bind_address": bind_addr,
            "python_env_kind": env_kind,
            "python_env_target": env_target,
            "script_name": None,
            "script_sha256": None,
            "reload": reload_raw,
            "extra_args": extra_args,
            "env_vars": env_vars,
        },
    )


def validate_launch_profile(
    profile: dict[str, Any],
) -> tuple[str, tuple[str, ...], int]:
    """Accept direct Python/ASGI/Node or confirmed package_script profiles, never a shell string."""
    executable, args, port, _ = validate_launch_profile_full(profile)
    return executable, args, port


def _overall_workspace_status(
    total: int,
    confirmed: int,
    counts: dict[str, int],
    unhealthy: int,
) -> str:
    if total == 0:
        return "UNCONFIGURED"
    if confirmed == 0:
        return "NEEDS_CONFIRMATION"
    if counts["STARTING"] > 0:
        return "STARTING"
    if counts["STOPPING"] > 0:
        return "STOPPING"
    running = counts["RUNNING"]
    if running == total:
        return "DEGRADED" if unhealthy > 0 else "RUNNING"
    if running > 0:
        return "DEGRADED" if unhealthy > 0 else "PARTIAL"
    if counts["UNKNOWN"] > 0:
        return "UNKNOWN"
    return "FAILED" if counts["FAILED"] > 0 else "STOPPED"


def _endpoint_url(lease: schemas.LeaseView) -> str:
    raw = lease.bind_address
    if raw == "0.0.0.0":
        raw = "127.0.0.1"
    elif raw == "::":
        raw = "::1"
    host = f"[{raw}]" if ":" in raw else raw
    return f"http://{host}:{lease.port}"

