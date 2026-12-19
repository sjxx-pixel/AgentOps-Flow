"""Allow projects without Git and persist scoped local development resources."""

import hashlib

import sqlalchemy as sa
from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None

_TABLES = (
    "development_hosts",
    "authorized_roots",
    "local_project_bindings",
    "development_services",
    "development_runtimes",
    "port_leases",
    "development_host_commands",
)
_GIT_CHECKS = {
    "ck_projects_git_binding_all_or_none": "(provider IS NULL AND repository_url IS NULL AND default_branch IS NULL) OR (provider IS NOT NULL AND repository_url IS NOT NULL AND default_branch IS NOT NULL)",
    "ck_projects_local_only_no_git_links": "provider IS NOT NULL OR (credential_id IS NULL AND webhook_credential_id IS NULL AND webhook_branch_filter IS NULL AND webhook_blueprint_id IS NULL AND auto_deploy_environment_id IS NULL)",
    "ck_projects_provider_values": "provider IS NULL OR provider IN ('github', 'gitee', 'local')",
}
_UPGRADE_PROVIDER_GUARD = "Cannot upgrade migration 0008: unsupported projects.provider values exist"
_DOWNGRADE_GUARD = "Cannot downgrade migration 0008 while LOCAL_ONLY projects or local_workspace records exist"
_LOCK_TABLES = ", ".join(("projects", *_TABLES))


# Freeze the naming rule with this revision, including PostgreSQL's 63-byte limit.
def constraint_name(name: str) -> str:
    if len(name) <= 63:
        return name
    return name[:54] + "_" + hashlib.sha256(name.encode()).hexdigest()[:8]


def _owned(table: str, *, versioned: bool = True):
    yield sa.Column("id", sa.String(36), nullable=False)
    yield sa.Column("created_at", sa.DateTime(timezone=True), nullable=False)
    yield sa.Column("workspace_id", sa.String(36), nullable=False)
    yield sa.PrimaryKeyConstraint("id", name=constraint_name(f"pk_{table}"))
    yield sa.UniqueConstraint(
        "workspace_id", "id", name=constraint_name(f"uq_{table}_workspace_id_id")
    )
    yield sa.ForeignKeyConstraint(
        ["workspace_id"],
        ["workspaces.id"],
        name=constraint_name(f"fk_{table}_workspace_id"),
    )
    if versioned:
        yield sa.Column("version_no", sa.Integer(), nullable=False, server_default="1")
        yield sa.CheckConstraint(
            "version_no >= 1", name=constraint_name(f"ck_{table}_version_no")
        )


def _reference(table: str, column: str, target: str):
    return sa.ForeignKeyConstraint(
        ["workspace_id", column],
        [f"{target}.workspace_id", f"{target}.id"],
        name=constraint_name(f"fk_{table}_{column}"),
    )


def _git_columns(*, nullable: bool) -> None:
    with op.batch_alter_table("projects") as batch:
        for column, kind in (
            ("provider", sa.String(40)),
            ("repository_url", sa.Text()),
            ("default_branch", sa.String(255)),
        ):
            batch.alter_column(column, existing_type=kind, nullable=nullable)
        for name, expression in _GIT_CHECKS.items():
            if nullable:
                batch.create_check_constraint(constraint_name(name), expression)
            else:
                batch.drop_constraint(constraint_name(name), type_="check")


def upgrade() -> None:
    context = op.get_context()
    invalid_provider_sql = (
        "provider IS NOT NULL AND provider NOT IN ('github', 'gitee', 'local')"
    )
    if context.as_sql:
        if context.dialect.name == "postgresql":
            op.execute(
                f"DO $$ BEGIN IF EXISTS (SELECT 1 FROM projects WHERE {invalid_provider_sql}) "
                f"THEN RAISE EXCEPTION '{_UPGRADE_PROVIDER_GUARD}'; END IF; END $$"
            )
    else:
        bad_providers = [
            row[0]
            for row in op.get_bind()
            .execute(
                sa.text(
                    f"SELECT DISTINCT provider FROM projects WHERE {invalid_provider_sql} ORDER BY provider"
                )
            )
            .fetchall()
        ]
        if bad_providers:
            raise RuntimeError(
                f"{_UPGRADE_PROVIDER_GUARD}: {', '.join(str(p) for p in bad_providers)}"
            )

    _git_columns(nullable=True)

    op.create_table(
        "development_hosts",
        *_owned("development_hosts"),
        sa.Column("name", sa.String(160), nullable=False),
        sa.Column("os_family", sa.String(24), nullable=False),
        sa.Column("host_fingerprint", sa.String(64), nullable=True),
        sa.Column("device_key_id", sa.String(64), nullable=True),
        sa.Column("credential_hash", sa.String(128), nullable=True),
        sa.Column("pairing_token_hash", sa.String(64), nullable=True),
        sa.Column("pairing_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=True),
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
    )
    op.create_index(
        constraint_name("ix_development_hosts_workspace_id_status"),
        "development_hosts",
        ["workspace_id", "status"],
    )

    op.create_table(
        "authorized_roots",
        *_owned("authorized_roots"),
        sa.Column("host_id", sa.String(36), nullable=False),
        sa.Column("opaque_root_key", sa.String(128), nullable=False),
        sa.Column("display_label", sa.String(160), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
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

    op.create_table(
        "local_project_bindings",
        *_owned("local_project_bindings"),
        sa.Column("project_id", sa.String(36), nullable=False),
        sa.Column("host_id", sa.String(36), nullable=False),
        sa.Column("authorized_root_id", sa.String(36), nullable=False),
        sa.Column("relative_path", sa.String(512), nullable=False),
        sa.Column("discovery_digest", sa.String(64), nullable=True),
        sa.Column(
            "local_stack_evidence_json", sa.JSON(none_as_null=True), nullable=True
        ),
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
    )
    op.create_index(
        constraint_name("ix_local_project_bindings_workspace_id_project_id"),
        "local_project_bindings",
        ["workspace_id", "project_id"],
    )

    op.create_table(
        "development_services",
        *_owned("development_services"),
        sa.Column("binding_id", sa.String(36), nullable=False),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("service_kind", sa.String(40), nullable=False),
        sa.Column("relative_root", sa.String(512), nullable=False),
        sa.Column("launch_profile_json", sa.JSON(none_as_null=True), nullable=False),
        sa.Column("confirmed_by", sa.String(36), nullable=True),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("health_probe_json", sa.JSON(none_as_null=True), nullable=True),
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

    op.create_table(
        "development_runtimes",
        *_owned("development_runtimes"),
        sa.Column("service_id", sa.String(36), nullable=False),
        sa.Column("host_id", sa.String(36), nullable=False),
        sa.Column("client_run_token", sa.String(36), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column(
            "health_status", sa.String(16), nullable=False, server_default="UNKNOWN"
        ),
        sa.Column("os_pid", sa.Integer(), nullable=True),
        sa.Column("process_started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("os_group_id", sa.String(128), nullable=True),
        sa.Column("log_artifact_id", sa.String(36), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("failure_reason", sa.Text(), nullable=True),
        _reference("development_runtimes", "service_id", "development_services"),
        _reference("development_runtimes", "host_id", "development_hosts"),
        _reference("development_runtimes", "log_artifact_id", "artifacts"),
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
    )
    op.create_index(
        constraint_name(
            "ix_development_runtimes_workspace_id_service_id_created_at_id"
        ),
        "development_runtimes",
        ["workspace_id", "service_id", "created_at", "id"],
    )
    op.create_index(
        constraint_name("ix_development_runtimes_workspace_id_host_id_status"),
        "development_runtimes",
        ["workspace_id", "host_id", "status"],
    )

    op.create_table(
        "port_leases",
        *_owned("port_leases", versioned=False),
        sa.Column("host_id", sa.String(36), nullable=False),
        sa.Column("host_fingerprint", sa.String(64), nullable=False),
        sa.Column("bind_address", sa.String(64), nullable=False),
        sa.Column("port", sa.Integer(), nullable=False),
        sa.Column("protocol", sa.String(16), nullable=False),
        sa.Column("runtime_id", sa.String(36), nullable=False),
        sa.Column("leased_until", sa.DateTime(timezone=True), nullable=False),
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
    )
    op.create_index(
        constraint_name("ix_port_leases_workspace_id_runtime_id"),
        "port_leases",
        ["workspace_id", "runtime_id"],
    )
    op.create_index(
        constraint_name("ix_port_leases_leased_until"), "port_leases", ["leased_until"]
    )

    op.create_table(
        "development_host_commands",
        *_owned("development_host_commands"),
        sa.Column("host_id", sa.String(36), nullable=False),
        sa.Column("command_type", sa.String(24), nullable=False),
        sa.Column("target_type", sa.String(40), nullable=False),
        sa.Column("target_id", sa.String(36), nullable=False),
        sa.Column("client_run_token", sa.String(36), nullable=False),
        sa.Column("payload_json", sa.JSON(none_as_null=True), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("result_json", sa.JSON(none_as_null=True), nullable=True),
        sa.Column("error_code", sa.String(80), nullable=True),
        _reference("development_host_commands", "host_id", "development_hosts"),
        sa.CheckConstraint(
            "command_type IN ('DISCOVER', 'START', 'STOP', 'OBSERVE')",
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
    )
    op.create_index(
        constraint_name(
            "ix_development_host_commands_workspace_id_host_id_status_created_at"
        ),
        "development_host_commands",
        ["workspace_id", "host_id", "status", "created_at"],
    )


def downgrade() -> None:
    condition = " OR ".join(
        [
            "EXISTS (SELECT 1 FROM projects WHERE provider IS NULL)",
            *(f"EXISTS (SELECT 1 FROM {table})" for table in _TABLES),
        ]
    )
    context = op.get_context()
    if context.dialect.name == "postgresql":
        op.execute(f"LOCK TABLE {_LOCK_TABLES} IN ACCESS EXCLUSIVE MODE")
    if context.as_sql:
        if context.dialect.name != "postgresql":
            raise RuntimeError(
                "Migration 0008 requires an online downgrade on this dialect"
            )
        op.execute(
            f"DO $$ BEGIN IF {condition} THEN RAISE EXCEPTION '{_DOWNGRADE_GUARD}'; END IF; END $$"
        )
    elif op.get_bind().scalar(sa.text(f"SELECT {condition}")):
        raise RuntimeError(_DOWNGRADE_GUARD)

    for table in reversed(_TABLES):
        op.drop_table(table)
    _git_columns(nullable=False)
