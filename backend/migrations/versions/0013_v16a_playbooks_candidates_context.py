"""Add project_context_notes, test_generation_runs, evaluation_candidates, and EvalDatasetVersion approval_manifest_json (v1.6-A P11-B)."""

import sqlalchemy as sa
from alembic import op

from app.models.base import ExactNumeric, constraint_name

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("eval_dataset_versions") as batch_op:
        batch_op.add_column(
            sa.Column("approval_manifest_json", sa.JSON(), nullable=True)
        )

    op.create_table(
        "project_context_notes",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("workspace_id", sa.String(36), nullable=False),
        sa.Column("version_no", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("project_id", sa.String(36), nullable=False),
        sa.Column("kind", sa.String(24), nullable=False),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("body_json", sa.JSON(), nullable=False),
        sa.Column("source_refs_json", sa.JSON(), nullable=False),
        sa.Column(
            "sensitivity_level",
            sa.String(16),
            nullable=False,
            server_default="INTERNAL",
        ),
        sa.Column(
            "allow_external_llm",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
        sa.Column("content_sha256", sa.String(64), nullable=False),
        sa.Column(
            "review_status", sa.String(16), nullable=False, server_default="DRAFT"
        ),
        sa.Column("reviewed_content_sha256", sa.String(64), nullable=True),
        sa.Column("reviewed_by", sa.String(120), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint(
            "workspace_id",
            "id",
            name=constraint_name("uq_project_context_notes_workspace_id_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=constraint_name("fk_project_context_notes_workspace_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "project_id"],
            ["projects.workspace_id", "projects.id"],
            name=constraint_name("fk_project_context_notes_project_id"),
        ),
        sa.CheckConstraint(
            "version_no >= 1", name=constraint_name("ck_project_context_notes_version_no")
        ),
        sa.CheckConstraint(
            "kind IN ('SPEC', 'RULE', 'LESSON', 'CONSTRAINT', 'TOOL_CONTRACT', 'STATE_MACHINE')",
            name=constraint_name("ck_project_context_notes_kind"),
        ),
        sa.CheckConstraint(
            "sensitivity_level IN ('PUBLIC', 'INTERNAL', 'RESTRICTED')",
            name=constraint_name("ck_project_context_notes_sensitivity_level"),
        ),
        sa.CheckConstraint(
            "review_status IN ('DRAFT', 'APPROVED', 'REJECTED')",
            name=constraint_name("ck_project_context_notes_review_status"),
        ),
        sa.CheckConstraint(
            "(review_status = 'APPROVED' AND reviewed_content_sha256 IS NOT NULL AND reviewed_by IS NOT NULL AND reviewed_at IS NOT NULL) "
            "OR (review_status IN ('DRAFT', 'REJECTED'))",
            name=constraint_name("ck_project_context_notes_approval_consistency"),
        ),
    )
    op.create_index(
        constraint_name("ix_project_context_notes_ws_project_status"),
        "project_context_notes",
        ["workspace_id", "project_id", "review_status"],
    )

    op.create_table(
        "test_generation_runs",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("workspace_id", sa.String(36), nullable=False),
        sa.Column("version_no", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("project_id", sa.String(36), nullable=False),
        sa.Column("dataset_id", sa.String(36), nullable=False),
        sa.Column("requested_by", sa.String(120), nullable=False),
        sa.Column("producer", sa.String(24), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="RUNNING"),
        sa.Column("playbook_id", sa.String(80), nullable=True),
        sa.Column("playbook_version", sa.String(32), nullable=True),
        sa.Column("playbook_sha256", sa.String(64), nullable=True),
        sa.Column("context_sha256", sa.String(64), nullable=False),
        sa.Column("generation_config_json", sa.JSON(), nullable=False),
        sa.Column("source_manifest_json", sa.JSON(), nullable=False),
        sa.Column("probe_applicability_json", sa.JSON(), nullable=False),
        sa.Column("egress_json", sa.JSON(), nullable=False),
        sa.Column("request_sha256", sa.String(64), nullable=False),
        sa.Column("candidate_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "rejected_draft_count", sa.Integer(), nullable=False, server_default="0"
        ),
        sa.Column("cost_usd", ExactNumeric(), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint(
            "workspace_id",
            "id",
            name=constraint_name("uq_test_generation_runs_workspace_id_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=constraint_name("fk_test_generation_runs_workspace_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "project_id"],
            ["projects.workspace_id", "projects.id"],
            name=constraint_name("fk_test_generation_runs_project_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "dataset_id"],
            ["eval_datasets.workspace_id", "eval_datasets.id"],
            name=constraint_name("fk_test_generation_runs_dataset_id"),
        ),
        sa.CheckConstraint(
            "version_no >= 1", name=constraint_name("ck_test_generation_runs_version_no")
        ),
        sa.CheckConstraint(
            "producer IN ('HUMAN', 'NATIVE_TEMPLATE', 'NATIVE_LLM')",
            name=constraint_name("ck_test_generation_runs_producer"),
        ),
        sa.CheckConstraint(
            "status IN ('RUNNING', 'SUCCEEDED', 'FAILED')",
            name=constraint_name("ck_test_generation_runs_status"),
        ),
    )
    op.create_index(
        constraint_name("ix_test_generation_runs_ws_project_status"),
        "test_generation_runs",
        ["workspace_id", "project_id", "status"],
    )
    op.create_index(
        constraint_name("ix_test_generation_runs_ws_dataset_created"),
        "test_generation_runs",
        ["workspace_id", "dataset_id", "created_at"],
    )

    op.create_table(
        "evaluation_candidates",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("workspace_id", sa.String(36), nullable=False),
        sa.Column("version_no", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("project_id", sa.String(36), nullable=False),
        sa.Column("dataset_id", sa.String(36), nullable=False),
        sa.Column("generation_run_id", sa.String(36), nullable=True),
        sa.Column("case_key", sa.String(160), nullable=False),
        sa.Column("case_json", sa.JSON(), nullable=False),
        sa.Column("provenance_json", sa.JSON(), nullable=False),
        sa.Column("content_sha256", sa.String(64), nullable=False),
        sa.Column(
            "approval_status", sa.String(16), nullable=False, server_default="DRAFT"
        ),
        sa.Column("approved_content_sha256", sa.String(64), nullable=True),
        sa.Column("approved_by", sa.String(120), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("review_reason", sa.Text(), nullable=True),
        sa.Column("published_dataset_version_id", sa.String(36), nullable=True),
        sa.UniqueConstraint(
            "workspace_id",
            "id",
            name=constraint_name("uq_evaluation_candidates_workspace_id_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=constraint_name("fk_evaluation_candidates_workspace_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "project_id"],
            ["projects.workspace_id", "projects.id"],
            name=constraint_name("fk_evaluation_candidates_project_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "dataset_id"],
            ["eval_datasets.workspace_id", "eval_datasets.id"],
            name=constraint_name("fk_evaluation_candidates_dataset_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "generation_run_id"],
            ["test_generation_runs.workspace_id", "test_generation_runs.id"],
            name=constraint_name("fk_evaluation_candidates_generation_run_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "published_dataset_version_id"],
            ["eval_dataset_versions.workspace_id", "eval_dataset_versions.id"],
            name=constraint_name("fk_evaluation_candidates_published_version_id"),
        ),
        sa.CheckConstraint(
            "version_no >= 1", name=constraint_name("ck_evaluation_candidates_version_no")
        ),
        sa.CheckConstraint(
            "approval_status IN ('DRAFT', 'APPROVED', 'REJECTED', 'SUPERSEDED')",
            name=constraint_name("ck_evaluation_candidates_approval_status"),
        ),
        sa.CheckConstraint(
            "(approval_status = 'APPROVED' AND approved_content_sha256 IS NOT NULL AND approved_by IS NOT NULL AND reviewed_at IS NOT NULL) "
            "OR (approval_status <> 'APPROVED')",
            name=constraint_name("ck_evaluation_candidates_approval_consistency"),
        ),
    )
    op.create_index(
        constraint_name("ix_evaluation_candidates_ws_dataset_status"),
        "evaluation_candidates",
        ["workspace_id", "dataset_id", "approval_status"],
    )
    op.create_index(
        constraint_name("ix_evaluation_candidates_ws_dataset_sha"),
        "evaluation_candidates",
        ["workspace_id", "dataset_id", "content_sha256"],
    )
    op.create_index(
        constraint_name("ix_evaluation_candidates_ws_project"),
        "evaluation_candidates",
        ["workspace_id", "project_id"],
    )


def downgrade() -> None:
    op.drop_index(
        constraint_name("ix_evaluation_candidates_ws_project"),
        table_name="evaluation_candidates",
    )
    op.drop_index(
        constraint_name("ix_evaluation_candidates_ws_dataset_sha"),
        table_name="evaluation_candidates",
    )
    op.drop_index(
        constraint_name("ix_evaluation_candidates_ws_dataset_status"),
        table_name="evaluation_candidates",
    )
    op.drop_table("evaluation_candidates")

    op.drop_index(
        constraint_name("ix_test_generation_runs_ws_dataset_created"),
        table_name="test_generation_runs",
    )
    op.drop_index(
        constraint_name("ix_test_generation_runs_ws_project_status"),
        table_name="test_generation_runs",
    )
    op.drop_table("test_generation_runs")

    op.drop_index(
        constraint_name("ix_project_context_notes_ws_project_status"),
        table_name="project_context_notes",
    )
    op.drop_table("project_context_notes")

    with op.batch_alter_table("eval_dataset_versions") as batch_op:
        batch_op.drop_column("approval_manifest_json")
