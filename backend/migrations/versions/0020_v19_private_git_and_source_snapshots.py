"""Add private Git network policy, expanded Git providers, and immutable Source Snapshots (v1.9)."""

import sqlalchemy as sa
from alembic import op

from app.models.base import constraint_name

revision = "0020"
down_revision = "0019"
branch_labels = None
depends_on = None

_LEGACY_PROVIDERS = "'github', 'gitee', 'local'"
_NEW_PROVIDERS = "'github', 'gitee', 'gitlab', 'gitea', 'generic_git', 'local'"
_CK_PROVIDERS = constraint_name("ck_projects_provider_values")

_LEGACY_HOST_COMMANDS = "'DISCOVER', 'START', 'STOP', 'OBSERVE'"
_NEW_HOST_COMMANDS = "'DISCOVER', 'START', 'STOP', 'OBSERVE', 'SNAPSHOT'"
_CK_HOST_COMMANDS = constraint_name("ck_development_host_commands_command_type")


def _guard_downgrade_rows(query: str, message: str) -> None:
    if op.get_context().as_sql:
        if op.get_context().dialect.name == "postgresql":
            op.execute(
                f"DO $$ BEGIN IF EXISTS ({query}) THEN RAISE EXCEPTION '{message}'; END IF; END $$"
            )
    elif op.get_bind().scalar(sa.text(query)):
        raise RuntimeError(message)


def upgrade() -> None:
    with op.batch_alter_table("workspaces") as batch:
        batch.add_column(
            sa.Column(
                "git_settings_json",
                sa.JSON(none_as_null=True),
                nullable=True,
            )
        )

    with op.batch_alter_table("projects") as batch:
        batch.drop_constraint(_CK_PROVIDERS, type_="check")
        batch.create_check_constraint(
            _CK_PROVIDERS,
            f"provider IS NULL OR provider IN ({_NEW_PROVIDERS})",
        )

    op.create_table(
        "source_snapshots",
        sa.Column("id", sa.String(36), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("workspace_id", sa.String(36), nullable=False),
        sa.Column("project_id", sa.String(36), nullable=False),
        sa.Column("artifact_id", sa.String(36), nullable=True),
        sa.Column("origin", sa.String(24), nullable=False),
        sa.Column("content_sha256", sa.String(64), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("file_count", sa.Integer(), nullable=False),
        sa.Column("label", sa.String(160), nullable=True),
        sa.Column("metadata_json", sa.JSON(none_as_null=True), nullable=False),
        sa.Column("archive_purged_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by", sa.String(36), nullable=True),
        sa.PrimaryKeyConstraint("id", name=constraint_name("pk_source_snapshots")),
        sa.UniqueConstraint(
            "workspace_id",
            "id",
            name=constraint_name("uq_source_snapshots_workspace_id_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=constraint_name("fk_source_snapshots_workspace_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "project_id"],
            ["projects.workspace_id", "projects.id"],
            name=constraint_name("fk_source_snapshots_project_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "artifact_id"],
            ["artifacts.workspace_id", "artifacts.id"],
            name=constraint_name("fk_source_snapshots_artifact_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "created_by"],
            ["users.workspace_id", "users.id"],
            name=constraint_name("fk_source_snapshots_created_by"),
        ),
        sa.CheckConstraint(
            "origin IN ('HOSTD_LOCAL', 'ARCHIVE_UPLOAD')",
            name=constraint_name("ck_source_snapshots_origin"),
        ),
        sa.CheckConstraint(
            "size_bytes > 0",
            name=constraint_name("ck_source_snapshots_size_bytes"),
        ),
        sa.CheckConstraint(
            "file_count >= 1",
            name=constraint_name("ck_source_snapshots_file_count"),
        ),
    )
    op.create_index(
        constraint_name("ix_source_snapshots_workspace_project_created"),
        "source_snapshots",
        ["workspace_id", "project_id", "created_at", "id"],
    )
    op.create_index(
        constraint_name("ix_source_snapshots_workspace_project_sha256"),
        "source_snapshots",
        ["workspace_id", "project_id", "content_sha256"],
    )
    op.create_index(
        constraint_name("ix_source_snapshots_workspace_artifact"),
        "source_snapshots",
        ["workspace_id", "artifact_id"],
    )

    op.create_table(
        "source_snapshot_grants",
        sa.Column("id", sa.String(36), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("workspace_id", sa.String(36), nullable=False),
        sa.Column("project_id", sa.String(36), nullable=False),
        sa.Column("snapshot_id", sa.String(36), nullable=False),
        sa.Column("target_kind", sa.String(24), nullable=False),
        sa.Column("target_id", sa.String(36), nullable=False),
        sa.Column("token_sha256", sa.String(64), nullable=False),
        sa.Column(
            "status", sa.String(16), nullable=False, server_default="ISSUED"
        ),
        sa.Column("fetch_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("max_fetches", sa.Integer(), nullable=False, server_default="5"),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint(
            "id", name=constraint_name("pk_source_snapshot_grants")
        ),
        sa.UniqueConstraint(
            "workspace_id",
            "id",
            name=constraint_name("uq_source_snapshot_grants_workspace_id_id"),
        ),
        sa.UniqueConstraint(
            "workspace_id",
            "token_sha256",
            name=constraint_name("uq_source_snapshot_grants_ws_token_sha256"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=constraint_name("fk_source_snapshot_grants_workspace_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "project_id"],
            ["projects.workspace_id", "projects.id"],
            name=constraint_name("fk_source_snapshot_grants_project_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "snapshot_id"],
            ["source_snapshots.workspace_id", "source_snapshots.id"],
            name=constraint_name("fk_source_snapshot_grants_snapshot_id"),
        ),
        sa.CheckConstraint(
            "target_kind IN ('PIPELINE_RUN', 'RELEASE')",
            name=constraint_name("ck_source_snapshot_grants_target_kind"),
        ),
        sa.CheckConstraint(
            "status IN ('ISSUED', 'REVOKED', 'EXPIRED')",
            name=constraint_name("ck_source_snapshot_grants_status"),
        ),
        sa.CheckConstraint(
            "fetch_count >= 0 AND max_fetches >= 1 AND fetch_count <= max_fetches",
            name=constraint_name("ck_source_snapshot_grants_fetch_bounds"),
        ),
    )
    op.create_index(
        constraint_name("ix_source_snapshot_grants_ws_target"),
        "source_snapshot_grants",
        ["workspace_id", "target_kind", "target_id", "status"],
    )
    op.create_index(
        constraint_name("ix_source_snapshot_grants_ws_snapshot"),
        "source_snapshot_grants",
        ["workspace_id", "snapshot_id"],
    )

    with op.batch_alter_table("pipeline_runs") as batch:
        batch.add_column(sa.Column("source_snapshot_id", sa.String(36), nullable=True))
        batch.create_foreign_key(
            constraint_name("fk_pipeline_runs_source_snapshot_id"),
            "source_snapshots",
            ["workspace_id", "source_snapshot_id"],
            ["workspace_id", "id"],
        )
    op.create_index(
        constraint_name("ix_pipeline_runs_workspace_id_source_snapshot_id"),
        "pipeline_runs",
        ["workspace_id", "source_snapshot_id"],
    )

    with op.batch_alter_table("development_host_commands") as batch:
        batch.drop_constraint(_CK_HOST_COMMANDS, type_="check")
        batch.create_check_constraint(
            _CK_HOST_COMMANDS,
            f"command_type IN ({_NEW_HOST_COMMANDS})",
        )


def downgrade() -> None:
    _guard_downgrade_rows(
        "SELECT 1 FROM development_host_commands WHERE command_type = 'SNAPSHOT' LIMIT 1",
        "Cannot downgrade migration 0020 while SNAPSHOT host commands exist",
    )
    _guard_downgrade_rows(
        "SELECT 1 FROM projects WHERE provider IN ('gitlab', 'gitea', 'generic_git') LIMIT 1",
        "Cannot downgrade migration 0020 while gitlab/gitea/generic_git projects exist",
    )

    with op.batch_alter_table("development_host_commands") as batch:
        batch.drop_constraint(_CK_HOST_COMMANDS, type_="check")
        batch.create_check_constraint(
            _CK_HOST_COMMANDS,
            f"command_type IN ({_LEGACY_HOST_COMMANDS})",
        )

    op.drop_index(
        constraint_name("ix_pipeline_runs_workspace_id_source_snapshot_id"),
        table_name="pipeline_runs",
    )
    with op.batch_alter_table("pipeline_runs") as batch:
        batch.drop_constraint(
            constraint_name("fk_pipeline_runs_source_snapshot_id"),
            type_="foreignkey",
        )
        batch.drop_column("source_snapshot_id")

    op.drop_index(
        constraint_name("ix_source_snapshot_grants_ws_snapshot"),
        table_name="source_snapshot_grants",
    )
    op.drop_index(
        constraint_name("ix_source_snapshot_grants_ws_target"),
        table_name="source_snapshot_grants",
    )
    op.drop_table("source_snapshot_grants")

    op.drop_index(
        constraint_name("ix_source_snapshots_workspace_artifact"),
        table_name="source_snapshots",
    )
    op.drop_index(
        constraint_name("ix_source_snapshots_workspace_project_sha256"),
        table_name="source_snapshots",
    )
    op.drop_index(
        constraint_name("ix_source_snapshots_workspace_project_created"),
        table_name="source_snapshots",
    )
    op.drop_table("source_snapshots")

    with op.batch_alter_table("projects") as batch:
        batch.drop_constraint(_CK_PROVIDERS, type_="check")
        batch.create_check_constraint(
            _CK_PROVIDERS,
            f"provider IS NULL OR provider IN ({_LEGACY_PROVIDERS})",
        )

    with op.batch_alter_table("workspaces") as batch:
        batch.drop_column("git_settings_json")
