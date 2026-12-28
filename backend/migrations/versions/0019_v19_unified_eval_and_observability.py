"""Retire judge_calibrations and add unified eval engine + observability schema (v1.9)."""

import sqlalchemy as sa
from alembic import op

from app.models.base import constraint_name

revision = "0019"
down_revision = "0018"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("workspaces") as batch:
        batch.add_column(
            sa.Column(
                "observability_settings_json",
                sa.JSON(none_as_null=True),
                nullable=True,
            )
        )

    with op.batch_alter_table("eval_runs") as batch:
        batch.drop_constraint(
            constraint_name("fk_eval_runs_judge_calibration_id"),
            type_="foreignkey",
        )
        batch.drop_column("judge_calibration_id")
        batch.add_column(
            sa.Column(
                "engines_json",
                sa.JSON(none_as_null=True),
                nullable=True,
            )
        )
        batch.add_column(
            sa.Column(
                "engine_versions_json",
                sa.JSON(none_as_null=True),
                nullable=True,
            )
        )

    with op.batch_alter_table("eval_case_results") as batch:
        batch.add_column(sa.Column("external_trace_id", sa.String(128), nullable=True))
        batch.add_column(sa.Column("external_trace_url", sa.String(512), nullable=True))

    op.drop_index(
        constraint_name("ix_judge_calibrations_project_created"),
        table_name="judge_calibrations",
    )
    op.drop_index(
        constraint_name("ix_judge_calibrations_project_fp_status"),
        table_name="judge_calibrations",
    )
    op.drop_table("judge_calibrations")


def downgrade() -> None:
    op.create_table(
        "judge_calibrations",
        sa.Column("id", sa.String(36), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("workspace_id", sa.String(36), nullable=False),
        sa.Column("version_no", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("project_id", sa.String(36), nullable=False),
        sa.Column("risk_tier", sa.String(32), nullable=False),
        sa.Column("preset_version", sa.String(32), nullable=False, server_default="v1"),
        sa.Column("preset_snapshot_json", sa.JSON(none_as_null=True), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("judge_model", sa.String(160), nullable=False),
        sa.Column("resolved_model_revision", sa.String(160), nullable=False),
        sa.Column("scoring_prompt_sha256", sa.String(64), nullable=False),
        sa.Column("rubric_sha256", sa.String(64), nullable=False),
        sa.Column("sampling_decoding_params_sha256", sa.String(64), nullable=False),
        sa.Column("calibration_dataset_version_id", sa.String(36), nullable=False),
        sa.Column("evidence_dependency_sha256", sa.String(64), nullable=True),
        sa.Column("fingerprint_sha256", sa.String(64), nullable=False),
        sa.Column("independent_family_count", sa.Integer(), nullable=False),
        sa.Column("human_fail_count", sa.Integer(), nullable=False),
        sa.Column("false_pass_count", sa.Integer(), nullable=False),
        sa.Column("human_pass_count", sa.Integer(), nullable=False),
        sa.Column("false_block_count", sa.Integer(), nullable=False),
        sa.Column("critical_human_fail_count", sa.Integer(), nullable=False),
        sa.Column("critical_false_pass_count", sa.Integer(), nullable=False),
        sa.Column("unknown_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("raw_llm_agreement", sa.Numeric(12, 6), nullable=True),
        sa.Column("hybrid_agreement", sa.Numeric(12, 6), nullable=True),
        sa.Column("observed_fpr", sa.Numeric(12, 6), nullable=True),
        sa.Column("fpr_ci95_upper", sa.Numeric(12, 6), nullable=True),
        sa.Column("critical_observed_fpr", sa.Numeric(12, 6), nullable=True),
        sa.Column("critical_fpr_ci95_upper", sa.Numeric(12, 6), nullable=True),
        sa.Column("observed_fbr", sa.Numeric(12, 6), nullable=True),
        sa.Column("citation_existence_rate", sa.Numeric(12, 6), nullable=True),
        sa.Column("citation_integrity_rate", sa.Numeric(12, 6), nullable=True),
        sa.Column("citation_support_rate", sa.Numeric(12, 6), nullable=True),
        sa.Column(
            "stats_method_version",
            sa.String(48),
            nullable=False,
            server_default="CLOPPER_PEARSON_ONE_SIDED_EXACT_V1",
        ),
        sa.Column("details_json", sa.JSON(none_as_null=True), nullable=False),
        sa.Column("source_eval_run_id", sa.String(36), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("invalidated_reason", sa.Text(), nullable=True),
        sa.Column("calibrated_by", sa.String(36), nullable=True),
        sa.PrimaryKeyConstraint("id", name=constraint_name("pk_judge_calibrations")),
        sa.UniqueConstraint(
            "workspace_id",
            "id",
            name=constraint_name("uq_judge_calibrations_workspace_id_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=constraint_name("fk_judge_calibrations_workspace_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "project_id"],
            ["projects.workspace_id", "projects.id"],
            name=constraint_name("fk_judge_calibrations_project_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "calibration_dataset_version_id"],
            ["eval_dataset_versions.workspace_id", "eval_dataset_versions.id"],
            name=constraint_name("fk_judge_calibrations_dataset_version_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "source_eval_run_id"],
            ["eval_runs.workspace_id", "eval_runs.id"],
            name=constraint_name("fk_judge_calibrations_source_eval_run_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "calibrated_by"],
            ["users.workspace_id", "users.id"],
            name=constraint_name("fk_judge_calibrations_calibrated_by"),
        ),
        sa.CheckConstraint(
            "version_no >= 1", name=constraint_name("ck_judge_calibrations_version_no")
        ),
        sa.CheckConstraint(
            "risk_tier IN ('DEV_EXPLORATORY', 'STANDARD_PRODUCTION', 'HIGH_RISK_PRODUCTION')",
            name=constraint_name("ck_judge_calibrations_risk_tier"),
        ),
        sa.CheckConstraint(
            "status IN ('PENDING', 'QUALIFIED', 'FAILED', 'INSUFFICIENT_EVIDENCE', 'INVALIDATED', 'EXPIRED')",
            name=constraint_name("ck_judge_calibrations_status"),
        ),
        sa.CheckConstraint(
            "independent_family_count >= 0 AND human_fail_count >= 0 "
            "AND false_pass_count >= 0 AND false_pass_count <= human_fail_count "
            "AND human_pass_count >= 0 AND false_block_count >= 0 "
            "AND false_block_count <= human_pass_count "
            "AND critical_human_fail_count >= 0 AND critical_false_pass_count >= 0 "
            "AND critical_false_pass_count <= critical_human_fail_count "
            "AND unknown_count >= 0",
            name=constraint_name("ck_judge_calibrations_counts"),
        ),
    )
    op.create_index(
        constraint_name("ix_judge_calibrations_project_fp_status"),
        "judge_calibrations",
        ["workspace_id", "project_id", "fingerprint_sha256", "status"],
    )
    op.create_index(
        constraint_name("ix_judge_calibrations_project_created"),
        "judge_calibrations",
        ["workspace_id", "project_id", "created_at", "id"],
    )

    with op.batch_alter_table("eval_case_results") as batch:
        batch.drop_column("external_trace_url")
        batch.drop_column("external_trace_id")

    with op.batch_alter_table("eval_runs") as batch:
        batch.drop_column("engine_versions_json")
        batch.drop_column("engines_json")
        batch.add_column(sa.Column("judge_calibration_id", sa.String(36), nullable=True))
        batch.create_foreign_key(
            constraint_name("fk_eval_runs_judge_calibration_id"),
            "judge_calibrations",
            ["workspace_id", "judge_calibration_id"],
            ["workspace_id", "id"],
        )

    with op.batch_alter_table("workspaces") as batch:
        batch.drop_column("observability_settings_json")
