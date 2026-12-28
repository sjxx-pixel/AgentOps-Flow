"""Add durable remediation_attempts ledger and remediation root/diagnostic columns (v1.7 P12-A)."""

import sqlalchemy as sa
from alembic import op

from app.models.base import UTCDateTime, constraint_name

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("projects") as batch:
        batch.add_column(
            sa.Column(
                "remediation_allowed_roots_json",
                sa.JSON(none_as_null=True),
                nullable=True,
            )
        )

    with op.batch_alter_table("remediation_proposals") as batch:
        batch.add_column(
            sa.Column(
                "allowed_source_roots_json",
                sa.JSON(none_as_null=True),
                nullable=True,
            )
        )
        batch.add_column(
            sa.Column(
                "failure_details_json",
                sa.JSON(none_as_null=True),
                nullable=True,
            )
        )

    op.create_table(
        "remediation_attempts",
        sa.Column("id", sa.String(36), nullable=False),
        sa.Column("workspace_id", sa.String(36), nullable=False),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("project_id", sa.String(36), nullable=False),
        sa.Column("source_pipeline_run_id", sa.String(36), nullable=False),
        sa.Column("proposal_id", sa.String(36), nullable=False),
        sa.Column("requested_by", sa.String(36), nullable=False),
        sa.Column(
            "attempt_status",
            sa.String(24),
            nullable=False,
            server_default="CLAIMED",
        ),
        sa.PrimaryKeyConstraint(
            "id", name=constraint_name("pk_remediation_attempts")
        ),
        sa.UniqueConstraint(
            "workspace_id",
            "id",
            name=constraint_name("uq_remediation_attempts_workspace_id_id"),
        ),
        sa.UniqueConstraint(
            "workspace_id",
            "source_pipeline_run_id",
            name=constraint_name("uq_remediation_attempts_ws_source_run"),
        ),
        sa.UniqueConstraint(
            "workspace_id",
            "proposal_id",
            name=constraint_name("uq_remediation_attempts_ws_proposal"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=constraint_name("fk_remediation_attempts_workspace_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "project_id"],
            ["projects.workspace_id", "projects.id"],
            name=constraint_name("fk_remediation_attempts_project_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "source_pipeline_run_id"],
            ["pipeline_runs.workspace_id", "pipeline_runs.id"],
            name=constraint_name("fk_remediation_attempts_source_run_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "proposal_id"],
            ["remediation_proposals.workspace_id", "remediation_proposals.id"],
            name=constraint_name("fk_remediation_attempts_proposal_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "requested_by"],
            ["users.workspace_id", "users.id"],
            name=constraint_name("fk_remediation_attempts_requested_by"),
        ),
        sa.CheckConstraint(
            "attempt_status IN ('CLAIMED', 'COMPLETED', 'FAILED', 'CANCELLED')",
            name=constraint_name("ck_remediation_attempts_status"),
        ),
    )
    op.create_index(
        constraint_name("ix_remediation_attempts_project"),
        "remediation_attempts",
        ["workspace_id", "project_id", "created_at", "id"],
    )

    op.execute(
        sa.text(
            "INSERT INTO remediation_attempts "
            "(id, workspace_id, created_at, project_id, source_pipeline_run_id, "
            "proposal_id, requested_by, attempt_status) "
            "SELECT ranked.id, ranked.workspace_id, ranked.created_at, ranked.project_id, "
            "ranked.source_run_id, ranked.id, ranked.requested_by, "
            "CASE "
            "WHEN ranked.status = 'FAILED' THEN 'FAILED' "
            "WHEN ranked.status = 'CANCELLED' THEN 'CANCELLED' "
            "WHEN ranked.status IN ('PROPOSED', 'VERIFIED_PASS', 'VERIFIED_BLOCKED', 'APPROVED', 'REJECTED') "
            "THEN 'COMPLETED' "
            "ELSE 'CLAIMED' END "
            "FROM ("
            "SELECT id, workspace_id, created_at, project_id, source_run_id, "
            "requested_by, status, "
            "ROW_NUMBER() OVER (PARTITION BY workspace_id, source_run_id ORDER BY created_at ASC, id ASC) AS rn "
            "FROM remediation_proposals"
            ") AS ranked "
            "WHERE ranked.rn = 1"
        )
    )


def downgrade() -> None:
    op.drop_index(
        constraint_name("ix_remediation_attempts_project"),
        table_name="remediation_attempts",
    )
    op.drop_table("remediation_attempts")

    with op.batch_alter_table("remediation_proposals") as batch:
        batch.drop_column("failure_details_json")
        batch.drop_column("allowed_source_roots_json")

    with op.batch_alter_table("projects") as batch:
        batch.drop_column("remediation_allowed_roots_json")
