"""Add 3-layer CD persistence policy, migration result telemetry, and DataBootstrapJob (v1.9.4)."""

import sqlalchemy as sa
from alembic import op

from app.models.base import constraint_name

revision = "0021"
down_revision = "0020"
branch_labels = None
depends_on = None

_LEGACY_HOST_COMMANDS = "'DISCOVER', 'START', 'STOP', 'OBSERVE', 'SNAPSHOT'"
_NEW_HOST_COMMANDS = "'DISCOVER', 'START', 'STOP', 'OBSERVE', 'SNAPSHOT', 'DATA_PACKAGE'"
_CK_HOST_COMMANDS = constraint_name("ck_development_host_commands_command_type")
_CK_ENV_LOCK = constraint_name("ck_deployment_environments_lock")
_CK_ENV_LOCK_EXCL = constraint_name("ck_deployment_environments_lock_exclusive")


def upgrade() -> None:
    op.create_table(
        "data_bootstrap_jobs",
        sa.Column("id", sa.String(36), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("workspace_id", sa.String(36), nullable=False),
        sa.Column("version_no", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("project_id", sa.String(36), nullable=False),
        sa.Column("environment_id", sa.String(36), nullable=False),
        sa.Column("client_run_token", sa.String(36), nullable=False),
        sa.Column("source_kind", sa.String(24), nullable=False),
        sa.Column("payload_kind", sa.String(24), nullable=False),
        sa.Column("mode", sa.String(24), nullable=False, server_default="IF_EMPTY"),
        sa.Column("target_service", sa.String(120), nullable=False),
        sa.Column("target_path", sa.String(512), nullable=False),
        sa.Column("source_relative_path", sa.String(512), nullable=True),
        sa.Column("host_command_id", sa.String(36), nullable=True),
        sa.Column("payload_sha256", sa.String(64), nullable=True),
        sa.Column("payload_bytes", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("backup_ref", sa.String(512), nullable=True),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("result_json", sa.JSON(none_as_null=True), nullable=True),
        sa.Column("initiated_by", sa.String(36), nullable=True),
        sa.Column("reason", sa.String(256), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name=constraint_name("pk_data_bootstrap_jobs")),
        sa.UniqueConstraint(
            "workspace_id",
            "id",
            name=constraint_name("uq_data_bootstrap_jobs_workspace_id_id"),
        ),
        sa.UniqueConstraint(
            "workspace_id",
            "client_run_token",
            name=constraint_name("uq_data_bootstrap_jobs_workspace_id_client_run_token"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=constraint_name("fk_data_bootstrap_jobs_workspace_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "project_id"],
            ["projects.workspace_id", "projects.id"],
            name=constraint_name("fk_data_bootstrap_jobs_project_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "environment_id"],
            ["deployment_environments.workspace_id", "deployment_environments.id"],
            name=constraint_name("fk_data_bootstrap_jobs_environment_id"),
        ),
        sa.CheckConstraint(
            "version_no >= 1",
            name=constraint_name("ck_data_bootstrap_jobs_version_no"),
        ),
        sa.CheckConstraint(
            "source_kind IN ('HOST_PATH', 'DIRECT_UPLOAD')",
            name=constraint_name("ck_data_bootstrap_jobs_source_kind"),
        ),
        sa.CheckConstraint(
            "payload_kind IN ('SQLITE_DB', 'DIRECTORY_ARCHIVE', 'SQL_DUMP')",
            name=constraint_name("ck_data_bootstrap_jobs_payload_kind"),
        ),
        sa.CheckConstraint(
            "mode IN ('IF_EMPTY', 'BACKUP_AND_REPLACE')",
            name=constraint_name("ck_data_bootstrap_jobs_mode"),
        ),
        sa.CheckConstraint(
            "status IN ('PENDING', 'ACQUIRING_LOCK', 'PACKAGING', 'BACKING_UP', 'IMPORTING', 'SUCCEEDED', 'FAILED', 'ABORTED')",
            name=constraint_name("ck_data_bootstrap_jobs_status"),
        ),
    )
    op.create_index(
        constraint_name("ix_data_bootstrap_jobs_workspace_id_env_id_created_at"),
        "data_bootstrap_jobs",
        ["workspace_id", "environment_id", "created_at", "id"],
    )

    with op.batch_alter_table("deployment_environments") as batch:
        batch.add_column(
            sa.Column("locked_by_bootstrap_job_id", sa.String(36), nullable=True)
        )
        batch.add_column(
            sa.Column(
                "persistence_policy_json",
                sa.JSON(none_as_null=True),
                nullable=True,
            )
        )
        batch.create_foreign_key(
            constraint_name("fk_deployment_environments_locked_by_bootstrap_job_id"),
            "data_bootstrap_jobs",
            ["workspace_id", "locked_by_bootstrap_job_id"],
            ["workspace_id", "id"],
        )
        batch.drop_constraint(_CK_ENV_LOCK, type_="check")
        batch.create_check_constraint(
            _CK_ENV_LOCK,
            "(locked_until IS NULL) = (locked_by_release_id IS NULL AND locked_by_bootstrap_job_id IS NULL)",
        )
        batch.create_check_constraint(
            _CK_ENV_LOCK_EXCL,
            "NOT (locked_by_release_id IS NOT NULL AND locked_by_bootstrap_job_id IS NOT NULL)",
        )

    with op.batch_alter_table("releases") as batch:
        batch.add_column(
            sa.Column("migration_command_sha256", sa.String(64), nullable=True)
        )
        batch.add_column(
            sa.Column(
                "migration_result_json",
                sa.JSON(none_as_null=True),
                nullable=True,
            )
        )

    with op.batch_alter_table("development_host_commands") as batch:
        batch.drop_constraint(_CK_HOST_COMMANDS, type_="check")
        batch.create_check_constraint(
            _CK_HOST_COMMANDS,
            f"command_type IN ({_NEW_HOST_COMMANDS})",
        )


def downgrade() -> None:
    with op.batch_alter_table("development_host_commands") as batch:
        batch.drop_constraint(_CK_HOST_COMMANDS, type_="check")
        batch.create_check_constraint(
            _CK_HOST_COMMANDS,
            f"command_type IN ({_LEGACY_HOST_COMMANDS})",
        )

    with op.batch_alter_table("releases") as batch:
        batch.drop_column("migration_result_json")
        batch.drop_column("migration_command_sha256")

    with op.batch_alter_table("deployment_environments") as batch:
        batch.drop_constraint(_CK_ENV_LOCK_EXCL, type_="check")
        batch.drop_constraint(_CK_ENV_LOCK, type_="check")
        batch.create_check_constraint(
            _CK_ENV_LOCK,
            "(locked_until IS NULL) = (locked_by_release_id IS NULL)",
        )
        batch.drop_constraint(
            constraint_name("fk_deployment_environments_locked_by_bootstrap_job_id"),
            type_="foreignkey",
        )
        batch.drop_column("persistence_policy_json")
        batch.drop_column("locked_by_bootstrap_job_id")

    op.drop_index(
        constraint_name("ix_data_bootstrap_jobs_workspace_id_env_id_created_at"),
        table_name="data_bootstrap_jobs",
    )
    op.drop_table("data_bootstrap_jobs")
