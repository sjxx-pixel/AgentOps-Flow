"""Add v1.4-B attested evaluation executions, Wire Protocol v2 columns, and execution spec pinning."""

import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None

_DOWNGRADE_GUARD = (
    "Cannot downgrade migration 0005 while attested or Wire v2 evaluation evidence exists"
)


def upgrade() -> None:
    with op.batch_alter_table("pipeline_runs") as batch:
        batch.add_column(sa.Column("execution_spec_sha256", sa.String(64), nullable=True))

    op.create_table(
        "eval_executions",
        sa.Column("id", sa.String(36), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("workspace_id", sa.String(36), nullable=False),
        sa.Column("version_no", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("project_id", sa.String(36), nullable=False),
        sa.Column("pipeline_run_id", sa.String(36), nullable=False),
        sa.Column("dataset_version_id", sa.String(36), nullable=False),
        sa.Column(
            "execution_mode",
            sa.String(24),
            nullable=False,
            server_default="PLATFORM_ATTESTED",
        ),
        sa.Column("status", sa.String(24), nullable=False, server_default="ISSUED"),
        sa.Column("challenge_sha256", sa.String(64), nullable=False),
        sa.Column("sealed_challenge", sa.Text(), nullable=True),
        sa.Column("sealed_challenge_key_version", sa.String(32), nullable=True),
        sa.Column("input_fetch_token_sha256", sa.String(64), nullable=False),
        sa.Column("dataset_input_sha256", sa.String(64), nullable=False),
        sa.Column("dataset_full_sha256", sa.String(64), nullable=False),
        sa.Column("dataset_artifact_id", sa.String(36), nullable=True),
        sa.Column("authoritative_config_sha256", sa.String(64), nullable=False),
        sa.Column("verifier_key_id", sa.String(64), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("manifest_sha256", sa.String(64), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_eval_executions"),
        sa.UniqueConstraint(
            "workspace_id", "id", name="uq_eval_executions_workspace_id_id"
        ),
        sa.UniqueConstraint(
            "workspace_id",
            "challenge_sha256",
            name="uq_eval_executions_workspace_challenge",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name="fk_eval_executions_workspace_id",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "project_id"],
            ["projects.workspace_id", "projects.id"],
            name="fk_eval_executions_project_id",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "pipeline_run_id"],
            ["pipeline_runs.workspace_id", "pipeline_runs.id"],
            name="fk_eval_executions_pipeline_run_id",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "dataset_version_id"],
            ["eval_dataset_versions.workspace_id", "eval_dataset_versions.id"],
            name="fk_eval_executions_dataset_version_id",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "dataset_artifact_id"],
            ["artifacts.workspace_id", "artifacts.id"],
            name="fk_eval_executions_dataset_artifact_id",
        ),
        sa.CheckConstraint("version_no >= 1", name="ck_eval_executions_version_no"),
        sa.CheckConstraint(
            "execution_mode IN ('LEGACY_INLINE', 'PLATFORM_ATTESTED')",
            name="ck_eval_executions_execution_mode",
        ),
        sa.CheckConstraint(
            "status IN ('ISSUED', 'CONSUMED', 'EXPIRED', 'REVOKED', 'FAILED')",
            name="ck_eval_executions_status",
        ),
    )
    op.create_index(
        "ix_eval_executions_workspace_pipeline_run",
        "eval_executions",
        ["workspace_id", "pipeline_run_id"],
    )
    op.create_index(
        "uq_eval_executions_active_run_dataset",
        "eval_executions",
        ["workspace_id", "pipeline_run_id", "dataset_version_id"],
        unique=True,
        sqlite_where=sa.text("status IN ('ISSUED', 'CONSUMED')"),
        postgresql_where=sa.text("status IN ('ISSUED', 'CONSUMED')"),
    )

    with op.batch_alter_table("eval_runs") as batch:
        batch.add_column(sa.Column("execution_id", sa.String(36), nullable=True))
        batch.add_column(
            sa.Column("wire_version", sa.Integer(), nullable=False, server_default="1")
        )
        batch.add_column(
            sa.Column("authoritative_config_sha256", sa.String(64), nullable=True)
        )
        batch.add_column(
            sa.Column("evidence_manifest_sha256", sa.String(64), nullable=True)
        )
        batch.add_column(sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True))
        batch.create_foreign_key(
            "fk_eval_runs_execution_id",
            "eval_executions",
            ["workspace_id", "execution_id"],
            ["workspace_id", "id"],
        )
        batch.create_unique_constraint(
            "uq_eval_runs_workspace_execution_id",
            ["workspace_id", "execution_id"],
        )
        batch.create_check_constraint(
            "ck_eval_runs_wire_version",
            "wire_version IN (1, 2)",
        )


def downgrade() -> None:
    guard_queries = (
        "SELECT 1 FROM eval_runs "
        "WHERE wire_version = 2 OR execution_id IS NOT NULL OR trust_level = 'ATTESTED' LIMIT 1",
        "SELECT 1 FROM eval_executions LIMIT 1",
    )
    if op.get_context().as_sql:
        for query in guard_queries:
            op.execute(
                f"DO $$ BEGIN IF EXISTS ({query}) THEN "
                f"RAISE EXCEPTION '{_DOWNGRADE_GUARD}'; END IF; END $$"
            )
    else:
        bind = op.get_bind()
        for query in guard_queries:
            if bind.scalar(sa.text(query)):
                raise RuntimeError(_DOWNGRADE_GUARD)

    with op.batch_alter_table("eval_runs") as batch:
        batch.drop_constraint("ck_eval_runs_wire_version", type_="check")
        batch.drop_constraint("uq_eval_runs_workspace_execution_id", type_="unique")
        batch.drop_constraint("fk_eval_runs_execution_id", type_="foreignkey")
        batch.drop_column("verified_at")
        batch.drop_column("evidence_manifest_sha256")
        batch.drop_column("authoritative_config_sha256")
        batch.drop_column("wire_version")
        batch.drop_column("execution_id")

    op.drop_index("uq_eval_executions_active_run_dataset", table_name="eval_executions")
    op.drop_index("ix_eval_executions_workspace_pipeline_run", table_name="eval_executions")
    op.drop_table("eval_executions")

    with op.batch_alter_table("pipeline_runs") as batch:
        batch.drop_column("execution_spec_sha256")
