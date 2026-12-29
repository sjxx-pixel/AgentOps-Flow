"""Workspace-owned development hosts, services and local runtime attempts."""

from datetime import datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base, OwnedRow, UTCDateTime, Versioned, constraint_name


def _owned(table: str, *, versioned: bool = True):
    yield sa.UniqueConstraint(
        "workspace_id", "id", name=constraint_name(f"uq_{table}_workspace_id_id")
    )
    yield sa.ForeignKeyConstraint(
        ["workspace_id"],
        ["workspaces.id"],
        name=constraint_name(f"fk_{table}_workspace_id"),
    )
    if versioned:
        yield sa.CheckConstraint(
            "version_no >= 1", name=constraint_name(f"ck_{table}_version_no")
        )


def _reference(table: str, column: str, target: str, *, use_alter: bool = False):
    return sa.ForeignKeyConstraint(
        ["workspace_id", column],
        [f"{target}.workspace_id", f"{target}.id"],
        name=constraint_name(f"fk_{table}_{column}"),
        use_alter=use_alter,
    )


class DevelopmentHost(Versioned, OwnedRow, Base):
    __tablename__ = "development_hosts"
    __table_args__ = (
        *_owned("development_hosts"),
        sa.CheckConstraint(
            "os_family IN ('WINDOWS', 'WSL2', 'LINUX', 'MACOS', 'UNKNOWN')",
            name=constraint_name("ck_development_hosts_os_family"),
        ),
        sa.CheckConstraint(
            "status IN ('PENDING_PAIRING', 'ONLINE', 'OFFLINE', 'REVOKED')",
            name=constraint_name("ck_development_hosts_status"),
        ),
        sa.UniqueConstraint(
            "device_key_id", name=constraint_name("uq_development_hosts_device_key_id")
        ),
        sa.UniqueConstraint(
            "pairing_token_hash",
            name=constraint_name("uq_development_hosts_pairing_token_hash"),
        ),
        sa.Index(
            constraint_name("ix_development_hosts_workspace_id_status"),
            "workspace_id",
            "status",
        ),
    )
    name: Mapped[str] = mapped_column(sa.String(160))
    os_family: Mapped[str] = mapped_column(sa.String(24))
    host_fingerprint: Mapped[str | None] = mapped_column(sa.String(64))
    device_key_id: Mapped[str | None] = mapped_column(sa.String(64))
    credential_hash: Mapped[str | None] = mapped_column(sa.String(128))
    pairing_token_hash: Mapped[str | None] = mapped_column(sa.String(64))
    pairing_expires_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    status: Mapped[str] = mapped_column(sa.String(24))
    last_seen_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


class AuthorizedRoot(Versioned, OwnedRow, Base):
    __tablename__ = "authorized_roots"
    __table_args__ = (
        *_owned("authorized_roots"),
        _reference("authorized_roots", "host_id", "development_hosts"),
        sa.UniqueConstraint(
            "workspace_id",
            "host_id",
            "opaque_root_key",
            name=constraint_name(
                "uq_authorized_roots_workspace_id_host_id_opaque_root_key"
            ),
        ),
    )
    host_id: Mapped[str] = mapped_column(sa.String(36))
    opaque_root_key: Mapped[str] = mapped_column(sa.String(128))
    display_label: Mapped[str] = mapped_column(sa.String(160))
    revoked_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    discovery_curation_json: Mapped[dict[str, Any] | None] = mapped_column(
        sa.JSON(none_as_null=True)
    )


class LocalProjectBinding(Versioned, OwnedRow, Base):
    __tablename__ = "local_project_bindings"
    __table_args__ = (
        *_owned("local_project_bindings"),
        _reference("local_project_bindings", "project_id", "projects"),
        _reference("local_project_bindings", "host_id", "development_hosts"),
        _reference("local_project_bindings", "authorized_root_id", "authorized_roots"),
        sa.UniqueConstraint(
            "workspace_id",
            "host_id",
            "authorized_root_id",
            "relative_path",
            name=constraint_name(
                "uq_local_project_bindings_workspace_id_host_id_authorized_root_id_relative_path"
            ),
        ),
        sa.Index(
            constraint_name("ix_local_project_bindings_workspace_id_project_id"),
            "workspace_id",
            "project_id",
        ),
    )
    project_id: Mapped[str] = mapped_column(sa.String(36))
    host_id: Mapped[str] = mapped_column(sa.String(36))
    authorized_root_id: Mapped[str] = mapped_column(sa.String(36))
    relative_path: Mapped[str] = mapped_column(sa.String(512))
    discovery_digest: Mapped[str | None] = mapped_column(sa.String(64))
    local_stack_evidence_json: Mapped[dict[str, Any] | None] = mapped_column(
        sa.JSON(none_as_null=True)
    )
    compose_deps_config_json: Mapped[dict[str, Any] | None] = mapped_column(
        sa.JSON(none_as_null=True), nullable=True
    )
    directory_identity_json: Mapped[dict[str, Any] | None] = mapped_column(
        sa.JSON(none_as_null=True), nullable=True
    )


class DevelopmentService(Versioned, OwnedRow, Base):
    __tablename__ = "development_services"
    __table_args__ = (
        *_owned("development_services"),
        _reference("development_services", "binding_id", "local_project_bindings"),
        _reference("development_services", "confirmed_by", "users"),
        sa.CheckConstraint(
            "service_kind IN ('FRONTEND', 'BACKEND', 'WORKER', 'AGENT', 'FULLSTACK', 'OTHER')",
            name=constraint_name("ck_development_services_service_kind"),
        ),
        sa.CheckConstraint(
            "(confirmed_by IS NULL AND confirmed_at IS NULL) OR (confirmed_by IS NOT NULL AND confirmed_at IS NOT NULL)",
            name=constraint_name("ck_development_services_confirmation"),
        ),
        sa.UniqueConstraint(
            "workspace_id",
            "binding_id",
            "name",
            name=constraint_name(
                "uq_development_services_workspace_id_binding_id_name"
            ),
        ),
    )
    binding_id: Mapped[str] = mapped_column(sa.String(36))
    name: Mapped[str] = mapped_column(sa.String(120))
    service_kind: Mapped[str] = mapped_column(sa.String(40))
    relative_root: Mapped[str] = mapped_column(sa.String(512))
    launch_profile_json: Mapped[dict[str, Any]] = mapped_column(
        sa.JSON(none_as_null=True)
    )
    confirmed_by: Mapped[str | None] = mapped_column(sa.String(36))
    confirmed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    health_probe_json: Mapped[dict[str, Any] | None] = mapped_column(
        sa.JSON(none_as_null=True)
    )


class DevelopmentRuntime(Versioned, OwnedRow, Base):
    __tablename__ = "development_runtimes"
    __table_args__ = (
        *_owned("development_runtimes"),
        _reference("development_runtimes", "service_id", "development_services"),
        _reference("development_runtimes", "host_id", "development_hosts"),
        _reference(
            "development_runtimes", "log_artifact_id", "artifacts", use_alter=True
        ),
        sa.CheckConstraint(
            "status IN ('STARTING', 'RUNNING', 'STOPPING', 'STOPPED', 'EXITED', 'FAILED', 'UNKNOWN')",
            name=constraint_name("ck_development_runtimes_status"),
        ),
        sa.CheckConstraint(
            "health_status IN ('UNKNOWN', 'HEALTHY', 'UNHEALTHY')",
            name=constraint_name("ck_development_runtimes_health_status"),
        ),
        sa.CheckConstraint(
            "os_pid IS NULL OR os_pid >= 1",
            name=constraint_name("ck_development_runtimes_os_pid"),
        ),
        sa.UniqueConstraint(
            "workspace_id",
            "client_run_token",
            name=constraint_name(
                "uq_development_runtimes_workspace_id_client_run_token"
            ),
        ),
        sa.Index(
            constraint_name(
                "ix_development_runtimes_workspace_id_service_id_created_at_id"
            ),
            "workspace_id",
            "service_id",
            "created_at",
            "id",
        ),
        sa.Index(
            constraint_name("ix_development_runtimes_workspace_id_host_id_status"),
            "workspace_id",
            "host_id",
            "status",
        ),
    )
    service_id: Mapped[str] = mapped_column(sa.String(36))
    host_id: Mapped[str] = mapped_column(sa.String(36))
    client_run_token: Mapped[str] = mapped_column(sa.String(36))
    status: Mapped[str] = mapped_column(sa.String(24))
    health_status: Mapped[str] = mapped_column(sa.String(16), server_default="UNKNOWN")
    os_pid: Mapped[int | None] = mapped_column(sa.Integer())
    process_started_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    os_group_id: Mapped[str | None] = mapped_column(sa.String(128))
    log_artifact_id: Mapped[str | None] = mapped_column(sa.String(36))
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    failure_reason: Mapped[str | None] = mapped_column(sa.Text())
    target_port: Mapped[int | None] = mapped_column(sa.Integer())
    observed_port: Mapped[int | None] = mapped_column(sa.Integer())


class PortLease(OwnedRow, Base):
    __tablename__ = "port_leases"
    __table_args__ = (
        *_owned("port_leases", versioned=False),
        _reference("port_leases", "host_id", "development_hosts"),
        _reference("port_leases", "runtime_id", "development_runtimes"),
        sa.CheckConstraint(
            "protocol IN ('tcp', 'udp')",
            name=constraint_name("ck_port_leases_protocol"),
        ),
        sa.CheckConstraint(
            "port >= 1 AND port <= 65535", name=constraint_name("ck_port_leases_port")
        ),
        sa.UniqueConstraint(
            "host_id",
            "bind_address",
            "port",
            "protocol",
            name=constraint_name("uq_port_leases_host_id_bind_address_port_protocol"),
        ),
        sa.UniqueConstraint(
            "host_fingerprint",
            "bind_address",
            "port",
            "protocol",
            name=constraint_name(
                "uq_port_leases_host_fingerprint_bind_address_port_protocol"
            ),
        ),
        sa.Index(
            constraint_name("ix_port_leases_workspace_id_runtime_id"),
            "workspace_id",
            "runtime_id",
        ),
        sa.Index(constraint_name("ix_port_leases_leased_until"), "leased_until"),
    )
    host_id: Mapped[str] = mapped_column(sa.String(36))
    host_fingerprint: Mapped[str] = mapped_column(sa.String(64))
    bind_address: Mapped[str] = mapped_column(sa.String(64))
    port: Mapped[int] = mapped_column(sa.Integer())
    protocol: Mapped[str] = mapped_column(sa.String(16))
    runtime_id: Mapped[str] = mapped_column(sa.String(36))
    leased_until: Mapped[datetime] = mapped_column(UTCDateTime())


class DevelopmentHostCommand(Versioned, OwnedRow, Base):
    __tablename__ = "development_host_commands"
    __table_args__ = (
        *_owned("development_host_commands"),
        _reference("development_host_commands", "host_id", "development_hosts"),
        sa.CheckConstraint(
            "command_type IN ('DISCOVER', 'START', 'STOP', 'OBSERVE', 'SNAPSHOT', 'DATA_PACKAGE', 'COMPOSE_DEPS')",
            name=constraint_name("ck_development_host_commands_command_type"),
        ),
        sa.CheckConstraint(
            "status IN ('PENDING', 'CLAIMED', 'SUCCEEDED', 'FAILED', 'EXPIRED')",
            name=constraint_name("ck_development_host_commands_status"),
        ),
        sa.UniqueConstraint(
            "workspace_id",
            "host_id",
            "client_run_token",
            "command_type",
            name=constraint_name(
                "uq_development_host_commands_workspace_id_host_id_client_run_token_command_type"
            ),
        ),
        sa.Index(
            constraint_name(
                "ix_development_host_commands_workspace_id_host_id_status_created_at"
            ),
            "workspace_id",
            "host_id",
            "status",
            "created_at",
        ),
    )
    host_id: Mapped[str] = mapped_column(sa.String(36))
    command_type: Mapped[str] = mapped_column(sa.String(24))
    target_type: Mapped[str] = mapped_column(sa.String(40))
    target_id: Mapped[str] = mapped_column(sa.String(36))
    client_run_token: Mapped[str] = mapped_column(sa.String(36))
    payload_json: Mapped[dict[str, Any]] = mapped_column(sa.JSON(none_as_null=True))
    status: Mapped[str] = mapped_column(sa.String(24))
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime())
    claimed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    result_json: Mapped[dict[str, Any] | None] = mapped_column(
        sa.JSON(none_as_null=True)
    )
    error_code: Mapped[str | None] = mapped_column(sa.String(80))
