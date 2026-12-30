"""Static security guard for repository Docker Compose manifests, .env bundles, and SSH target parameters."""

from __future__ import annotations

import copy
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
COMPOSE_PROFILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_OCI_COMPONENT = r"[a-z0-9]+(?:[._-][a-z0-9]+)*"
_OCI_IMAGE = rf"(?:{_OCI_COMPONENT}(?::[0-9]{{1,5}})?/)*(?:{_OCI_COMPONENT})(?::[A-Za-z0-9_][A-Za-z0-9_.-]{{0,127}})?"
_OCI_DIGEST = r"[0-9a-f]{64}"
OCI_IMAGE_REF_RE = re.compile(rf"^{_OCI_IMAGE}(?:@sha256:{_OCI_DIGEST})?$")
OCI_DIGEST_LOCKED_REF_RE = re.compile(rf"^{_OCI_IMAGE}@sha256:{_OCI_DIGEST}$")
DIGEST_LOCKED_IMAGE_RE = re.compile(r"^[^@\s]+@sha256:[0-9a-f]{64}$")
INFRA_IMAGE_TOKENS = frozenset(
    {
        "postgres",
        "postgresql",
        "postgis",
        "pgvector",
        "timescaledb",
        "timescaledb-ha",
        "mysql",
        "percona",
        "percona-server",
        "mariadb",
        "redis",
        "redis-stack",
        "redis-stack-server",
        "valkey",
        "dragonfly",
        "mongo",
        "mongodb",
        "minio",
        "qdrant",
        "milvus",
        "weaviate",
        "chroma",
        "chromadb",
        "rabbitmq",
        "elasticsearch",
        "opensearch",
        "clickhouse",
        "meilisearch",
        "neo4j",
        "memcached",
        "nats",
        "kafka",
    }
)
COMPOSE_VAR_INTERP_RE = re.compile(
    r"(?<!\$)\$\{([A-Za-z_][A-Za-z0-9_]*)(?:(:?[?-])([^}]*))?\}"
)
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")


def validate_service_name(name: str) -> str:
    cleaned = name.strip()
    if not SERVICE_NAME_RE.fullmatch(cleaned):
        raise ValueError("Invalid Compose service name")
    return cleaned


def validate_compose_profile(profile: str) -> str:
    cleaned = profile.strip()
    if not COMPOSE_PROFILE_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid Compose profile '{profile}'")
    return cleaned


def validate_image_override_ref(
    image_ref: str, *, require_digest: bool = False
) -> str:
    cleaned = image_ref.strip()
    if not cleaned or len(cleaned) > 384 or not OCI_IMAGE_REF_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid OCI image reference '{image_ref}'")
    if require_digest and not OCI_DIGEST_LOCKED_REF_RE.fullmatch(cleaned):
        raise ValueError(
            f"Protected environment requires a @sha256 digest-locked image override ('{cleaned}')"
        )
    return cleaned


def prepare_overridden_compose(
    yaml_text: str,
    image_overrides: dict[str, str] | None,
    *,
    require_digest: bool = False,
) -> tuple[str, str | None]:
    """Validate image_overrides against base Compose YAML and emit (effective_yaml, minimal_override_yaml)."""
    if not image_overrides:
        return yaml_text, None
    if len(image_overrides) > 32:
        raise ValueError("Too many image_overrides (max 32)")
    try:
        doc = yaml.safe_load(yaml_text)
    except (yaml.YAMLError, RecursionError) as exc:
        raise ValueError("Malformed Docker Compose YAML") from exc
    if not isinstance(doc, dict):
        raise ValueError("Docker Compose root must be a YAML mapping")
    services = doc.get("services")
    if not isinstance(services, dict) or not services:
        raise ValueError("Docker Compose file defines no services")

    cleaned: dict[str, str] = {}
    for raw_svc, raw_img in image_overrides.items():
        svc = validate_service_name(str(raw_svc))
        if svc in cleaned:
            raise ValueError(f"Duplicate service '{svc}' in image_overrides")
        img = validate_image_override_ref(str(raw_img), require_digest=require_digest)
        if svc not in services:
            available = ", ".join(sorted(str(k) for k in services.keys())[:10])
            raise ValueError(
                f"image_overrides service '{svc}' not found in Compose services ({available})"
            )
        if not isinstance(services[svc], dict):
            raise ValueError(f"Service '{svc}' configuration must be a mapping")
        cleaned[svc] = img

    effective_doc = copy.deepcopy(doc)
    override_services: dict[str, dict[str, str]] = {}
    for svc, img in sorted(cleaned.items()):
        effective_doc["services"][svc]["image"] = img
        override_services[svc] = {"image": img}
    override_yaml = yaml.safe_dump({"services": override_services}, sort_keys=False)
    effective_yaml = yaml.safe_dump(effective_doc, sort_keys=False)
    return effective_yaml, override_yaml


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


def _compose_dir_depth(compose_relpath: str | None) -> int:
    if not compose_relpath:
        return 0
    cleaned = validate_compose_relpath(compose_relpath)
    parent_parts = [p for p in PurePosixPath(cleaned).parent.parts if p not in {"", "."}]
    return len(parent_parts)


def _check_volume_source(
    source: str,
    declared_volumes: set[str],
    allowed_prefixes: list[PurePosixPath],
    *,
    base_depth: int = 0,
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
    depth = base_depth
    for part in parts:
        if part == "..":
            depth -= 1
            if depth < 0:
                raise ValueError(f"Relative volume '{source}' escapes repository root")
        else:
            depth += 1
        if part == ".ssh" or part == "docker.sock":
            raise ValueError(f"Forbidden relative mount target '{source}'")


def _validate_top_level_volumes(
    raw_volumes: Any,
    declared_volumes: set[str],
    normalized_prefixes: list[PurePosixPath],
    *,
    base_depth: int = 0,
) -> None:
    if not isinstance(raw_volumes, dict):
        return
    for vcfg in raw_volumes.values():
        if not isinstance(vcfg, dict):
            continue
        driver_opts = vcfg.get("driver_opts")
        if isinstance(driver_opts, dict) and "device" in driver_opts:
            _check_volume_source(
                str(driver_opts["device"]),
                declared_volumes,
                normalized_prefixes,
                base_depth=base_depth,
            )


def _validate_service_security(
    svc_name: str, cfg: dict[str, Any], *, require_digest_locked: bool
) -> None:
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
    if net_mode == "host" or net_mode.startswith(("container:", "service:")):
        raise ValueError(f"Service '{svc_name}' uses forbidden network_mode '{net_mode}'")
    for ns_key in ("pid", "ipc", "uts", "cgroup"):
        if str(cfg.get(ns_key) or "").strip().lower() == "host":
            raise ValueError(f"Service '{svc_name}' uses forbidden {ns_key}: host")
    sec_opts = cfg.get("security_opt") or []
    if isinstance(sec_opts, list):
        for opt in sec_opts:
            lowered = str(opt).lower()
            if "unconfined" in lowered or "disable" in lowered:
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


def _validate_service_volumes(
    svc_name: str,
    cfg: dict[str, Any],
    declared_volumes: set[str],
    normalized_prefixes: list[PurePosixPath],
    *,
    base_depth: int = 0,
) -> None:
    volumes = cfg.get("volumes") or []
    if not isinstance(volumes, list):
        raise ValueError(f"Service '{svc_name}' volumes must be a list")
    for vol in volumes:
        if isinstance(vol, str):
            parts = vol.split(":")
            if len(parts) >= 2:
                _check_volume_source(
                    parts[0], declared_volumes, normalized_prefixes, base_depth=base_depth
                )
        elif isinstance(vol, dict):
            vtype = str(vol.get("type") or "volume").lower()
            src = str(vol.get("source") or "")
            if vtype == "bind" or "/" in src or src.startswith("."):
                _check_volume_source(
                    src, declared_volumes, normalized_prefixes, base_depth=base_depth
                )
        else:
            raise ValueError(f"Unsupported volume entry in service '{svc_name}'")


def validate_repo_compose(
    yaml_text: str,
    entry_service: str,
    allowed_bind_prefixes: list[str] | tuple[str, ...] = (),
    *,
    require_digest_locked: bool = False,
    image_overrides: dict[str, str] | None = None,
    compose_relpath: str | None = None,
) -> dict[str, Any]:
    """Validate a repository Docker Compose YAML manifest against platform security boundaries."""
    base_depth = _compose_dir_depth(compose_relpath)
    if image_overrides:
        yaml_text, _ = prepare_overridden_compose(
            yaml_text, image_overrides, require_digest=require_digest_locked
        )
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
    _validate_top_level_volumes(
        raw_volumes, declared_volumes, normalized_prefixes, base_depth=base_depth
    )

    for svc_name, cfg in services.items():
        validate_service_name(str(svc_name))
        if not isinstance(cfg, dict):
            raise ValueError(f"Service '{svc_name}' configuration must be a mapping")
        _validate_service_security(
            str(svc_name), cfg, require_digest_locked=require_digest_locked
        )
        _validate_service_volumes(
            str(svc_name),
            cfg,
            declared_volumes,
            normalized_prefixes,
            base_depth=base_depth,
        )
    return doc


def _is_relative_bind_source(source: str, *, explicit_bind: bool = False) -> bool:
    src = source.strip().replace("\\", "/")
    if not src or src.startswith("/") or src.startswith("~") or _WINDOWS_DRIVE_RE.match(src):
        return False
    if src in {".", ".."} or "/" in src:
        return True
    return explicit_bind


def _extract_volume_bind(vol: Any) -> tuple[str, str] | None:
    if isinstance(vol, str):
        parts = vol.split(":")
        if len(parts) < 2:
            return None
        src, target = parts[0].strip(), parts[1].strip()
        if _is_relative_bind_source(src):
            return src, target
        return None
    if isinstance(vol, dict):
        vtype = str(vol.get("type") or "volume").strip().lower()
        src = str(vol.get("source") or "").strip()
        target = str(vol.get("target") or "").strip()
        if _is_relative_bind_source(src, explicit_bind=(vtype == "bind")):
            return src, target
    return None


def find_relative_bind_mounts(yaml_text: str) -> list[dict[str, str]]:
    """Return relative host bind mounts declared across Compose services (DooD hazard on LOCAL_COMPOSE)."""
    try:
        doc = yaml.safe_load(yaml_text)
    except (yaml.YAMLError, RecursionError):
        return []
    if not isinstance(doc, dict):
        return []
    services = doc.get("services")
    if not isinstance(services, dict):
        return []
    found: list[dict[str, str]] = []
    for svc_name, cfg in services.items():
        if not isinstance(cfg, dict):
            continue
        volumes = cfg.get("volumes")
        if not isinstance(volumes, list):
            continue
        for vol in volumes:
            bind = _extract_volume_bind(vol)
            if bind is not None:
                found.append(
                    {"service": str(svc_name), "source": bind[0], "target": bind[1]}
                )
    return found


def _parse_env_file_entry(svc_name: str, entry: Any) -> dict[str, Any] | None:
    if isinstance(entry, str):
        raw_path = entry.strip()
        required = True
    elif isinstance(entry, dict):
        raw_path = str(entry.get("path") or "").strip()
        req_val = entry.get("required")
        required = True if req_val is None else bool(req_val)
    else:
        return None
    if not raw_path:
        return None
    match = COMPOSE_VAR_INTERP_RE.fullmatch(raw_path)
    var_name: str | None = None
    default_path: str | None = raw_path
    if match:
        var_name = match.group(1)
        op = match.group(2)
        default_val = (match.group(3) or "").strip()
        default_path = default_val if (op in (":-", "-") and default_val) else None
    else:
        any_var = COMPOSE_VAR_INTERP_RE.search(raw_path)
        if any_var:
            var_name = any_var.group(1)
            default_path = COMPOSE_VAR_INTERP_RE.sub(
                lambda m: (m.group(3) or "").strip() if m.group(2) in (":-", "-") else "",
                raw_path,
            ).strip() or None
    return {
        "service": svc_name,
        "raw_path": raw_path,
        "default_path": default_path,
        "var_name": var_name,
        "required": required,
    }


def find_compose_env_files(yaml_text: str) -> list[dict[str, Any]]:
    """Return services.*.env_file declarations from a Compose YAML document."""
    try:
        doc = yaml.safe_load(yaml_text)
    except (yaml.YAMLError, RecursionError):
        return []
    if not isinstance(doc, dict):
        return []
    services = doc.get("services")
    if not isinstance(services, dict):
        return []
    results: list[dict[str, Any]] = []
    for svc_name, cfg in services.items():
        if not isinstance(cfg, dict):
            continue
        raw_ef = cfg.get("env_file")
        if raw_ef is None:
            continue
        entries = [raw_ef] if isinstance(raw_ef, (str, dict)) else (raw_ef if isinstance(raw_ef, list) else [])
        for entry in entries:
            parsed = _parse_env_file_entry(str(svc_name), entry)
            if parsed is not None:
                results.append(parsed)
    return results


def _service_profiles(svc_cfg: dict[str, Any]) -> set[str]:
    raw = svc_cfg.get("profiles")
    if isinstance(raw, str):
        return {raw.strip()} if raw.strip() else set()
    if isinstance(raw, list):
        return {str(item).strip() for item in raw if str(item).strip()}
    return set()


def _depends_on_targets(svc_cfg: Any) -> list[str]:
    if not isinstance(svc_cfg, dict):
        return []
    dep = svc_cfg.get("depends_on")
    if isinstance(dep, list):
        return [str(x).strip() for x in dep if str(x).strip()]
    if isinstance(dep, dict):
        return [str(k).strip() for k in dep.keys() if str(k).strip()]
    return []


def _collect_transitive_depends(
    services: dict[str, Any], root_service: str
) -> set[str]:
    visited: set[str] = set()
    queue = list(_depends_on_targets(services.get(root_service)))
    while queue:
        cur = queue.pop(0)
        if cur in visited or cur == root_service:
            continue
        visited.add(cur)
        for nxt in _depends_on_targets(services.get(cur)):
            if nxt not in visited:
                queue.append(nxt)
    return visited


def _is_stateful_infra_service(svc_cfg: dict[str, Any]) -> bool:
    if svc_cfg.get("build") is not None:
        return False
    image = str(svc_cfg.get("image") or "").strip().lower()
    if not image:
        return False
    without_digest = image.split("@", 1)[0]
    last_segment = without_digest.rsplit("/", 1)[-1]
    repo_name = last_segment.split(":", 1)[0]
    return repo_name in INFRA_IMAGE_TOKENS


def resolve_infra_bootstrap_services(
    compose_doc: dict[str, Any],
    entry_service: str | None,
    migration_service: str,
    *,
    selected_services: list[str] | tuple[str, ...] = (),
    compose_profiles: list[str] | tuple[str, ...] = (),
    backup_db_service: str | None = None,
) -> list[str]:
    """Identify Compose infrastructure dependency services to start before pre-deploy migration."""
    services = compose_doc.get("services")
    if not isinstance(services, dict) or not services:
        return []
    if selected_services:
        selected_set = {str(s).strip() for s in selected_services if str(s).strip()}
        effective = [str(name) for name in services.keys() if str(name) in selected_set]
    else:
        active_profiles = {str(p).strip() for p in compose_profiles if str(p).strip()}
        effective = [
            str(name)
            for name, cfg in services.items()
            if isinstance(cfg, dict)
            and (
                not _service_profiles(cfg)
                or bool(_service_profiles(cfg) & active_profiles)
            )
        ]
    mig_depends = _collect_transitive_depends(services, migration_service)
    excluded = {s for s in (entry_service, migration_service) if s}
    infra: list[str] = []
    for name in effective:
        if name in excluded:
            continue
        cfg = services.get(name)
        if not isinstance(cfg, dict):
            continue
        if (
            name in mig_depends
            or (backup_db_service is not None and name == backup_db_service)
            or _is_stateful_infra_service(cfg)
        ):
            infra.append(name)
    return infra
