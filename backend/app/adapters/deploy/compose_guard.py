"""Static security guard for repository Docker Compose manifests, .env bundles, and SSH target parameters."""

from __future__ import annotations

from pathlib import PurePosixPath
import re
from typing import Any

import yaml  # type: ignore[import-untyped]

ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
FORBIDDEN_ENV_KEYS = frozenset(
    {
        "PATH",
        "LD_PRELOAD",
        "LD_LIBRARY_PATH",
        "DOCKER_HOST",
        "DOCKER_CONTEXT",
        "DOCKER_CONFIG",
        "COMPOSE_FILE",
        "COMPOSE_PROJECT_NAME",
    }
)
FORBIDDEN_CAPS = frozenset(
    {
        "ALL",
        "SYS_ADMIN",
        "SYS_MODULE",
        "SYS_RAWIO",
        "SYS_PTRACE",
        "SYS_BOOT",
        "MAC_ADMIN",
        "MAC_OVERRIDE",
        "BPF",
        "DAC_READ_SEARCH",
        "NET_ADMIN",
    }
)
FORBIDDEN_HOST_PREFIXES = (
    "/var/run/docker.sock",
    "/run/docker.sock",
    "/etc",
    "/root",
    "/proc",
    "/sys",
    "/dev",
    "/boot",
    "/var/jenkins_home",
)
SSH_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,253}$")
SSH_USER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,63}$")
SERVICE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,119}$")
DIGEST_LOCKED_IMAGE_RE = re.compile(r"^[^@\s]+@sha256:[0-9a-f]{64}$")


def validate_service_name(name: str) -> str:
    cleaned = name.strip()
    if not SERVICE_NAME_RE.fullmatch(cleaned):
        raise ValueError("Invalid Compose service name")
    return cleaned


def validate_compose_relpath(path: str) -> str:
    cleaned = path.strip().replace("\\", "/")
    if (
        not cleaned
        or cleaned.startswith("/")
        or "\x00" in cleaned
        or any(part in {"", ".", ".."} for part in cleaned.split("/"))
    ):
        raise ValueError("compose_file must be a safe relative repository path")
    return cleaned


def validate_probe_path(path: str | None) -> str | None:
    if path is None:
        return None
    cleaned = path.strip()
    if not cleaned:
        return None
    if (
        not cleaned.startswith("/")
        or len(cleaned) > 255
        or any(ord(ch) <= 32 or ch in "'\"`\\$" for ch in cleaned)
    ):
        raise ValueError("Probe path must start with '/' and contain safe URL characters")
    return cleaned


def validate_remote_dir(path: str) -> str:
    cleaned = path.strip()
    norm = PurePosixPath(cleaned)
    if (
        not cleaned.startswith("/")
        or ".." in norm.parts
        or str(norm) in {"/", "/etc", "/root", "/bin", "/usr", "/var", "/proc", "/sys"}
        or any(ord(ch) <= 32 or ch in "'\"`\\$;|&" for ch in cleaned)
    ):
        raise ValueError("remote_deploy_dir must be a safe absolute Linux directory path")
    return str(norm)


def validate_ssh_target(host: str, user: str, known_hosts: str) -> tuple[str, str, str]:
    h = host.strip()
    u = user.strip()
    kh = known_hosts.strip()
    if not SSH_HOST_RE.fullmatch(h) or h.startswith("-"):
        raise ValueError("Invalid SSH host")
    if not SSH_USER_RE.fullmatch(u):
        raise ValueError("Invalid SSH username")
    if not kh or "\x00" in kh or not any(
        line.strip() and not line.strip().startswith("#") for line in kh.splitlines()
    ):
        raise ValueError("ssh_known_hosts is required for StrictHostKeyChecking")
    return h, u, kh + "\n"


def normalize_bind_prefixes(prefixes: list[str] | tuple[str, ...]) -> list[str]:
    result: list[str] = []
    for raw in prefixes:
        cleaned = raw.strip().replace("\\", "/")
        if not cleaned.startswith("/") or ".." in PurePosixPath(cleaned).parts:
            raise ValueError(f"Allowed bind prefix '{raw}' must be a normalized absolute path")
        norm = str(PurePosixPath(cleaned))
        if norm == "/" or any(
            norm == bad or norm.startswith(bad + "/") for bad in FORBIDDEN_HOST_PREFIXES
        ):
            raise ValueError(f"Bind prefix '{norm}' targets a protected system path")
        if norm not in result:
            result.append(norm)
    return result


def validate_env_vars(env_vars: dict[str, str]) -> dict[str, str]:
    if len(env_vars) > 256:
        raise ValueError("Too many environment variables (max 256)")
    cleaned: dict[str, str] = {}
    for key, value in env_vars.items():
        k = key.strip()
        if not ENV_KEY_RE.fullmatch(k):
            raise ValueError(f"Invalid environment variable key '{key}'")
        if k.upper() in FORBIDDEN_ENV_KEYS:
            raise ValueError(f"Environment variable '{k}' is reserved and cannot be overridden")
        if not isinstance(value, str) or "\x00" in value or len(value) > 32768:
            raise ValueError(f"Invalid value for environment variable '{k}'")
        cleaned[k] = value
    return dict(sorted(cleaned.items()))


def format_dotenv(env_vars: dict[str, str]) -> str:
    validated = validate_env_vars(env_vars)
    lines: list[str] = []
    for key, value in validated.items():
        escaped = (
            value.replace("\\", "\\\\")
            .replace('"', '\\"')
            .replace("$", "\\$")
            .replace("\r", "")
            .replace("\n", "\\n")
        )
        lines.append(f'{key}="{escaped}"')
    return "\n".join(lines) + ("\n" if lines else "")


def _check_volume_source(
    source: str, declared_volumes: set[str], allowed_prefixes: list[PurePosixPath]
) -> None:
    src = source.strip().replace("\\", "/")
    if not src:
        raise ValueError("Empty volume source in Compose file")
    if "${" in src or "$" in src:
        raise ValueError(f"Variable-interpolated host volume source '{source}' is not allowed")
    # Named volume (no slash and not '.' or '..')
    if "/" not in src and src not in {".", ".."} and not src.startswith("~"):
        return
    if src.startswith("~"):
        raise ValueError(f"Home-relative bind mount '{source}' is not allowed")
    if src.startswith("/"):
        norm = PurePosixPath(src)
        if ".." in norm.parts:
            raise ValueError(f"Path traversal in bind mount '{source}'")
        norm_str = str(norm)
        if (
            "docker.sock" in norm_str
            or "/.ssh" in norm_str
            or any(
                norm_str == bad or norm_str.startswith(bad + "/")
                for bad in FORBIDDEN_HOST_PREFIXES
            )
        ):
            raise ValueError(f"Protected host path '{norm_str}' is forbidden in Compose volumes")
        if not any(norm == p or norm.is_relative_to(p) for p in allowed_prefixes):
            raise ValueError(
                f"Host bind mount '{norm_str}' is not under environment allowed_bind_prefixes"
            )
        return
    # Relative path inside checked-out project directory
    parts = [p for p in src.split("/") if p not in {"", "."}]
    depth = 0
    for part in parts:
        if part == "..":
            depth -= 1
            if depth < 0:
                raise ValueError(f"Relative volume '{source}' escapes repository root")
        else:
            depth += 1
        if part == ".ssh" or part == "docker.sock":
            raise ValueError(f"Forbidden relative mount target '{source}'")


def validate_repo_compose(
    yaml_text: str,
    entry_service: str,
    allowed_bind_prefixes: list[str] | tuple[str, ...] = (),
    *,
    require_digest_locked: bool = False,
) -> dict[str, Any]:
    """Validate a repository Docker Compose YAML manifest against platform security boundaries."""
    entry = validate_service_name(entry_service)
    normalized_prefixes = [
        PurePosixPath(p) for p in normalize_bind_prefixes(allowed_bind_prefixes)
    ]
    try:
        doc = yaml.safe_load(yaml_text)
    except (yaml.YAMLError, RecursionError) as exc:
        raise ValueError("Malformed Docker Compose YAML") from exc
    if not isinstance(doc, dict):
        raise ValueError("Docker Compose root must be a YAML mapping")
    services = doc.get("services")
    if not isinstance(services, dict) or not services:
        raise ValueError("Docker Compose file defines no services")
    if entry not in services:
        available = ", ".join(sorted(str(k) for k in services.keys())[:10])
        raise ValueError(
            f"entry_service '{entry}' not found in Compose services ({available})"
        )
    raw_volumes = doc.get("volumes")
    declared_volumes = set(raw_volumes.keys()) if isinstance(raw_volumes, dict) else set()
    if isinstance(raw_volumes, dict):
        for _vname, vcfg in raw_volumes.items():
            if isinstance(vcfg, dict):
                driver_opts = vcfg.get("driver_opts")
                if isinstance(driver_opts, dict) and "device" in driver_opts:
                    _check_volume_source(
                        str(driver_opts["device"]), declared_volumes, normalized_prefixes
                    )

    for svc_name, cfg in services.items():
        validate_service_name(str(svc_name))
        if not isinstance(cfg, dict):
            raise ValueError(f"Service '{svc_name}' configuration must be a mapping")
        if require_digest_locked:
            if cfg.get("build") is not None:
                raise ValueError(
                    f"Protected REPO_COMPOSE service '{svc_name}' forbids mutable build directive"
                )
            image_ref = str(cfg.get("image") or "").strip()
            if not DIGEST_LOCKED_IMAGE_RE.fullmatch(image_ref):
                raise ValueError(
                    f"Protected REPO_COMPOSE service '{svc_name}' requires a @sha256 digest-locked image"
                )
        if cfg.get("privileged") is True:
            raise ValueError(f"Service '{svc_name}' sets forbidden privileged: true")
        net_mode = str(cfg.get("network_mode") or "").strip().lower()
        if net_mode == "host" or net_mode.startswith("container:") or net_mode.startswith("service:"):
            raise ValueError(f"Service '{svc_name}' uses forbidden network_mode '{net_mode}'")
        for ns_key in ("pid", "ipc", "uts", "cgroup"):
            if str(cfg.get(ns_key) or "").strip().lower() == "host":
                raise ValueError(f"Service '{svc_name}' uses forbidden {ns_key}: host")
        sec_opts = cfg.get("security_opt") or []
        if isinstance(sec_opts, list):
            for opt in sec_opts:
                if "unconfined" in str(opt).lower() or "disable" in str(opt).lower():
                    raise ValueError(
                        f"Service '{svc_name}' uses forbidden unconfined security_opt"
                    )
        cap_add = cfg.get("cap_add") or []
        if isinstance(cap_add, list):
            for cap in cap_add:
                norm_cap = str(cap).strip().upper().removeprefix("CAP_")
                if norm_cap in FORBIDDEN_CAPS:
                    raise ValueError(
                        f"Service '{svc_name}' requests forbidden capability '{cap}'"
                    )
        if cfg.get("devices"):
            raise ValueError(f"Service '{svc_name}' requests forbidden host devices")
        volumes = cfg.get("volumes") or []
        if not isinstance(volumes, list):
            raise ValueError(f"Service '{svc_name}' volumes must be a list")
        for vol in volumes:
            if isinstance(vol, str):
                parts = vol.split(":")
                if len(parts) >= 2:
                    _check_volume_source(parts[0], declared_volumes, normalized_prefixes)
            elif isinstance(vol, dict):
                vtype = str(vol.get("type") or "volume").lower()
                src = str(vol.get("source") or "")
                if vtype == "bind" or "/" in src or src.startswith("."):
                    _check_volume_source(src, declared_volumes, normalized_prefixes)
            else:
                raise ValueError(f"Unsupported volume entry in service '{svc_name}'")
    return doc
