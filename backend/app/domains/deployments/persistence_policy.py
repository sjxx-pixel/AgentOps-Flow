"""Authoritative PersistencePolicy & PreDeployMigration validation (Layer 2).

Enforces strict `shell=False` argv migration commands (blocking shell launchers
like `sh -c`/`bash -c` and shell metacharacters) and computes deterministic
digests for authorization snapshots and rollback compatibility checks.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import PurePosixPath
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.adapters.deploy.compose_guard import (
    FORBIDDEN_HOST_PREFIXES,
    validate_service_name,
)

MOUNT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
VOLUME_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_SHELL_LAUNCHERS = frozenset(
    {
        "sh",
        "bash",
        "dash",
        "zsh",
        "ash",
        "ksh",
        "fish",
        "cmd",
        "cmd.exe",
        "powershell",
        "powershell.exe",
        "pwsh",
        "pwsh.exe",
    }
)
_FORBIDDEN_SHELL_TOKENS = frozenset({"&&", "||", ";", "|", ">", ">>", "<", "<<", "&"})
_FORBIDDEN_SUBSTRINGS = ("&&", "||", "`", "$(", "${", "\n", "\r", "\x00")

MountKind = Literal["NAMED_VOLUME", "HOST_BIND"]
BackupTargetType = Literal[
    "NONE", "SQLITE_PATH", "VOLUME_DIR", "MYSQL_DUMP", "POSTGRES_DUMP"
]


def _validate_posix_abs_path(raw: str, label: str) -> str:
    cleaned = raw.strip().replace("\\", "/")
    if (
        not cleaned.startswith("/")
        or len(cleaned) > 512
        or "\x00" in cleaned
        or ".." in PurePosixPath(cleaned).parts
        or any(ord(ch) < 32 or ch in "'\"`$;|&" for ch in cleaned)
    ):
        raise ValueError(f"{label} must be a safe absolute POSIX path")
    norm = str(PurePosixPath(cleaned))
    if norm == "/":
        raise ValueError(f"{label} cannot be '/'")
    return norm


def validate_migration_argv(command: list[str]) -> list[str]:
    """Validate strict shell=False argv list for pre-deploy migrations."""
    if not isinstance(command, list) or not (1 <= len(command) <= 32):
        raise ValueError("Migration command must be an argv list of 1 to 32 arguments")
    cleaned: list[str] = []
    for idx, raw in enumerate(command):
        if not isinstance(raw, str):
            raise ValueError("Every migration command argument must be a string")
        tok = raw.strip()
        if not tok or len(tok) > 256:
            raise ValueError("Migration command arguments must be 1..256 non-blank characters")
        if any(ord(ch) < 32 for ch in tok) or tok in _FORBIDDEN_SHELL_TOKENS or any(
            sub in tok for sub in _FORBIDDEN_SUBSTRINGS
        ) or ";" in tok or "|" in tok:
            raise ValueError(
                "Chained shell operators (&&, ;, |, $(), backticks) are forbidden in pre_deploy_migration.command. "
                "Encapsulate multi-step migration logic into a versioned repository script (e.g. ['python', 'scripts/migrate.py'])."
            )
        if idx == 0:
            base = tok.replace("\\", "/").rsplit("/", 1)[-1].lower()
            if base in _SHELL_LAUNCHERS:
                raise ValueError(
                    f"Shell launcher '{tok}' is forbidden in pre_deploy_migration.command (shell=False enforced). "
                    "Invoke your migration tool directly (e.g. ['alembic', 'upgrade', 'head']) or encapsulate "
                    "multi-step logic in a repository script (e.g. ['python', 'scripts/migrate.py'])."
                )
        cleaned.append(tok)
    return cleaned


class DeclaredMount(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=64)
    service: str = Field(min_length=1, max_length=120)
    container_path: str = Field(min_length=2, max_length=512)
    kind: MountKind = "NAMED_VOLUME"
    source: str = Field(min_length=1, max_length=512)
    backup_before_migrate: bool = False

    @model_validator(mode="after")
    def _validate(self) -> DeclaredMount:
        self.name = self.name.strip()
        if not MOUNT_NAME_RE.fullmatch(self.name):
            raise ValueError("Declared mount name must match [A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
        self.service = validate_service_name(self.service)
        self.container_path = _validate_posix_abs_path(self.container_path, "container_path")
        src = self.source.strip().replace("\\", "/")
        if self.kind == "NAMED_VOLUME":
            if not VOLUME_NAME_RE.fullmatch(src):
                raise ValueError("NAMED_VOLUME source must be a valid Docker volume name")
            self.source = src
        else:
            norm = _validate_posix_abs_path(src, "HOST_BIND source")
            if any(norm == bad or norm.startswith(bad + "/") for bad in FORBIDDEN_HOST_PREFIXES):
                raise ValueError(f"HOST_BIND source '{norm}' targets a protected host path")
            self.source = norm
        return self


class PreDeployMigrationPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    service: str = Field(min_length=1, max_length=120)
    command: list[str] = Field(min_length=1, max_length=32)
    timeout_seconds: int = Field(default=120, ge=10, le=600)
    backup_before_run: bool = True
    backup_target_type: BackupTargetType = "NONE"
    backup_target_path: str | None = Field(default=None, max_length=512)
    command_sha256: str | None = Field(default=None, max_length=64)

    @model_validator(mode="after")
    def _validate(self) -> PreDeployMigrationPolicy:
        self.service = validate_service_name(self.service)
        self.command = validate_migration_argv(self.command)
        if self.backup_target_type in ("SQLITE_PATH", "VOLUME_DIR"):
            if not self.backup_target_path or not self.backup_target_path.strip():
                raise ValueError(
                    f"backup_target_path is required when backup_target_type is {self.backup_target_type}"
                )
            self.backup_target_path = _validate_posix_abs_path(
                self.backup_target_path, "backup_target_path"
            )
        elif self.backup_target_type in ("MYSQL_DUMP", "POSTGRES_DUMP"):
            if not self.backup_target_path or not self.backup_target_path.strip():
                raise ValueError(
                    f"backup_target_path (DB service name) is required when backup_target_type is {self.backup_target_type}"
                )
            self.backup_target_path = validate_service_name(self.backup_target_path)
        else:
            self.backup_target_path = None
        self.command_sha256 = compute_migration_command_sha256(
            self.service,
            self.command,
            self.backup_target_type,
            self.backup_target_path,
        )
        return self


class PersistencePolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    declared_mounts: list[DeclaredMount] = Field(default_factory=list, max_length=32)
    pre_deploy_migration: PreDeployMigrationPolicy | None = None

    @model_validator(mode="after")
    def _validate_unique_names(self) -> PersistencePolicy:
        seen: set[str] = set()
        for mount in self.declared_mounts:
            if mount.name in seen:
                raise ValueError(f"Duplicate declared mount name '{mount.name}'")
            seen.add(mount.name)
        return self


def compute_migration_command_sha256(
    service: str,
    command: list[str],
    backup_target_type: str = "NONE",
    backup_target_path: str | None = None,
) -> str:
    payload = json.dumps(
        {
            "service": service,
            "command": command,
            "backup_target_type": backup_target_type,
            "backup_target_path": backup_target_path,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def normalize_persistence_policy(
    raw: PersistencePolicy | dict[str, Any] | None,
    allowed_bind_prefixes: list[str] | tuple[str, ...] = (),
) -> dict[str, Any] | None:
    """Validate persistence policy and verify any HOST_BIND mount lies under allowed_bind_prefixes."""
    if raw is None:
        return None
    policy = (
        raw if isinstance(raw, PersistencePolicy) else PersistencePolicy.model_validate(raw)
    )
    allowed = [PurePosixPath(p) for p in allowed_bind_prefixes]
    for mount in policy.declared_mounts:
        if mount.kind == "HOST_BIND":
            src = PurePosixPath(mount.source)
            if not any(src == prefix or src.is_relative_to(prefix) for prefix in allowed):
                raise ValueError(
                    f"Declared HOST_BIND mount '{mount.name}' ({mount.source}) is not under environment allowed_bind_prefixes"
                )
    return policy.model_dump(mode="json")


def extract_migration_digest(policy_json: Any) -> str | None:
    if not isinstance(policy_json, dict):
        return None
    mig = policy_json.get("pre_deploy_migration")
    if not isinstance(mig, dict) or not mig.get("enabled"):
        return None
    svc = str(mig.get("service") or "").strip()
    cmd = mig.get("command")
    if not svc or not isinstance(cmd, list) or not cmd:
        return None
    return compute_migration_command_sha256(
        svc,
        [str(x) for x in cmd],
        str(mig.get("backup_target_type") or "NONE"),
        str(mig.get("backup_target_path")) if mig.get("backup_target_path") else None,
    )
