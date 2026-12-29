"""Validate confirmed services and reserve their ports without executing host code."""

import hashlib
import ipaddress
import re
from dataclasses import asdict, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.adapters.protocols import RuntimeLaunchSpec
from app.core.config import Settings
from app.core.context import AccessContext
from app.core.db import exec_rowcount, immediate_write_transaction, one, scoped
from app.core.errors import ServiceError, forbidden, missing
from app.core.idempotency import Acceptance, IdempotencyService
from app.domains.audit import append
from app.domains.projects import Projects, load_project, require_operator
from app.models import (
    AuthorizedRoot,
    DevelopmentHost,
    DevelopmentHostCommand,
    DevelopmentRuntime,
    DevelopmentService,
    LocalProjectBinding,
    PortLease,
    Project,
)
from app.models.base import new_id, utcnow
from app.schemas import local_workspace as schemas
from app.schemas.projects import CaptureLocalSnapshotResponse, ProjectCreate

from .ownership import (
    assert_no_directory_conflicts,
    evaluate_directory_statuses,
    extract_trusted_directory_identity,
    normalize_relative_path as normalize_relative_path,
)
from .reconciler import disconnected, scrub_knowledge_command_payload
from .runtime_logs import delete_runtime_logs, read_runtime_logs
from .state_machine import TERMINAL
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


class LocalWorkspace:
    def __init__(self, db: Session, artifacts_root: Path | None = None):
        self.db = db
        self.artifacts_root = artifacts_root

    def _lock_service_hierarchy(
        self,
        ctx: AccessContext,
        service_id: str,
        *,
        project_shared: bool = True,
        binding_shared: bool = True,
        service_shared: bool = False,
    ) -> tuple[Project, LocalProjectBinding, DevelopmentService]:
        """Acquire locks in canonical order: Project -> LocalProjectBinding -> DevelopmentService."""
        svc_peek = self.get(ctx, DevelopmentService, service_id)
        bind_peek = self.get(ctx, LocalProjectBinding, svc_peek.binding_id)
        project = load_project(
            self.db, ctx, bind_peek.project_id, lock=True, shared=project_shared
        )
        binding: LocalProjectBinding = one(
            self.db,
            scoped(ctx, LocalProjectBinding)
            .where(LocalProjectBinding.id == bind_peek.id)
            .with_for_update(read=binding_shared)
            .execution_options(populate_existing=True),
        )
        service: DevelopmentService = one(
            self.db,
            scoped(ctx, DevelopmentService)
            .where(DevelopmentService.id == service_id)
            .with_for_update(read=service_shared)
            .execution_options(populate_existing=True),
        )
        if binding.project_id != project.id or service.binding_id != binding.id:
            raise ServiceError(409, "SERVICE_CHANGED", "Service binding changed concurrently")
        return project, binding, service

    def lock_project_resources(self, ctx: AccessContext, project_id: str) -> None:
        """Lock project's local bindings and services in canonical ID order (after Project lock)."""
        binding_ids = list(
            self.db.scalars(
                scoped(ctx, LocalProjectBinding)
                .with_only_columns(LocalProjectBinding.id)
                .where(LocalProjectBinding.project_id == project_id)
                .order_by(LocalProjectBinding.id)
                .with_for_update()
            )
        )
        if binding_ids:
            list(
                self.db.scalars(
                    scoped(ctx, DevelopmentService)
                    .with_only_columns(DevelopmentService.id)
                    .where(DevelopmentService.binding_id.in_(binding_ids))
                    .order_by(DevelopmentService.id)
                    .with_for_update()
                )
            )

    def _confirmed_service(
        self, ctx: AccessContext, service_id: str
    ) -> tuple[DevelopmentHost, RuntimeLaunchSpec]:
        project, binding, service = self._lock_service_hierarchy(
            ctx,
            service_id,
            project_shared=True,
            binding_shared=True,
            service_shared=True,
        )
        if project.status == "ARCHIVED":
            raise ServiceError(
                409, "PROJECT_ARCHIVED", "Archived project cannot start services"
            )
        host: DevelopmentHost = one(
            self.db,
            scoped(ctx, DevelopmentHost)
            .where(DevelopmentHost.id == binding.host_id)
            .with_for_update(read=True)
            .execution_options(populate_existing=True),
        )
        root = self.db.scalar(
            select(AuthorizedRoot)
            .where(
                AuthorizedRoot.workspace_id == ctx.workspace_id,
                AuthorizedRoot.host_id == host.id,
                AuthorizedRoot.id == binding.authorized_root_id,
            )
            .with_for_update(read=True)
            .execution_options(populate_existing=True)
        )
        if root is None:
            raise missing()
        if root.revoked_at is not None:
            raise ServiceError(409, "ROOT_REVOKED", "Authorized Root was revoked")
        if host.status != "ONLINE" or not host.host_fingerprint:
            raise ServiceError(
                409, "HOST_UNAVAILABLE", "An identified online host is required"
            )
        if service.confirmed_by is None or service.confirmed_at is None:
            raise ServiceError(
                409, "SERVICE_UNCONFIRMED", "Confirm the service before launch"
            )
        executable, args, port, meta = validate_launch_profile_full(
            service.launch_profile_json
        )
        return host, RuntimeLaunchSpec(
            host_id=host.id,
            opaque_root_key=root.opaque_root_key,
            relative_path=normalize_relative_path(binding.relative_path),
            service_id=service.id,
            service_version=service.version_no,
            relative_root=normalize_relative_path(service.relative_root),
            executable=executable,
            args=args,
            port=port,
            bind_address=meta["bind_address"],
            kind=meta["kind"] or "direct",
            python_env_kind=meta["python_env_kind"],
            python_env_target=meta["python_env_target"],
            script_name=meta["script_name"],
            script_sha256=meta["script_sha256"],
            reload=bool(meta["reload"]),
            extra_args=meta["extra_args"],
            env_vars=meta["env_vars"],
        )

    def reserve_port(
        self,
        ctx: AccessContext,
        runtime_id: str,
        leased_until: datetime,
        *,
        bind_address: str | None = None,
        override_port: int | None = None,
    ) -> RuntimeLaunchSpec:
        """Reserve in the caller's intent transaction. Never reclaim on timeout alone."""
        require_operator(ctx)
        runtime: DevelopmentRuntime = one(
            self.db,
            scoped(ctx, DevelopmentRuntime)
            .where(DevelopmentRuntime.id == runtime_id)
            .with_for_update()
            .execution_options(populate_existing=True),
        )
        host, spec = self._confirmed_service(ctx, runtime.service_id)
        if runtime.host_id != host.id or runtime.status != "STARTING":
            raise ServiceError(
                409,
                "INVALID_RUNTIME",
                "Expected a starting runtime on the service host",
            )
        if leased_until.utcoffset() is None or leased_until <= utcnow():
            raise ServiceError(
                422, "INVALID_LEASE", "Expected a future port lease expiry"
            )
        effective_bind = _validate_bind_address(
            bind_address if bind_address is not None else spec.bind_address
        )
        if override_port is not None:
            if type(override_port) is not int or not 1 <= override_port <= 65535:
                raise ServiceError(422, "INVALID_PORT", "Expected a valid TCP port")
            if override_port != spec.port:
                service = self.get(ctx, DevelopmentService, runtime.service_id)
                capability = classify_port_override(
                    service.launch_profile_json, service.service_kind
                )
                if not capability.supported:
                    raise ServiceError(
                        422,
                        "PORT_OVERRIDE_UNSUPPORTED",
                        "Launch profile fixes its port and does not support temporary port override",
                    )
                spec = replace(spec, port=override_port)
        spec = replace(spec, bind_address=effective_bind)
        if override_port is not None and runtime.target_port != spec.port:
            runtime.target_port = spec.port
        # Check overlapping leases (e.g. 0.0.0.0 vs 127.0.0.1 or Tailscale IP on the same port).
        existing_leases = list(
            self.db.scalars(
                scoped(ctx, PortLease).where(
                    PortLease.port == spec.port,
                    PortLease.protocol == "tcp",
                    (PortLease.host_id == host.id)
                    | (PortLease.host_fingerprint == host.host_fingerprint),
                )
            )
        )
        for existing in existing_leases:
            if _bind_addrs_conflict(spec.bind_address, existing.bind_address):
                raise ServiceError(
                    409, "PORT_LEASE_CONFLICT", "Host port is already reserved"
                )
        self.db.add(
            PortLease(
                workspace_id=ctx.workspace_id,
                host_id=host.id,
                host_fingerprint=host.host_fingerprint,
                bind_address=spec.bind_address,
                port=spec.port,
                protocol="tcp",
                runtime_id=runtime.id,
                leased_until=leased_until,
            )
        )
        self.db.flush()
        return spec

    def get(
        self, ctx: AccessContext, model: Any, identifier: str, *, lock: bool = False
    ) -> Any:
        query = scoped(ctx, model).where(model.id == identifier)
        return one(self.db, query.with_for_update() if lock else query)

    def _save(self, ctx: AccessContext, row: Any, action: str, view: Any) -> Any:
        self.db.add(row)
        self.db.flush()
        append(self.db, ctx, action, row.__tablename__, row.id)
        result = view.model_validate(row)
        self.db.commit()
        return result

    def _versioned(
        self, ctx: AccessContext, model: Any, identifier: str, version: int
    ) -> Any:
        require_operator(ctx)
        row = self.get(ctx, model, identifier, lock=True)
        if version != row.version_no:
            raise ServiceError(409, "STALE_VERSION", "Resource changed concurrently")
        return row

    def hosts(self, ctx: AccessContext) -> list[schemas.HostView]:
        return [
            schemas.HostView.model_validate(row)
            for row in self.db.scalars(scoped(ctx, DevelopmentHost))
        ]

    def roots(
        self, ctx: AccessContext, host_id: str
    ) -> list[schemas.AuthorizedRootView]:
        query = scoped(ctx, AuthorizedRoot).where(AuthorizedRoot.host_id == host_id)
        return [
            schemas.AuthorizedRootView.model_validate(row)
            for row in self.db.scalars(query)
        ]

    def list_bindings(
        self,
        ctx: AccessContext,
        *,
        project_id: str | None = None,
        host_id: str | None = None,
    ) -> list[schemas.LocalProjectBindingView]:
        query = scoped(ctx, LocalProjectBinding)
        if project_id is not None:
            load_project(self.db, ctx, project_id)
            query = query.where(LocalProjectBinding.project_id == project_id)
        if host_id is not None:
            self.get(ctx, DevelopmentHost, host_id)
            query = query.where(LocalProjectBinding.host_id == host_id)
        rows = list(
            self.db.scalars(
                query.order_by(
                    LocalProjectBinding.created_at.desc(), LocalProjectBinding.id.desc()
                )
            )
        )
        proj_ids = list({r.project_id for r in rows})
        proj_map: dict[str, Project] = (
            {
                p.id: p
                for p in self.db.scalars(
                    scoped(ctx, Project).where(Project.id.in_(proj_ids))
                )
            }
            if proj_ids
            else {}
        )
        views: list[schemas.LocalProjectBindingView] = []
        for row in rows:
            view = schemas.LocalProjectBindingView.model_validate(row)
            proj = proj_map.get(row.project_id)
            if proj is not None:
                view.project_name = proj.name
                view.project_status = proj.status
            views.append(view)
        return views

    def check_directory_conflicts(
        self,
        ctx: AccessContext,
        root_id: str,
        data: schemas.DirectoryConflictCheckRequest,
    ) -> schemas.DirectoryConflictCheckResponse:
        root = self.get(ctx, AuthorizedRoot, root_id)
        host = self.get(ctx, DevelopmentHost, root.host_id)
        cmd_id = str(data.discovery_command_id) if data.discovery_command_id else None
        candidates: list[tuple[str, dict[str, Any] | None]] = []
        for raw_rel in data.relative_paths:
            norm = normalize_relative_path(raw_rel)
            ident = extract_trusted_directory_identity(
                self.db,
                ctx,
                cmd_id,
                host=host,
                root=root,
                relative_path=norm,
            )
            candidates.append((norm, ident))
        statuses = evaluate_directory_statuses(self.db, ctx, host, root, candidates)
        return schemas.DirectoryConflictCheckResponse(statuses=statuses)

    def _enrich_runtime_view(
        self,
        row: DevelopmentRuntime,
        lease: schemas.LeaseView | None,
        configured_port: int | None,
    ) -> schemas.DevelopmentRuntimeView:
        view = schemas.DevelopmentRuntimeView.model_validate(row)
        view.port_lease = lease
        view.configured_port = configured_port
        view.target_port = row.target_port or (lease.port if lease else configured_port)
        view.observed_port = row.observed_port
        view.is_temporary_port = bool(
            view.target_port is not None
            and configured_port is not None
            and view.target_port != configured_port
        )
        return view

    def _latest_runtimes(
        self,
        ctx: AccessContext,
        service_ids: list[str],
        configured_ports: dict[str, int | None] | None = None,
    ) -> dict[str, schemas.DevelopmentRuntimeView]:
        if not service_ids:
            return {}
        rows = list(
            self.db.scalars(
                scoped(ctx, DevelopmentRuntime)
                .where(DevelopmentRuntime.service_id.in_(service_ids))
                .order_by(
                    DevelopmentRuntime.created_at.desc(),
                    DevelopmentRuntime.id.desc(),
                )
            )
        )
        latest: dict[str, DevelopmentRuntime] = {}
        for row in rows:
            if row.service_id not in latest:
                latest[row.service_id] = row
        runtime_ids = [row.id for row in latest.values()]
        leases = {
            lease.runtime_id: schemas.LeaseView.model_validate(lease)
            for lease in self.db.scalars(
                scoped(ctx, PortLease).where(PortLease.runtime_id.in_(runtime_ids))
            )
        }
        port_map = configured_ports or {}
        return {
            service_id: self._enrich_runtime_view(
                row, leases.get(row.id), port_map.get(service_id)
            )
            for service_id, row in latest.items()
        }

    def _summarize_workspace(
        self,
        project_id: str,
        bindings: list[schemas.LocalBindingRuntimeView],
    ) -> schemas.ProjectLocalSummaryView:
        services = [item for binding in bindings for item in binding.services]
        counts = {"RUNNING": 0, "STARTING": 0, "STOPPING": 0, "UNKNOWN": 0, "FAILED": 0}
        healthy = unhealthy = unknown_health = 0
        endpoints: list[str] = []
        for item in services:
            rt = item.latest_runtime
            if not rt:
                continue
            if rt.status in counts:
                counts[rt.status] += 1
            elif rt.status in TERMINAL and rt.failure_reason:
                counts["FAILED"] += 1
            if rt.status == "RUNNING":
                if rt.health_status == "HEALTHY":
                    healthy += 1
                elif rt.health_status == "UNHEALTHY":
                    unhealthy += 1
                else:
                    unknown_health += 1
                if (
                    rt.port_lease
                    and rt.failure_reason
                    not in {
                        "PORT_NOT_LISTENING",
                        "PORT_OVERRIDE_FAILED",
                        "LISTENING_PORT_MISMATCH",
                    }
                    and (
                        rt.observed_port is None
                        or rt.observed_port == rt.port_lease.port
                    )
                ):
                    endpoints.append(_endpoint_url(rt.port_lease))
        confirmed = sum(1 for item in services if item.service.confirmed_at is not None)
        first = bindings[0] if bindings else None
        return schemas.ProjectLocalSummaryView(
            project_id=project_id,
            host_name=first.host_name if first else None,
            host_status=first.host_status if first else None,
            total_services=len(services),
            confirmed_services=confirmed,
            running_services=counts["RUNNING"],
            healthy_services=healthy,
            unhealthy_services=unhealthy,
            unknown_services=unknown_health + counts["UNKNOWN"],
            overall_status=_overall_workspace_status(
                len(services), confirmed, counts, unhealthy
            ),
            active_endpoints=endpoints,
        )

    def _build_binding_views(
        self, ctx: AccessContext, binding_rows: list[LocalProjectBinding]
    ) -> dict[str, list[schemas.LocalBindingRuntimeView]]:
        if not binding_rows:
            return {}
        host_ids = list({row.host_id for row in binding_rows})
        root_ids = list({row.authorized_root_id for row in binding_rows})
        binding_ids = [row.id for row in binding_rows]
        hosts = {
            row.id: row
            for row in self.db.scalars(
                scoped(ctx, DevelopmentHost).where(DevelopmentHost.id.in_(host_ids))
            )
        }
        roots = {
            row.id: row
            for row in self.db.scalars(
                scoped(ctx, AuthorizedRoot).where(AuthorizedRoot.id.in_(root_ids))
            )
        }
        service_rows = list(
            self.db.scalars(
                scoped(ctx, DevelopmentService)
                .where(DevelopmentService.binding_id.in_(binding_ids))
                .order_by(DevelopmentService.service_kind, DevelopmentService.name, DevelopmentService.id)
            )
        )
        configured_ports = {
            row.id: (
                row.launch_profile_json.get("port")
                if isinstance(row.launch_profile_json, dict)
                and isinstance(row.launch_profile_json.get("port"), int)
                else None
            )
            for row in service_rows
        }
        latest = self._latest_runtimes(
            ctx, [row.id for row in service_rows], configured_ports
        )
        by_binding: dict[str, list[schemas.LocalServiceStatusView]] = {}
        for svc in service_rows:
            by_binding.setdefault(svc.binding_id, []).append(
                schemas.LocalServiceStatusView(
                    service=schemas.DevelopmentServiceView.model_validate(svc),
                    latest_runtime=latest.get(svc.id),
                    port_override=classify_port_override(
                        svc.launch_profile_json, svc.service_kind
                    ),
                )
            )
        by_project: dict[str, list[schemas.LocalBindingRuntimeView]] = {}
        for binding in binding_rows:
            host = hosts.get(binding.host_id)
            root = roots.get(binding.authorized_root_id)
            if not host or not root:
                continue
            by_project.setdefault(binding.project_id, []).append(
                schemas.LocalBindingRuntimeView(
                    binding=schemas.LocalProjectBindingView.model_validate(binding),
                    host_name=host.name,
                    host_status=host.status,
                    host_os_family=host.os_family,
                    root_display_label=root.display_label,
                    root_revoked_at=root.revoked_at,
                    services=by_binding.get(binding.id, []),
                )
            )
        return by_project

    def project_workspace(
        self, ctx: AccessContext, project_id: str
    ) -> schemas.ProjectLocalWorkspaceView:
        load_project(self.db, ctx, project_id)
        rows = list(
            self.db.scalars(
                scoped(ctx, LocalProjectBinding)
                .where(LocalProjectBinding.project_id == project_id)
                .order_by(LocalProjectBinding.created_at, LocalProjectBinding.id)
            )
        )
        bindings = self._build_binding_views(ctx, rows).get(project_id, [])
        return schemas.ProjectLocalWorkspaceView(
            project_id=project_id,
            summary=self._summarize_workspace(project_id, bindings),
            bindings=bindings,
        )

    def update_binding_evidence(
        self,
        ctx: AccessContext,
        binding_id: str,
        data: schemas.LocalBindingEvidenceUpdate,
    ) -> schemas.LocalProjectBindingView:
        row = self._versioned(ctx, LocalProjectBinding, binding_id, data.version_no)
        if data.discovery_digest is not None:
            row.discovery_digest = data.discovery_digest
        row.local_stack_evidence_json = data.local_stack_evidence_json
        return self._save(
            ctx, row, "binding.update_evidence", schemas.LocalProjectBindingView
        )

    def update_compose_deps_config(
        self,
        ctx: AccessContext,
        binding_id: str,
        data: schemas.LocalBindingComposeDepsConfigUpdate,
    ) -> schemas.LocalProjectBindingView:
        row = self._versioned(ctx, LocalProjectBinding, binding_id, data.version_no)
        project = load_project(self.db, ctx, row.project_id)
        if project.status == "ARCHIVED":
            raise ServiceError(409, "PROJECT_ARCHIVED", "Archived project is read-only")
        row.compose_deps_config_json = {
            "auto_start": data.auto_start,
            "compose_file": data.compose_file,
            "selected_services": data.selected_services,
        }
        return self._save(
            ctx, row, "binding.update_compose_deps_config", schemas.LocalProjectBindingView
        )

    def _binding_compose_context(
        self, ctx: AccessContext, binding_id: str
    ) -> tuple[LocalProjectBinding, AuthorizedRoot, list[int], list[dict[str, Any]], dict[str, Any]]:
        binding = self.get(ctx, LocalProjectBinding, binding_id)
        project = load_project(self.db, ctx, binding.project_id)
        if project.status == "ARCHIVED":
            raise ServiceError(409, "PROJECT_ARCHIVED", "Archived project is read-only")
        root = self._root(ctx, binding.authorized_root_id)
        host = self.get(ctx, DevelopmentHost, binding.host_id)
        if host.status != "ONLINE":
            raise ServiceError(409, "HOST_OFFLINE", "Development host is currently offline")
        svc_rows = list(
            self.db.scalars(
                scoped(ctx, DevelopmentService).where(
                    DevelopmentService.binding_id == binding.id
                )
            )
        )
        port_set: set[int] = set()
        for svc in svc_rows:
            if isinstance(svc.launch_profile_json, dict):
                raw_port = svc.launch_profile_json.get("port")
                if type(raw_port) is int and 1 <= raw_port <= 65535:
                    port_set.add(raw_port)
        local_ports = sorted(port_set)
        evidence = (
            binding.local_stack_evidence_json
            if isinstance(binding.local_stack_evidence_json, dict)
            else {}
        )
        raw_ext = evidence.get("external_dependencies")
        ext_hints = [x for x in raw_ext if isinstance(x, dict)] if isinstance(raw_ext, list) else []
        saved_cfg = (
            binding.compose_deps_config_json
            if isinstance(binding.compose_deps_config_json, dict)
            else {}
        )
        return binding, root, local_ports, ext_hints, saved_cfg

    def inspect_compose_deps(
        self,
        ctx: AccessContext,
        binding_id: str,
        data: schemas.ComposeDepsInspectInput | None = None,
    ) -> schemas.HostCommandView:
        require_operator(ctx)
        req = data or schemas.ComposeDepsInspectInput()
        binding, root, local_ports, ext_hints, saved_cfg = self._binding_compose_context(
            ctx, binding_id
        )
        compose_file = req.compose_file if req.compose_file is not None else saved_cfg.get("compose_file")
        selected = (
            req.selected_services
            if req.selected_services is not None
            else saved_cfg.get("selected_services")
        )
        cmd = self._command(
            ctx,
            "DISCOVER",
            root,
            {
                "opaque_root_key": root.opaque_root_key,
                "mode": "compose_deps_inspect",
                "relative_path": normalize_relative_path(binding.relative_path),
                "project_id": binding.project_id,
                "binding_id": binding.id,
                "compose_file": compose_file,
                "selected_services": selected,
                "local_service_ports": local_ports,
                "external_hints": ext_hints[:48],
            },
        )
        self.db.flush()
        append(self.db, ctx, "binding.compose_deps_inspect", cmd.__tablename__, cmd.id)
        view = schemas.HostCommandView.model_validate(cmd)
        self.db.commit()
        return view

    def _enqueue_compose_deps_action(
        self,
        ctx: AccessContext,
        binding_id: str,
        action: str,
        req: schemas.ComposeDepsActionInput,
    ) -> schemas.HostCommandView:
        binding, root, local_ports, ext_hints, saved_cfg = self._binding_compose_context(
            ctx, binding_id
        )
        compose_file = req.compose_file if req.compose_file is not None else saved_cfg.get("compose_file")
        services = req.services if req.services is not None else saved_cfg.get("selected_services")
        payload: dict[str, Any] = {
            "opaque_root_key": root.opaque_root_key,
            "relative_path": normalize_relative_path(binding.relative_path),
            "project_id": binding.project_id,
            "binding_id": binding.id,
            "action": action,
            "compose_file": compose_file,
            "services": services,
            "local_service_ports": local_ports,
            "external_hints": ext_hints[:48],
        }
        if (
            isinstance(binding.directory_identity_json, dict)
            and isinstance(binding.directory_identity_json.get("self"), str)
        ):
            payload["expected_directory_self"] = binding.directory_identity_json["self"]
        timeout_sec = 120 if action == "START" else 60
        cmd = DevelopmentHostCommand(
            workspace_id=ctx.workspace_id,
            host_id=root.host_id,
            command_type="COMPOSE_DEPS",
            target_type="AUTHORIZED_ROOT",
            target_id=root.id,
            client_run_token=new_id(),
            payload_json=payload,
            status="PENDING",
            expires_at=utcnow() + timedelta(seconds=timeout_sec),
        )
        self.db.add(cmd)
        self.db.flush()
        append(
            self.db,
            ctx,
            f"binding.compose_deps_{action.lower()}",
            cmd.__tablename__,
            cmd.id,
            {"project_id": binding.project_id, "binding_id": binding.id},
        )
        return schemas.HostCommandView.model_validate(cmd)

    def _run_compose_deps_mutation(
        self,
        ctx: AccessContext,
        binding_id: str,
        action: str,
        idempotency_key: str,
        data: schemas.ComposeDepsActionInput | None = None,
    ) -> schemas.HostCommandView:
        require_operator(ctx)
        req = data or schemas.ComposeDepsActionInput()
        if not idempotency_key:
            with immediate_write_transaction(self.db):
                view = self._enqueue_compose_deps_action(ctx, binding_id, action, req)
                self.db.commit()
            return view
        op = f"POST /bindings/{{id}}/compose-deps/{action.lower()}"

        def accept() -> Acceptance:
            res = self._enqueue_compose_deps_action(ctx, binding_id, action, req)
            return Acceptance(res.id, 202, res.model_dump(mode="json"))

        with immediate_write_transaction(self.db):
            result = IdempotencyService(self.db).execute(
                ctx,
                op,
                idempotency_key,
                op.replace("{id}", binding_id),
                {"compose_file": req.compose_file, "services": req.services},
                {},
                accept,
            )
            self.db.commit()
        return schemas.HostCommandView.model_validate(result.body)

    def start_compose_deps(
        self,
        ctx: AccessContext,
        binding_id: str,
        idempotency_key: str,
        data: schemas.ComposeDepsActionInput | None = None,
    ) -> schemas.HostCommandView:
        return self._run_compose_deps_mutation(ctx, binding_id, "START", idempotency_key, data)

    def stop_compose_deps(
        self,
        ctx: AccessContext,
        binding_id: str,
        idempotency_key: str,
        data: schemas.ComposeDepsActionInput | None = None,
    ) -> schemas.HostCommandView:
        return self._run_compose_deps_mutation(ctx, binding_id, "STOP", idempotency_key, data)

    def check_project_ports(
        self,
        ctx: AccessContext,
        project_id: str,
        bind_address: str = "127.0.0.1",
        *,
        extra_ports: list[int] | None = None,
    ) -> list[schemas.HostCommandView]:
        """Dispatch read-only host port availability checks for all services in a project."""
        require_operator(ctx)
        normalized_bind = _validate_bind_address(bind_address)
        extras = {
            p
            for p in (extra_ports or [])[:16]
            if type(p) is int and 1 <= p <= 65535
        }
        workspace_view = self.project_workspace(ctx, project_id)
        ports_by_root: dict[str, set[int]] = {}
        host_by_root: dict[str, str] = {}
        for item in workspace_view.bindings:
            if item.root_revoked_at is not None or item.host_status != "ONLINE":
                continue
            root_id = item.binding.authorized_root_id
            host_by_root[root_id] = item.binding.host_id
            for svc_status in item.services:
                port = svc_status.service.launch_profile_json.get("port")
                if isinstance(port, int) and 1 <= port <= 65535:
                    ports_by_root.setdefault(root_id, set()).add(port)
            if extras and root_id in ports_by_root:
                ports_by_root[root_id].update(extras)
        leased_by_host: dict[str, list[int]] = {}
        if host_by_root:
            host_ids = list(set(host_by_root.values()))
            for lease in self.db.scalars(
                scoped(ctx, PortLease).where(PortLease.host_id.in_(host_ids))
            ):
                if _bind_addrs_conflict(normalized_bind, lease.bind_address):
                    leased_by_host.setdefault(lease.host_id, []).append(lease.port)
        commands: list[DevelopmentHostCommand] = []
        for root_id, ports in ports_by_root.items():
            root = self._root(ctx, root_id)
            ordered_ports = sorted(ports)
            exclude_ports = sorted(set(leased_by_host.get(root.host_id, [])))[:256]
            for start in range(0, len(ordered_ports), 32):
                cmd = self._command(
                    ctx,
                    "DISCOVER",
                    root,
                    {
                        "opaque_root_key": root.opaque_root_key,
                        "mode": "check_ports",
                        "bind_address": normalized_bind,
                        "ports": ordered_ports[start : start + 32],
                        "exclude_ports": exclude_ports,
                    },
                )
                commands.append(cmd)
        self.db.flush()
        for cmd in commands:
            append(self.db, ctx, "root.check_ports", cmd.__tablename__, cmd.id)
        views = [schemas.HostCommandView.model_validate(c) for c in commands]
        self.db.commit()
        return views

    def project_summaries(
        self, ctx: AccessContext
    ) -> list[schemas.ProjectLocalSummaryView]:
        rows = list(
            self.db.scalars(
                scoped(ctx, LocalProjectBinding).order_by(
                    LocalProjectBinding.created_at, LocalProjectBinding.id
                )
            )
        )
        by_project = self._build_binding_views(ctx, rows)
        return [
            self._summarize_workspace(project_id, bindings)
            for project_id, bindings in by_project.items()
        ]

    def revoke_host(
        self, ctx: AccessContext, host_id: str, version: int
    ) -> schemas.HostView:
        host = self._versioned(ctx, DevelopmentHost, host_id, version)
        host.status = "REVOKED"
        host.credential_hash = host.pairing_token_hash = host.pairing_expires_at = None
        disconnected(self.db, ctx, host)
        return self._save(ctx, host, "host.revoke", schemas.HostView)

    def _host(self, ctx: AccessContext, host_id: str) -> DevelopmentHost:
        host = self.get(ctx, DevelopmentHost, host_id, lock=True)
        if host.status in {"REVOKED", "PENDING_PAIRING"}:
            raise ServiceError(409, "HOST_UNAVAILABLE", "Paired host required")
        return host

    def register(
        self, ctx: AccessContext, host_id: str, data: schemas.AuthorizedRootCreate
    ) -> schemas.AuthorizedRootView:
        require_operator(ctx)
        self._host(ctx, host_id)
        root = AuthorizedRoot(
            workspace_id=ctx.workspace_id, host_id=host_id, **data.model_dump()
        )
        return self._save(ctx, root, "root.register", schemas.AuthorizedRootView)

    def revoke_root(
        self, ctx: AccessContext, root_id: str, version: int
    ) -> schemas.AuthorizedRootView:
        root = self._versioned(ctx, AuthorizedRoot, root_id, version)
        root.revoked_at = utcnow()
        return self._save(ctx, root, "root.revoke", schemas.AuthorizedRootView)

    def update_curation(
        self,
        ctx: AccessContext,
        root_id: str,
        data: schemas.AuthorizedRootCurationUpdate,
    ) -> schemas.AuthorizedRootView:
        root = self._versioned(ctx, AuthorizedRoot, root_id, data.version_no)
        if root.revoked_at:
            raise ServiceError(409, "ROOT_REVOKED", "Authorized Root was revoked")
        excluded: list[str] = []
        for raw in data.excluded_paths:
            norm = normalize_relative_path(raw)
            if norm == ".":
                raise ServiceError(
                    422, "INVALID_RELATIVE_PATH", "Cannot exclude the root directory itself"
                )
            if norm not in excluded:
                excluded.append(norm)
        pinned: list[str] = []
        for raw in data.pinned_roots:
            norm = normalize_relative_path(raw)
            if norm not in pinned:
                pinned.append(norm)
        if len(data.merged_groups) > 64:
            raise ServiceError(422, "VALIDATION_ERROR", "Too many merged groups")
        merged: dict[str, list[str]] = {}
        for target_raw, members_raw in data.merged_groups.items():
            if len(members_raw) > 32:
                raise ServiceError(
                    422, "VALIDATION_ERROR", "Too many members in merged group"
                )
            target = normalize_relative_path(target_raw)
            members: list[str] = []
            for m in members_raw:
                norm_m = normalize_relative_path(m)
                if norm_m not in members:
                    members.append(norm_m)
            merged[target] = members
        root.discovery_curation_json = {
            "excluded_paths": excluded,
            "pinned_roots": pinned,
            "merged_groups": merged,
        }
        return self._save(
            ctx, root, "root.curation.update", schemas.AuthorizedRootView
        )

    def _root(self, ctx: AccessContext, root_id: str) -> AuthorizedRoot:
        root = self.get(ctx, AuthorizedRoot, root_id)
        self._host(ctx, root.host_id)
        root = one(
            self.db,
            scoped(ctx, AuthorizedRoot)
            .where(AuthorizedRoot.id == root_id)
            .with_for_update()
            .execution_options(populate_existing=True),
        )
        if root.revoked_at:
            raise ServiceError(409, "ROOT_REVOKED", "Authorized Root was revoked")
        return root

    def _command(
        self,
        ctx: AccessContext,
        kind: str,
        target: AuthorizedRoot | DevelopmentRuntime,
        payload: dict,
    ) -> DevelopmentHostCommand:
        row = DevelopmentHostCommand(
            workspace_id=ctx.workspace_id,
            host_id=target.host_id,
            command_type=kind,
            target_type="AUTHORIZED_ROOT"
            if isinstance(target, AuthorizedRoot)
            else "DEVELOPMENT_RUNTIME",
            target_id=target.id,
            client_run_token=new_id()
            if isinstance(target, AuthorizedRoot)
            else target.client_run_token,
            payload_json=payload,
            status="PENDING",
            expires_at=utcnow() + timedelta(seconds=60),
        )
        self.db.add(row)
        return row

    def discover(
        self,
        ctx: AccessContext,
        root_id: str,
        depth: int,
        relative_path: str = ".",
        *,
        mode: str = "projects",
    ) -> schemas.HostCommandView:
        require_operator(ctx)
        max_allowed = 4 if mode == "legacy" else 6
        if not 1 <= depth <= max_allowed:
            raise ServiceError(422, "INVALID_DEPTH", "Discovery depth out of bounds")
        root = self._root(ctx, root_id)
        curation = (
            root.discovery_curation_json
            if isinstance(root.discovery_curation_json, dict)
            else {}
        )
        command = self._command(
            ctx,
            "DISCOVER",
            root,
            {
                "opaque_root_key": root.opaque_root_key,
                "max_depth": depth,
                "relative_path": normalize_relative_path(relative_path),
                "mode": mode,
                "excluded_paths": list(curation.get("excluded_paths") or []),
                "pinned_roots": list(curation.get("pinned_roots") or []),
            },
        )
        return self._save(ctx, command, "root.discover", schemas.HostCommandView)

    def queue_knowledge_read(
        self,
        ctx: AccessContext,
        *,
        host_id: str,
        root_id: str,
        relative_path: str,
        allowed_extensions: list[str],
        max_depth: int,
        query: str | None = None,
        item_ids: list[str] | None = None,
        offset: int = 0,
        max_items: int = 50,
        max_bytes: int = 512 * 1024,
        max_item_bytes: int = 32 * 1024,
        test_only: bool = False,
        project_id: str | None = None,
    ) -> schemas.HostCommandView:
        """Enqueue a bounded read-only knowledge file read on a paired ONLINE host's AuthorizedRoot."""
        require_operator(ctx)
        norm_rel = normalize_relative_path(relative_path)
        with immediate_write_transaction(self.db):
            host = self.get(ctx, DevelopmentHost, host_id)
            if host.status != "ONLINE":
                raise ServiceError(409, "HOST_OFFLINE", "Development host is not ONLINE")
            root = self._root(ctx, root_id)
            if root.host_id != host_id:
                raise ServiceError(
                    422,
                    "AUTHORIZED_ROOT_HOST_MISMATCH",
                    "Authorized root does not belong to the specified host",
                )
            payload: dict[str, Any] = {
                "opaque_root_key": root.opaque_root_key,
                "mode": "knowledge_read",
                "relative_path": norm_rel,
                "allowed_extensions": list(allowed_extensions),
                "max_depth": max(0, min(int(max_depth), 4)),
                "query": query,
                "item_ids": item_ids,
                "offset": int(offset),
                "max_items": int(max_items),
                "max_bytes": int(max_bytes),
                "max_item_bytes": int(max_item_bytes),
                "test_only": bool(test_only),
            }
            if project_id:
                payload["project_id"] = str(project_id)
            command = self._command(ctx, "DISCOVER", root, payload)
            return self._save(ctx, command, "root.knowledge_read", schemas.HostCommandView)

    def scrub_knowledge_read_command(
        self,
        ctx: AccessContext,
        *,
        command_id: str,
        reason: str,
    ) -> None:
        """Scrub unconsumed, timed-out, or failed knowledge_read command payloads (F-13)."""
        with immediate_write_transaction(self.db):
            cmd = self.db.scalar(
                scoped(ctx, DevelopmentHostCommand)
                .where(DevelopmentHostCommand.id == command_id)
                .with_for_update()
            )
            if cmd is None or (cmd.payload_json or {}).get("mode") != "knowledge_read":
                self.db.rollback()
                return
            if cmd.status in {"PENDING", "CLAIMED"}:
                cmd.status = "EXPIRED"
                cmd.finished_at = utcnow()
            scrub_knowledge_command_payload(cmd)
            cmd.result_json = {"mode": "knowledge_read", "scrubbed": True, "reason": reason}
            self.db.commit()

    def consume_knowledge_read_result(
        self,
        ctx: AccessContext,
        *,
        command_id: str,
        host_id: str,
        root_id: str,
    ) -> dict[str, Any]:
        """Re-verify host/root authorization, validate mode=knowledge_read, and scrub retained result_json (F-13)."""
        require_operator(ctx)
        with immediate_write_transaction(self.db):
            cmd = one(
                self.db,
                scoped(ctx, DevelopmentHostCommand)
                .where(
                    DevelopmentHostCommand.id == command_id,
                    DevelopmentHostCommand.host_id == host_id,
                    DevelopmentHostCommand.target_type == "AUTHORIZED_ROOT",
                    DevelopmentHostCommand.target_id == root_id,
                )
                .with_for_update(),
            )
            try:
                host = self.get(ctx, DevelopmentHost, host_id)
                if host.status != "ONLINE":
                    raise ServiceError(409, "HOST_OFFLINE", "Development host is not ONLINE")
                root = self._root(ctx, root_id)
                if root.host_id != host_id:
                    raise ServiceError(
                        422,
                        "AUTHORIZED_ROOT_HOST_MISMATCH",
                        "Authorized root does not belong to the specified host",
                    )
                if cmd.status != "SUCCEEDED" or not isinstance(cmd.result_json, dict):
                    raise ServiceError(
                        502,
                        cmd.error_code or "HOST_COMPANION_READ_FAILED",
                        f"Host Companion knowledge read did not succeed (status={cmd.status})",
                    )
                payload = dict(cmd.result_json)
                if payload.get("mode") != "knowledge_read" or payload.get("ok") is not True:
                    raise ServiceError(
                        502,
                        "INVALID_KNOWLEDGE_PAYLOAD",
                        "Host Companion returned an unexpected command result mode",
                    )
            except ServiceError as exc:
                scrub_knowledge_command_payload(cmd)
                cmd.result_json = {
                    "mode": "knowledge_read",
                    "scrubbed": True,
                    "reason": exc.code,
                }
                self.db.commit()
                raise
            # Scrub sensitive request parameters and file content immediately on consumption (F-13).
            scrub_knowledge_command_payload(cmd)
            cmd.result_json = {"mode": "knowledge_read", "consumed": True}
            self.db.commit()
            return payload

    def _create_binding_and_services(
        self,
        ctx: AccessContext,
        root: AuthorizedRoot,
        item: schemas.BatchProjectRegisterItem,
        projects: Projects,
        *,
        directory_identity: dict[str, Any] | None = None,
    ) -> schemas.BatchProjectRegisterResult:
        path = normalize_relative_path(item.relative_path)
        if item.project_id:
            target_proj = load_project(self.db, ctx, str(item.project_id))
            if target_proj.status == "ARCHIVED":
                raise ServiceError(
                    409, "PROJECT_ARCHIVED", "Archived project cannot bind a local directory"
                )
            project_id = target_proj.id
        else:
            project_id = projects.create(
                ctx,
                ProjectCreate.model_validate({"slug": item.slug, "name": item.name}),
            ).id
        binding = LocalProjectBinding(
            workspace_id=ctx.workspace_id,
            host_id=root.host_id,
            authorized_root_id=root.id,
            project_id=project_id,
            relative_path=path,
            discovery_digest=item.discovery_digest,
            local_stack_evidence_json=item.local_stack_evidence_json,
            directory_identity_json=directory_identity,
        )
        self.db.add(binding)
        self.db.flush()
        append(self.db, ctx, "binding.create", binding.__tablename__, binding.id)
        created_services: list[schemas.DevelopmentServiceView] = []
        for svc_input in item.services:
            validate_launch_profile(svc_input.launch_profile_json)
            values = svc_input.model_dump()
            values["relative_root"] = normalize_relative_path(svc_input.relative_root)
            svc_row = DevelopmentService(
                workspace_id=ctx.workspace_id, binding_id=binding.id, **values
            )
            self.db.add(svc_row)
            self.db.flush()
            append(self.db, ctx, "service.create", svc_row.__tablename__, svc_row.id)
            created_services.append(
                schemas.DevelopmentServiceView.model_validate(svc_row)
            )
        return schemas.BatchProjectRegisterResult(
            project_id=project_id,
            binding=schemas.LocalProjectBindingView.model_validate(binding),
            services=created_services,
        )

    def bind_batch(
        self,
        ctx: AccessContext,
        data: schemas.BatchProjectRegisterRequest,
        projects: Projects,
    ) -> schemas.BatchProjectRegisterResponse:
        require_operator(ctx)
        root = self._root(ctx, str(data.authorized_root_id))
        if root.host_id != str(data.host_id):
            raise missing()
        host = self.get(ctx, DevelopmentHost, root.host_id)
        batch_cmd_id = str(data.discovery_command_id) if data.discovery_command_id else None
        prepared: list[tuple[schemas.BatchProjectRegisterItem, str, dict[str, Any] | None]] = []
        for item in data.items:
            norm = normalize_relative_path(item.relative_path)
            if item.project_id:
                existing_proj = load_project(self.db, ctx, str(item.project_id))
                if existing_proj.status == "ARCHIVED":
                    raise ServiceError(
                        409,
                        "PROJECT_ARCHIVED",
                        "Archived project cannot bind a local directory",
                    )
            for svc_input in item.services:
                validate_launch_profile(svc_input.launch_profile_json)
                normalize_relative_path(svc_input.relative_root)
            cmd_id = str(item.discovery_command_id) if item.discovery_command_id else batch_cmd_id
            ident = extract_trusted_directory_identity(
                self.db, ctx, cmd_id, host=host, root=root, relative_path=norm
            )
            prepared.append((item, norm, ident))
        assert_no_directory_conflicts(
            self.db, ctx, host, root, [(norm, ident) for _, norm, ident in prepared]
        )
        for item, _, _ in prepared:
            if item.project_id:
                locked_proj = load_project(self.db, ctx, str(item.project_id), lock=True, shared=True)
                if locked_proj.status == "ARCHIVED":
                    raise ServiceError(
                        409,
                        "PROJECT_ARCHIVED",
                        "Archived project cannot bind a local directory",
                    )
        registered = [
            self._create_binding_and_services(
                ctx, root, item, projects, directory_identity=ident
            )
            for item, _, ident in prepared
        ]
        self.db.commit()
        return schemas.BatchProjectRegisterResponse(registered=registered)

    def bind(
        self,
        ctx: AccessContext,
        data: schemas.LocalProjectBindingCreate,
        projects: Projects,
    ) -> schemas.LocalProjectBindingView:
        require_operator(ctx)
        path = normalize_relative_path(data.relative_path)
        root = self._root(ctx, str(data.authorized_root_id))
        if root.host_id != str(data.host_id):
            raise missing()
        host = self.get(ctx, DevelopmentHost, root.host_id)
        if data.project_id:
            existing_proj = load_project(self.db, ctx, str(data.project_id))
            if existing_proj.status == "ARCHIVED":
                raise ServiceError(
                    409, "PROJECT_ARCHIVED", "Archived project cannot bind a local directory"
                )
        cmd_id = str(data.discovery_command_id) if data.discovery_command_id else None
        ident = extract_trusted_directory_identity(
            self.db, ctx, cmd_id, host=host, root=root, relative_path=path
        )
        assert_no_directory_conflicts(self.db, ctx, host, root, [(path, ident)])
        if data.project_id:
            locked_proj = load_project(self.db, ctx, str(data.project_id), lock=True, shared=True)
            if locked_proj.status == "ARCHIVED":
                raise ServiceError(
                    409, "PROJECT_ARCHIVED", "Archived project cannot bind a local directory"
                )
            project_id = locked_proj.id
        else:
            project_id = projects.create(
                ctx,
                ProjectCreate.model_validate({"slug": data.slug, "name": data.name}),
            ).id
        row = LocalProjectBinding(
            workspace_id=ctx.workspace_id,
            host_id=root.host_id,
            authorized_root_id=root.id,
            project_id=project_id,
            relative_path=path,
            discovery_digest=data.discovery_digest,
            local_stack_evidence_json=data.local_stack_evidence_json,
            directory_identity_json=ident,
        )
        return self._save(ctx, row, "binding.create", schemas.LocalProjectBindingView)

    def create_service(
        self,
        ctx: AccessContext,
        binding_id: str,
        data: schemas.DevelopmentServiceCreate,
    ) -> schemas.DevelopmentServiceView:
        require_operator(ctx)
        validate_launch_profile(data.launch_profile_json)
        values = data.model_dump()
        values["relative_root"] = normalize_relative_path(data.relative_root)
        with immediate_write_transaction(self.db):
            bind_peek = self.get(ctx, LocalProjectBinding, binding_id)
            project = load_project(self.db, ctx, bind_peek.project_id, lock=True, shared=True)
            if project.status == "ARCHIVED":
                raise ServiceError(
                    409, "PROJECT_ARCHIVED", "Archived project cannot create services"
                )
            binding = self.get(ctx, LocalProjectBinding, binding_id, lock=True)
            self._root(ctx, binding.authorized_root_id)
            row = DevelopmentService(
                workspace_id=ctx.workspace_id, binding_id=binding_id, **values
            )
            return self._save(ctx, row, "service.create", schemas.DevelopmentServiceView)

    def _inactive(self, ctx: AccessContext, service_id: str) -> None:
        self._assert_services_inactive(ctx, [service_id])

    def _assert_services_inactive(
        self, ctx: AccessContext, service_ids: list[str]
    ) -> list[str]:
        if not service_ids:
            return []
        if self.db.scalar(
            scoped(ctx, DevelopmentRuntime).where(
                DevelopmentRuntime.service_id.in_(service_ids),
                DevelopmentRuntime.status.not_in(TERMINAL),
            )
        ):
            raise ServiceError(409, "RUNTIME_ACTIVE", "Service has an active runtime")
        runtime_ids = list(
            self.db.scalars(
                scoped(ctx, DevelopmentRuntime)
                .with_only_columns(DevelopmentRuntime.id)
                .where(DevelopmentRuntime.service_id.in_(service_ids))
            )
        )
        if runtime_ids:
            if self.db.scalar(
                scoped(ctx, PortLease).where(PortLease.runtime_id.in_(runtime_ids))
            ):
                raise ServiceError(
                    409, "PORT_LEASE_ACTIVE", "Service still holds an active port lease"
                )
            if self.db.scalar(
                scoped(ctx, DevelopmentHostCommand).where(
                    DevelopmentHostCommand.target_type == "DEVELOPMENT_RUNTIME",
                    DevelopmentHostCommand.target_id.in_(runtime_ids),
                    DevelopmentHostCommand.status.in_(("PENDING", "CLAIMED")),
                )
            ):
                raise ServiceError(
                    409,
                    "HOST_COMMAND_ACTIVE",
                    "Service has pending or claimed host commands",
                )
        return runtime_ids

    def _delete_terminal_runtime_commands(
        self, ctx: AccessContext, runtime_ids: list[str]
    ) -> int:
        if not runtime_ids:
            return 0
        return exec_rowcount(
            self.db,
            delete(DevelopmentHostCommand).where(
                DevelopmentHostCommand.workspace_id == ctx.workspace_id,
                DevelopmentHostCommand.target_type == "DEVELOPMENT_RUNTIME",
                DevelopmentHostCommand.target_id.in_(runtime_ids),
                DevelopmentHostCommand.status.not_in(("PENDING", "CLAIMED")),
            ),
        )

    def confirm(
        self,
        ctx: AccessContext,
        service_id: str,
        data: schemas.DevelopmentServiceConfirm,
    ) -> schemas.DevelopmentServiceView:
        if ctx.principal.machine:
            raise forbidden()
        row = self._versioned(ctx, DevelopmentService, service_id, data.version_no)
        self._inactive(ctx, service_id)
        if data.launch_profile_json is not None:
            row.launch_profile_json = data.launch_profile_json
        validate_launch_profile(row.launch_profile_json)
        if "health_probe_json" in data.model_fields_set:
            row.health_probe_json = (
                data.health_probe_json.model_dump() if data.health_probe_json else None
            )
        row.confirmed_at = utcnow()
        row.confirmed_by = ctx.principal.id
        return self._save(ctx, row, "service.confirm", schemas.DevelopmentServiceView)

    def update_service(
        self,
        ctx: AccessContext,
        service_id: str,
        data: schemas.DevelopmentServiceUpdate,
    ) -> schemas.DevelopmentServiceView:
        row = self._versioned(ctx, DevelopmentService, service_id, data.version_no)
        self._inactive(ctx, service_id)
        needs_reconfirm = False
        if data.name is not None:
            row.name = data.name
        if data.service_kind is not None:
            row.service_kind = data.service_kind
        if data.relative_root is not None:
            norm = normalize_relative_path(data.relative_root)
            if norm != row.relative_root:
                row.relative_root = norm
                needs_reconfirm = True
        if data.launch_profile_json is not None:
            validate_launch_profile(data.launch_profile_json)
            if data.launch_profile_json != row.launch_profile_json:
                row.launch_profile_json = data.launch_profile_json
                needs_reconfirm = True
        if "health_probe_json" in data.model_fields_set:
            row.health_probe_json = (
                data.health_probe_json.model_dump() if data.health_probe_json else None
            )
        if needs_reconfirm:
            row.confirmed_at = None
            row.confirmed_by = None
        return self._save(ctx, row, "service.update", schemas.DevelopmentServiceView)

    def delete_service(self, ctx: AccessContext, service_id: str) -> None:
        require_operator(ctx)
        with immediate_write_transaction(self.db):
            _, _, row = self._lock_service_hierarchy(
                ctx,
                service_id,
                project_shared=True,
                binding_shared=True,
                service_shared=False,
            )
            runtime_ids = self._assert_services_inactive(ctx, [service_id])
            self._delete_terminal_runtime_commands(ctx, runtime_ids)
            self.db.execute(
                delete(DevelopmentRuntime).where(
                    DevelopmentRuntime.workspace_id == ctx.workspace_id,
                    DevelopmentRuntime.service_id == service_id,
                )
            )
            self.db.delete(row)
            self.db.flush()
            append(self.db, ctx, "service.delete", row.__tablename__, row.id)
            self.db.commit()
        delete_runtime_logs(self.artifacts_root, ctx.workspace_id, runtime_ids)

    def delete_binding(self, ctx: AccessContext, binding_id: str) -> None:
        require_operator(ctx)
        with immediate_write_transaction(self.db):
            bind_peek = self.get(ctx, LocalProjectBinding, binding_id)
            load_project(self.db, ctx, bind_peek.project_id, lock=True, shared=True)
            binding = self.get(ctx, LocalProjectBinding, binding_id, lock=True)
            services = list(
                self.db.scalars(
                    scoped(ctx, DevelopmentService)
                    .where(DevelopmentService.binding_id == binding_id)
                    .order_by(DevelopmentService.id)
                    .with_for_update()
                )
            )
            service_ids = [svc.id for svc in services]
            runtime_ids = self._assert_services_inactive(ctx, service_ids)
            self._delete_terminal_runtime_commands(ctx, runtime_ids)
            if service_ids:
                self.db.execute(
                    delete(DevelopmentRuntime).where(
                        DevelopmentRuntime.workspace_id == ctx.workspace_id,
                        DevelopmentRuntime.service_id.in_(service_ids),
                    )
                )
                for svc in services:
                    self.db.delete(svc)
            self.db.delete(binding)
            self.db.flush()
            append(self.db, ctx, "binding.delete", binding.__tablename__, binding.id)
            self.db.commit()
        delete_runtime_logs(self.artifacts_root, ctx.workspace_id, runtime_ids)

    def _resolve_snapshot_binding(
        self,
        ctx: AccessContext,
        project_id: str,
        binding_id: str | None,
    ) -> tuple[LocalProjectBinding, DevelopmentHost, AuthorizedRoot]:
        if binding_id is not None:
            binding: LocalProjectBinding = one(
                self.db,
                scoped(ctx, LocalProjectBinding).where(
                    LocalProjectBinding.id == binding_id,
                    LocalProjectBinding.project_id == project_id,
                ),
            )
            candidates = [binding]
        else:
            candidates = list(
                self.db.scalars(
                    scoped(ctx, LocalProjectBinding)
                    .where(LocalProjectBinding.project_id == project_id)
                    .order_by(
                        LocalProjectBinding.created_at.desc(),
                        LocalProjectBinding.id.desc(),
                    )
                )
            )
            if not candidates:
                raise ServiceError(
                    409,
                    "LOCAL_BINDING_REQUIRED",
                    "Project has no bound local directory for snapshot capture",
                )
        selected: tuple[LocalProjectBinding, DevelopmentHost, AuthorizedRoot] | None = None
        fallback: tuple[LocalProjectBinding, DevelopmentHost, AuthorizedRoot] | None = None
        for cand in candidates:
            host = self.get(ctx, DevelopmentHost, cand.host_id)
            root = self.get(ctx, AuthorizedRoot, cand.authorized_root_id)
            if fallback is None:
                fallback = (cand, host, root)
            if host.status == "ONLINE" and root.revoked_at is None:
                selected = (cand, host, root)
                break
        binding, host, root = selected or fallback  # type: ignore[misc]
        if host.status != "ONLINE":
            raise ServiceError(409, "HOST_OFFLINE", "Development host is not ONLINE")
        if root.revoked_at is not None:
            raise ServiceError(409, "ROOT_REVOKED", "Authorized Root was revoked")
        if root.host_id != host.id:
            raise ServiceError(
                422,
                "AUTHORIZED_ROOT_HOST_MISMATCH",
                "Authorized root does not belong to the binding host",
            )
        return binding, host, root

    def _enqueue_snapshot_command(
        self,
        ctx: AccessContext,
        project_id: str,
        *,
        label: str | None,
        binding_id: str | None,
    ) -> CaptureLocalSnapshotResponse:
        project = load_project(self.db, ctx, project_id, lock=True, shared=True)
        if project.status == "ARCHIVED":
            raise ServiceError(
                409, "PROJECT_ARCHIVED", "Archived project cannot capture snapshots"
            )
        if project.provider is not None:
            raise ServiceError(
                409,
                "ALREADY_GIT_BOUND",
                "Git-bound projects run from Git commits; source snapshots are for LOCAL_ONLY projects",
            )
        binding, host, root = self._resolve_snapshot_binding(ctx, project_id, binding_id)
        limits = Settings().snapshot_limits()
        clean_label = label.strip()[:160] if isinstance(label, str) and label.strip() else None
        payload: dict[str, Any] = {
            "opaque_root_key": root.opaque_root_key,
            "relative_path": normalize_relative_path(binding.relative_path),
            "project_id": project.id,
            "binding_id": binding.id,
            "host_name": host.name,
            "label": clean_label,
            "max_compressed_bytes": limits.max_compressed_bytes,
            "max_uncompressed_bytes": limits.max_uncompressed_bytes,
            "max_files": limits.max_files,
            "max_file_bytes": limits.max_file_bytes,
            "chunk_size_bytes": limits.chunk_size_bytes,
        }
        if (
            isinstance(binding.directory_identity_json, dict)
            and isinstance(binding.directory_identity_json.get("self"), str)
        ):
            payload["expected_directory_self"] = binding.directory_identity_json["self"]
        command = DevelopmentHostCommand(
            workspace_id=ctx.workspace_id,
            host_id=host.id,
            command_type="SNAPSHOT",
            target_type="AUTHORIZED_ROOT",
            target_id=root.id,
            client_run_token=new_id(),
            payload_json=payload,
            status="PENDING",
            expires_at=utcnow() + timedelta(seconds=180),
        )
        self.db.add(command)
        self.db.flush()
        append(
            self.db,
            ctx,
            "snapshot.capture_local",
            command.__tablename__,
            command.id,
            {"project_id": project.id, "binding_id": binding.id},
        )
        return CaptureLocalSnapshotResponse(
            command_id=command.id,
            project_id=project.id,
            binding_id=binding.id,
            host_id=host.id,
            client_run_token=command.client_run_token,
            status=command.status,
            expires_at=command.expires_at,
        )

    def capture_local_snapshot(
        self,
        ctx: AccessContext,
        project_id: str,
        *,
        label: str | None = None,
        binding_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> CaptureLocalSnapshotResponse:
        """Queue an aof-hostd SNAPSHOT command to capture and chunk-upload a bound local folder."""
        require_operator(ctx)
        if not idempotency_key:
            with immediate_write_transaction(self.db):
                response = self._enqueue_snapshot_command(
                    ctx, project_id, label=label, binding_id=binding_id
                )
                self.db.commit()
            return response

        operation = "POST /projects/{id}/snapshots/capture-local"

        def accept() -> Acceptance:
            res = self._enqueue_snapshot_command(
                ctx, project_id, label=label, binding_id=binding_id
            )
            return Acceptance(res.command_id, 202, res.model_dump(mode="json"))

        with immediate_write_transaction(self.db):
            result = IdempotencyService(self.db).execute(
                ctx,
                operation,
                idempotency_key,
                operation.replace("{id}", project_id),
                {"binding_id": binding_id, "label": label},
                {},
                accept,
            )
            self.db.commit()
        return CaptureLocalSnapshotResponse.model_validate(result.body)

    def _project_knowledge_command_ids(
        self, ctx: AccessContext, project_id: str
    ) -> tuple[list[str], list[str]]:
        """Find active and terminal knowledge_read or SNAPSHOT commands scoped to a project."""
        rows = list(
            self.db.scalars(
                scoped(ctx, DevelopmentHostCommand).where(
                    DevelopmentHostCommand.command_type.in_(("DISCOVER", "SNAPSHOT", "COMPOSE_DEPS")),
                    DevelopmentHostCommand.target_type == "AUTHORIZED_ROOT",
                )
            )
        )
        active: list[str] = []
        terminal: list[str] = []
        for cmd in rows:
            payload = cmd.payload_json if isinstance(cmd.payload_json, dict) else {}
            if payload.get("project_id") != project_id:
                continue
            if cmd.command_type == "DISCOVER" and payload.get("mode") not in {
                "knowledge_read",
                "compose_deps_inspect",
            }:
                continue
            if cmd.status in {"PENDING", "CLAIMED"}:
                active.append(cmd.id)
            else:
                terminal.append(cmd.id)
        return active, terminal

    def project_deletion_info(
        self, ctx: AccessContext, project_id: str
    ) -> dict[str, Any]:
        """Inspect local workspace resources and active blockers for a project."""
        binding_ids = list(
            self.db.scalars(
                scoped(ctx, LocalProjectBinding)
                .with_only_columns(LocalProjectBinding.id)
                .where(LocalProjectBinding.project_id == project_id)
            )
        )
        service_ids = (
            list(
                self.db.scalars(
                    scoped(ctx, DevelopmentService)
                    .with_only_columns(DevelopmentService.id)
                    .where(DevelopmentService.binding_id.in_(binding_ids))
                )
            )
            if binding_ids
            else []
        )
        runtimes = (
            list(
                self.db.scalars(
                    scoped(ctx, DevelopmentRuntime).where(
                        DevelopmentRuntime.service_id.in_(service_ids)
                    )
                )
            )
            if service_ids
            else []
        )
        runtime_ids = [rt.id for rt in runtimes]
        active_runtimes = [rt for rt in runtimes if rt.status not in TERMINAL]
        active_leases = (
            list(
                self.db.scalars(
                    scoped(ctx, PortLease)
                    .with_only_columns(PortLease.id)
                    .where(PortLease.runtime_id.in_(runtime_ids))
                )
            )
            if runtime_ids
            else []
        )
        active_commands = (
            list(
                self.db.scalars(
                    scoped(ctx, DevelopmentHostCommand)
                    .with_only_columns(DevelopmentHostCommand.id)
                    .where(
                        DevelopmentHostCommand.target_type == "DEVELOPMENT_RUNTIME",
                        DevelopmentHostCommand.target_id.in_(runtime_ids),
                        DevelopmentHostCommand.status.in_(("PENDING", "CLAIMED")),
                    )
                )
            )
            if runtime_ids
            else []
        )
        terminal_command_ids = (
            list(
                self.db.scalars(
                    scoped(ctx, DevelopmentHostCommand)
                    .with_only_columns(DevelopmentHostCommand.id)
                    .where(
                        DevelopmentHostCommand.target_type == "DEVELOPMENT_RUNTIME",
                        DevelopmentHostCommand.target_id.in_(runtime_ids),
                        DevelopmentHostCommand.status.not_in(("PENDING", "CLAIMED")),
                    )
                )
            )
            if runtime_ids
            else []
        )
        active_kb_cmds, terminal_kb_cmds = self._project_knowledge_command_ids(ctx, project_id)
        active_commands.extend(active_kb_cmds)
        terminal_command_ids.extend(terminal_kb_cmds)
        blockers: list[dict[str, Any]] = []
        if active_runtimes:
            blockers.append(
                {
                    "code": "ACTIVE_LOCAL_RUNTIME",
                    "count": len(active_runtimes),
                    "message": "Stop or reconcile active/unknown local development runtimes first",
                }
            )
        if active_leases:
            blockers.append(
                {
                    "code": "ACTIVE_PORT_LEASE",
                    "count": len(active_leases),
                    "message": "Wait for active local port leases to release before proceeding",
                }
            )
        if active_commands:
            blockers.append(
                {
                    "code": "ACTIVE_HOST_COMMAND",
                    "count": len(active_commands),
                    "message": "Wait for pending or claimed host companion commands to finish",
                }
            )
        return {
            "binding_ids": binding_ids,
            "service_ids": service_ids,
            "runtime_ids": runtime_ids,
            "terminal_command_ids": terminal_command_ids,
            "counts": {
                "local_bindings": len(binding_ids),
                "development_services": len(service_ids),
                "development_runtimes": len(runtime_ids),
                "host_commands": len(terminal_command_ids),
            },
            "blockers": blockers,
        }

    def foreign_artifact_references(
        self, ctx: AccessContext, project_id: str, artifact_ids: list[str]
    ) -> list[dict[str, Any]]:
        if not artifact_ids:
            return []
        ext_count = len(
            list(
                self.db.scalars(
                    scoped(ctx, DevelopmentRuntime)
                    .join(
                        DevelopmentService,
                        (DevelopmentService.workspace_id == DevelopmentRuntime.workspace_id)
                        & (DevelopmentService.id == DevelopmentRuntime.service_id),
                    )
                    .join(
                        LocalProjectBinding,
                        (LocalProjectBinding.workspace_id == DevelopmentService.workspace_id)
                        & (LocalProjectBinding.id == DevelopmentService.binding_id),
                    )
                    .with_only_columns(DevelopmentRuntime.id)
                    .where(
                        LocalProjectBinding.project_id != project_id,
                        DevelopmentRuntime.log_artifact_id.in_(artifact_ids),
                    )
                )
            )
        )
        if ext_count:
            return [
                {
                    "code": "FOREIGN_RUNTIME_ARTIFACT_REFERENCE",
                    "count": ext_count,
                    "message": "Another project's local runtime references this project's artifact",
                }
            ]
        return []

    def purge_project(self, ctx: AccessContext, project_id: str) -> dict[str, int]:
        """Delete all local workspace rows for a project within caller's transaction."""
        binding_ids = list(
            self.db.scalars(
                scoped(ctx, LocalProjectBinding)
                .with_only_columns(LocalProjectBinding.id)
                .where(LocalProjectBinding.project_id == project_id)
                .with_for_update()
            )
        )
        service_ids = (
            list(
                self.db.scalars(
                    scoped(ctx, DevelopmentService)
                    .with_only_columns(DevelopmentService.id)
                    .where(DevelopmentService.binding_id.in_(binding_ids))
                    .with_for_update()
                )
            )
            if binding_ids
            else []
        )
        runtime_ids = self._assert_services_inactive(ctx, service_ids)
        active_kb_cmds, terminal_kb_cmds = self._project_knowledge_command_ids(ctx, project_id)
        if active_kb_cmds:
            raise ServiceError(
                409,
                "ACTIVE_HOST_COMMAND",
                "Wait for active knowledge read host companion commands to finish",
            )
        cmds_deleted = self._delete_terminal_runtime_commands(ctx, runtime_ids)
        if terminal_kb_cmds:
            cmds_deleted += exec_rowcount(
                self.db,
                delete(DevelopmentHostCommand).where(
                    DevelopmentHostCommand.workspace_id == ctx.workspace_id,
                    DevelopmentHostCommand.id.in_(terminal_kb_cmds),
                ),
            )
        runtimes_deleted = 0
        if service_ids:
            runtimes_deleted = exec_rowcount(
                self.db,
                delete(DevelopmentRuntime).where(
                    DevelopmentRuntime.workspace_id == ctx.workspace_id,
                    DevelopmentRuntime.service_id.in_(service_ids),
                ),
            )
        services_deleted = 0
        if binding_ids:
            services_deleted = exec_rowcount(
                self.db,
                delete(DevelopmentService).where(
                    DevelopmentService.workspace_id == ctx.workspace_id,
                    DevelopmentService.binding_id.in_(binding_ids),
                ),
            )
        bindings_deleted = 0
        if binding_ids:
            bindings_deleted = exec_rowcount(
                self.db,
                delete(LocalProjectBinding).where(
                    LocalProjectBinding.workspace_id == ctx.workspace_id,
                    LocalProjectBinding.id.in_(binding_ids),
                ),
            )
        self.db.flush()
        return {
            "local_bindings": bindings_deleted,
            "development_services": services_deleted,
            "development_runtimes": runtimes_deleted,
            "host_commands": cmds_deleted,
        }

    def runtime_view(
        self, ctx: AccessContext, runtime_id: str
    ) -> schemas.DevelopmentRuntimeView:
        row = self.get(ctx, DevelopmentRuntime, runtime_id)
        service = self.db.scalar(
            scoped(ctx, DevelopmentService).where(
                DevelopmentService.id == row.service_id
            )
        )
        configured_port = (
            service.launch_profile_json.get("port")
            if service
            and isinstance(service.launch_profile_json, dict)
            and isinstance(service.launch_profile_json.get("port"), int)
            else None
        )
        lease = self.db.scalar(
            scoped(ctx, PortLease).where(PortLease.runtime_id == runtime_id)
        )
        lease_view = schemas.LeaseView.model_validate(lease) if lease else None
        return self._enrich_runtime_view(row, lease_view, configured_port)

    def cleanup_runtime_logs(
        self, ctx: AccessContext, runtime_ids: list[str]
    ) -> None:
        """Delete persisted bounded runtime log files post-commit."""
        delete_runtime_logs(self.artifacts_root, ctx.workspace_id, runtime_ids)

    def runtime_logs(
        self,
        ctx: AccessContext,
        runtime_id: str,
        artifacts_root: Path,
        *,
        redactor: Any = None,
        cursor: int | None = None,
        tail: int | None = None,
        limit: int = 200,
    ) -> schemas.RuntimeLogsView:
        row = self.get(ctx, DevelopmentRuntime, runtime_id)
        return read_runtime_logs(
            artifacts_root,
            ctx,
            row.id,
            status=row.status,
            redactor=redactor,
            cursor=cursor,
            tail=tail,
            limit=limit,
        )

    def start_service(
        self,
        ctx: AccessContext,
        service_id: str,
        bind_address: str | None,
        idempotency_key: str,
        *,
        spec: RuntimeLaunchSpec | None = None,
        client_run_token: str | None = None,
        override_port: int | None = None,
    ) -> schemas.DevelopmentRuntimeView:
        return self._action(
            ctx,
            "start",
            service_id,
            bind_address,
            idempotency_key,
            spec,
            client_run_token,
            override_port,
        )

    def restart_service(
        self,
        ctx: AccessContext,
        service_id: str,
        bind_address: str | None,
        idempotency_key: str,
        *,
        override_port: int | None = None,
    ) -> schemas.DevelopmentRuntimeView:
        return self._action(
            ctx,
            "restart",
            service_id,
            bind_address,
            idempotency_key,
            override_port=override_port,
        )

    def stop_runtime(
        self, ctx: AccessContext, runtime_id: str, idempotency_key: str
    ) -> schemas.DevelopmentRuntimeView:
        return self._action(ctx, "stop", runtime_id, None, idempotency_key)

    def force_release_runtime(
        self,
        ctx: AccessContext,
        runtime_id: str,
        data: schemas.ForceReleaseRuntimeInput,
    ) -> schemas.DevelopmentRuntimeView:
        """Audited operator/admin escape hatch: mark an UNKNOWN runtime EXITED and release its leases."""
        require_operator(ctx)
        with immediate_write_transaction(self.db):
            runtime = self.get(ctx, DevelopmentRuntime, runtime_id, lock=True)
            if runtime.version_no != data.version_no:
                raise ServiceError(
                    409, "STALE_VERSION", "Development runtime version has changed"
                )
            if runtime.status != "UNKNOWN":
                raise ServiceError(
                    409,
                    "RUNTIME_NOT_UNKNOWN",
                    "Only UNKNOWN runtimes can be force-released",
                )
            host = self.db.scalar(
                scoped(ctx, DevelopmentHost).where(
                    DevelopmentHost.id == runtime.host_id
                )
            )
            previous_status = runtime.status
            transition(runtime, "EXITED")
            set_health(runtime, "UNKNOWN")
            runtime.failure_reason = "FORCE_RELEASED_BY_OPERATOR"
            released_leases = exec_rowcount(
                self.db,
                delete(PortLease).where(
                    PortLease.workspace_id == ctx.workspace_id,
                    PortLease.runtime_id == runtime.id,
                ),
            )
            now = utcnow()
            pending_cmds = list(
                self.db.scalars(
                    scoped(ctx, DevelopmentHostCommand)
                    .where(
                        DevelopmentHostCommand.target_type == "DEVELOPMENT_RUNTIME",
                        DevelopmentHostCommand.target_id == runtime.id,
                        DevelopmentHostCommand.status.in_(("PENDING", "CLAIMED")),
                    )
                    .with_for_update()
                )
            )
            for cmd in pending_cmds:
                cmd.status = "EXPIRED"
                cmd.finished_at = now
                cmd.error_code = "FORCE_RELEASED_BY_OPERATOR"
            append(
                self.db,
                ctx,
                "runtime.force_release",
                "development_runtime",
                runtime.id,
                details={
                    "service_id": runtime.service_id,
                    "host_id": runtime.host_id,
                    "host_status": host.status if host is not None else None,
                    "from_status": previous_status,
                    "to_status": runtime.status,
                    "released_leases": released_leases,
                    "expired_commands": len(pending_cmds),
                    "reason": data.reason,
                },
            )
            self.db.flush()
            view = self.runtime_view(ctx, runtime.id)
            self.db.commit()
            return view

    def _action(
        self,
        ctx: AccessContext,
        action: str,
        identifier: str,
        address: str | None,
        key: str,
        spec: RuntimeLaunchSpec | None = None,
        token: str | None = None,
        override_port: int | None = None,
    ) -> schemas.DevelopmentRuntimeView:
        require_operator(ctx)
        resource = "runtimes" if action == "stop" else "services"
        operation = f"POST /local-workspace/{resource}/{{id}}/{action}"

        def accept() -> Acceptance:
            if action == "stop":
                runtime = self._stop(ctx, identifier)
            else:
                runtime = self._start(
                    ctx, identifier, address, spec, token, override_port
                )
            append(self.db, ctx, operation, "development_runtime", runtime.id)
            self.db.flush()
            view = self.runtime_view(ctx, runtime.id)
            return Acceptance(runtime.id, 202, view.model_dump(mode="json"))

        request_body: dict[str, Any] = {
            "bind_address": address,
            "spec": asdict(spec) if spec else None,
            "token": token,
        }
        if override_port is not None:
            request_body["override_port"] = override_port
        with immediate_write_transaction(self.db):
            result = IdempotencyService(self.db).execute(
                ctx,
                operation,
                key,
                operation.replace("{id}", identifier),
                request_body,
                {},
                accept,
            )
            self.db.commit()
        return schemas.DevelopmentRuntimeView.model_validate(result.body)

    def _start(
        self,
        ctx: AccessContext,
        identifier: str,
        address: str | None,
        expected: RuntimeLaunchSpec | None,
        token: str | None,
        override_port: int | None = None,
    ) -> DevelopmentRuntime:
        project, binding, service = self._lock_service_hierarchy(
            ctx,
            identifier,
            project_shared=True,
            binding_shared=True,
            service_shared=False,
        )
        if project.status == "ARCHIVED":
            raise ServiceError(
                409, "PROJECT_ARCHIVED", "Archived project cannot start services"
            )
        self._inactive(ctx, identifier)
        configured_port = (
            service.launch_profile_json.get("port")
            if isinstance(service.launch_profile_json, dict)
            else None
        )
        target_port = override_port if override_port is not None else configured_port
        runtime = DevelopmentRuntime(
            workspace_id=ctx.workspace_id,
            host_id=binding.host_id,
            service_id=identifier,
            client_run_token=token or new_id(),
            status="STARTING",
            health_status="UNKNOWN",
            target_port=target_port if isinstance(target_port, int) else None,
        )
        self.db.add(runtime)
        self.db.flush()
        try:
            spec = self.reserve_port(
                ctx,
                runtime.id,
                utcnow() + timedelta(seconds=90),
                bind_address=address,
                override_port=override_port,
            )
        except IntegrityError as exc:
            raise ServiceError(
                409, "PORT_LEASE_CONFLICT", "Host port is already reserved"
            ) from exc
        if expected and expected != spec:
            raise ServiceError(409, "SERVICE_CHANGED", "Confirmed profile changed")
        spec_dict = asdict(spec)
        spec_dict["extra_args"] = list(spec.extra_args)
        spec_dict["env_vars"] = dict(spec.env_vars)
        start_payload: dict[str, Any] = {
            **spec_dict,
            "configured_port": configured_port or spec.port,
            "health_probe_json": service.health_probe_json,
        }
        if (
            isinstance(binding.directory_identity_json, dict)
            and isinstance(binding.directory_identity_json.get("self"), str)
        ):
            start_payload["expected_directory_self"] = binding.directory_identity_json["self"]
        self._command(ctx, "START", runtime, start_payload)
        return runtime

    def _stop(self, ctx: AccessContext, identifier: str) -> DevelopmentRuntime:
        runtime = self.get(ctx, DevelopmentRuntime, identifier, lock=True)
        if runtime.status in TERMINAL:
            raise ServiceError(409, "RUNTIME_TERMINAL", "Runtime is already terminal")
        if runtime.status == "RUNNING":
            transition(runtime, "STOPPING")
        existing = self.db.scalar(
            scoped(ctx, DevelopmentHostCommand)
            .where(
                DevelopmentHostCommand.target_id == identifier,
                DevelopmentHostCommand.command_type == "STOP",
            )
            .with_for_update()
        )
        if existing is None or existing.status in {"EXPIRED", "FAILED", "SUCCEEDED"}:
            # A fresh command id fences late replies to a previous stop attempt.
            payload = {
                "os_pid": runtime.os_pid,
                "process_started_at": runtime.process_started_at.isoformat()
                if runtime.process_started_at
                else None,
                "os_group_id": runtime.os_group_id,
            }
            if existing:
                self.db.delete(existing)
                self.db.flush()
            self._command(ctx, "STOP", runtime, payload)
        return runtime
