"""Persist statistical evaluation evidence and remediation proposals."""

import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

_LEGACY_TRIGGERS = "'MANUAL', 'SCHEDULED', 'SCM_POLL', 'WEBHOOK', 'RETRY'"
_GUARD = "Cannot downgrade migration 0003 while REMEDIATION pipeline runs exist"


def upgrade() -> None:
    with op.batch_alter_table("pipeline_runs") as batch:
        batch.add_column(sa.Column("eval_plan_json", sa.JSON(none_as_null=True)))
        batch.drop_constraint("ck_pipeline_runs_trigger_type", type_="check")
        batch.create_check_constraint(
            "ck_pipeline_runs_trigger_type",
            f"trigger_type IN ({_LEGACY_TRIGGERS}, 'REMEDIATION')",
        )

    with op.batch_alter_table("eval_runs") as batch:
        batch.add_column(sa.Column("trial_stats_json", sa.JSON(none_as_null=True)))
        batch.add_column(sa.Column("cache_key_sha256", sa.String(64)))
        batch.add_column(sa.Column("cache_source_eval_run_id", sa.String(36)))
        batch.add_column(sa.Column("verified_evidence_sha256", sa.String(64)))
        batch.create_foreign_key(
            "fk_eval_runs_cache_source",
            "eval_runs",
            ["workspace_id", "cache_source_eval_run_id"],
            ["workspace_id", "id"],
        )
        batch.create_check_constraint(
            "ck_eval_runs_cache_not_self",
            "cache_source_eval_run_id IS NULL OR cache_source_eval_run_id <> id",
        )
        batch.create_index(
            "ix_eval_runs_cache_lookup",
            [
                "workspace_id",
                "project_id",
                "dataset_version_id",
                "commit_sha",
                "eval_config_hash",
                "total_trials",
                "cache_key_sha256",
                "status",
                "created_at",
            ],
        )

    with op.batch_alter_table("eval_case_results") as batch:
        batch.add_column(sa.Column("trial_stats_json", sa.JSON(none_as_null=True)))

    op.create_table(
        "remediation_proposals",
        sa.Column("project_id", sa.String(36), nullable=False),
        sa.Column("source_run_id", sa.String(36), nullable=False),
        sa.Column("diagnostic_report_id", sa.String(36), nullable=False),
        sa.Column("requested_by", sa.String(36), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("routing_tier", sa.String(8), nullable=False),
        sa.Column("model_profile_id", sa.String(64), nullable=False),
        sa.Column("model_config_sha256", sa.String(64), nullable=False),
        sa.Column("target_branch", sa.String(255), nullable=False),
        sa.Column("proposal_branch", sa.String(255), nullable=False),
        sa.Column("base_commit_sha", sa.String(64), nullable=False),
        sa.Column("source_paths_json", sa.JSON(none_as_null=True), nullable=False),
        sa.Column("patch_unified_diff", sa.Text(), nullable=True),
        sa.Column("patch_sha256", sa.String(64), nullable=True),
        sa.Column("touched_files_json", sa.JSON(none_as_null=True), nullable=True),
        sa.Column("summary", sa.Text(), nullable=True),
        sa.Column("generation_started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("preparation_token", sa.String(36), nullable=True),
        sa.Column("candidate_commit_sha", sa.String(64), nullable=True),
        sa.Column("verification_run_id", sa.String(36), nullable=True),
        sa.Column(
            "review_only", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
        sa.Column("approved_by", sa.String(36), nullable=True),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decision_note", sa.Text(), nullable=True),
        sa.Column("failure_code", sa.String(80), nullable=True),
        sa.Column("cancel_requested_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("version_no", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("workspace_id", sa.String(36), nullable=False),
        sa.Column("id", sa.String(36), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_remediation_proposals"),
        sa.UniqueConstraint(
            "workspace_id", "id", name="uq_remediation_proposals_workspace_id_id"
        ),
        sa.UniqueConstraint(
            "workspace_id",
            "project_id",
            "proposal_branch",
            name="uq_remediation_proposals_branch",
        ),
        sa.UniqueConstraint(
            "workspace_id",
            "verification_run_id",
            name="uq_remediation_proposals_verification_run",
        ),
        sa.UniqueConstraint(
            "workspace_id",
            "preparation_token",
            name="uq_remediation_proposals_preparation_token",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name="fk_remediation_proposals_workspace_id",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "project_id"],
            ["projects.workspace_id", "projects.id"],
            name="fk_remediation_proposals_project_id",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "source_run_id"],
            ["pipeline_runs.workspace_id", "pipeline_runs.id"],
            name="fk_remediation_proposals_source_run_id",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "diagnostic_report_id"],
            ["diagnostic_reports.workspace_id", "diagnostic_reports.id"],
            name="fk_remediation_proposals_diagnostic_report_id",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "verification_run_id"],
            ["pipeline_runs.workspace_id", "pipeline_runs.id"],
            name="fk_remediation_proposals_verification_run_id",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "requested_by"],
            ["users.workspace_id", "users.id"],
            name="fk_remediation_proposals_requested_by",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "approved_by"],
            ["users.workspace_id", "users.id"],
            name="fk_remediation_proposals_approved_by",
        ),
        sa.CheckConstraint("version_no >= 1", name="ck_remediation_proposals_version"),
        sa.CheckConstraint(
            "status IN ('DRAFT', 'PROPOSED', 'VERIFYING', 'VERIFIED_PASS', "
            "'VERIFIED_BLOCKED', 'APPROVED', 'REJECTED', 'FAILED', 'CANCELLED')",
            name="ck_remediation_proposals_status",
        ),
        sa.CheckConstraint(
            "routing_tier IN ('FAST', 'DEEP')", name="ck_remediation_proposals_tier"
        ),
        sa.CheckConstraint(
            "(status = 'APPROVED' AND approved_by IS NOT NULL AND approved_at IS NOT NULL) "
            "OR (status <> 'APPROVED' AND approved_by IS NULL AND approved_at IS NULL)",
            name="ck_remediation_proposals_approval",
        ),
        sa.CheckConstraint(
            "status NOT IN ('PROPOSED', 'VERIFYING', 'VERIFIED_PASS', 'VERIFIED_BLOCKED', 'APPROVED') "
            "OR (patch_unified_diff IS NOT NULL AND patch_sha256 IS NOT NULL "
            "AND touched_files_json IS NOT NULL)",
            name="ck_remediation_proposals_patch",
        ),
        sa.CheckConstraint(
            "status NOT IN ('VERIFIED_PASS', 'VERIFIED_BLOCKED') "
            "OR (verification_run_id IS NOT NULL AND candidate_commit_sha IS NOT NULL)",
            name="ck_remediation_proposals_verification",
        ),
    )
    op.create_index(
        "ix_remediation_proposals_source",
        "remediation_proposals",
        ["workspace_id", "source_run_id", "created_at", "id"],
    )
    op.create_index(
        "ix_remediation_proposals_status",
        "remediation_proposals",
        ["workspace_id", "status", "created_at", "id"],
    )
    op.create_index(
        "ix_remediation_proposals_project",
        "remediation_proposals",
        ["workspace_id", "project_id", "created_at", "id"],
    )


def downgrade() -> None:
    guards = (
        ("SELECT 1 FROM pipeline_runs WHERE trigger_type = 'REMEDIATION' LIMIT 1", _GUARD),
        ("SELECT 1 FROM remediation_proposals LIMIT 1",
         "Cannot downgrade migration 0003 while remediation proposals exist"),
    )
    for query, message in guards:
        if op.get_context().as_sql:
            # Offline PostgreSQL scripts must check the data when the script runs.
            op.execute(
                f"DO $$ BEGIN IF EXISTS ({query}) THEN "
                f"RAISE EXCEPTION '{message}'; END IF; END $$"
            )
        elif op.get_bind().scalar(sa.text(query)):
            raise RuntimeError(message)

    op.drop_table("remediation_proposals")

    with op.batch_alter_table("eval_case_results") as batch:
        batch.drop_column("trial_stats_json")

    with op.batch_alter_table("eval_runs") as batch:
        batch.drop_index("ix_eval_runs_cache_lookup")
        batch.drop_constraint("ck_eval_runs_cache_not_self", type_="check")
        batch.drop_constraint("fk_eval_runs_cache_source", type_="foreignkey")
        batch.drop_column("verified_evidence_sha256")
        batch.drop_column("cache_source_eval_run_id")
        batch.drop_column("cache_key_sha256")
        batch.drop_column("trial_stats_json")

    with op.batch_alter_table("pipeline_runs") as batch:
        batch.drop_constraint("ck_pipeline_runs_trigger_type", type_="check")
        batch.create_check_constraint(
            "ck_pipeline_runs_trigger_type", f"trigger_type IN ({_LEGACY_TRIGGERS})"
        )
        batch.drop_column("eval_plan_json")
