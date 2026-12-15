"""Add v1.4-B closure schema: eval_call_records, judge_calibrations, gate_human_reviews, derived_status, artifact binding, and dual-mode remediation."""

import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None

_DOWNGRADE_GUARD = (
    "Cannot downgrade migration 0007 while v1.4-B call records, judge calibrations, or gate reviews exist"
)


def upgrade() -> None:
    op.create_table(
        "eval_call_records",
        sa.Column("id", sa.String(36), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("workspace_id", sa.String(36), nullable=False),
        sa.Column("eval_run_id", sa.String(36), nullable=False),
        sa.Column("case_result_id", sa.String(36), nullable=True),
        sa.Column("trial_index", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("call_role", sa.String(24), nullable=False),
        sa.Column("sequence_no", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("model_profile_id", sa.String(64), nullable=True),
        sa.Column("model_name", sa.String(160), nullable=True),
        sa.Column("resolved_model_revision", sa.String(160), nullable=True),
        sa.Column("protocol", sa.String(40), nullable=True),
        sa.Column("status", sa.String(16), nullable=False, server_default="OK"),
        sa.Column("latency_ms", sa.Numeric(12, 6), nullable=True),
        sa.Column("prompt_tokens", sa.Integer(), nullable=True),
        sa.Column("completion_tokens", sa.Integer(), nullable=True),
        sa.Column("cost_usd", sa.Numeric(12, 6), nullable=True),
        sa.Column("request_sha256", sa.String(64), nullable=True),
        sa.Column("response_sha256", sa.String(64), nullable=True),
        sa.Column("raw_artifact_id", sa.String(36), nullable=True),
        sa.Column("error_code", sa.String(80), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_eval_call_records"),
        sa.UniqueConstraint(
            "workspace_id", "id", name="uq_eval_call_records_workspace_id_id"
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name="fk_eval_call_records_workspace_id",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "eval_run_id"],
            ["eval_runs.workspace_id", "eval_runs.id"],
            name="fk_eval_call_records_eval_run_id",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "case_result_id"],
            ["eval_case_results.workspace_id", "eval_case_results.id"],
            name="fk_eval_call_records_case_result_id",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "raw_artifact_id"],
            ["artifacts.workspace_id", "artifacts.id"],
            name="fk_eval_call_records_raw_artifact_id",
        ),
        sa.CheckConstraint(
            "trial_index >= 1", name="ck_eval_call_records_trial_index"
        ),
        sa.CheckConstraint(
            "sequence_no >= 0", name="ck_eval_call_records_sequence_no"
        ),
        sa.CheckConstraint(
            "call_role IN ('TARGET', 'JUDGE', 'VERIFIER', 'TOOL', 'RETRIEVAL')",
            name="ck_eval_call_records_call_role",
        ),
        sa.CheckConstraint(
            "status IN ('OK', 'ERROR', 'TIMEOUT')",
            name="ck_eval_call_records_status",
        ),
        sa.CheckConstraint(
            "latency_ms IS NULL OR (latency_ms >= 0 AND latency_ms < 1000000)",
            name="ck_eval_call_records_latency_ms",
        ),
        sa.CheckConstraint(
            "prompt_tokens IS NULL OR prompt_tokens >= 0",
            name="ck_eval_call_records_prompt_tokens",
        ),
        sa.CheckConstraint(
            "completion_tokens IS NULL OR completion_tokens >= 0",
            name="ck_eval_call_records_completion_tokens",
        ),
        sa.CheckConstraint(
            "cost_usd IS NULL OR (cost_usd >= 0 AND cost_usd < 1000000)",
            name="ck_eval_call_records_cost_usd",
        ),
    )
    op.create_index(
        "ix_eval_call_records_run_trial_seq",
        "eval_call_records",
        ["workspace_id", "eval_run_id", "trial_index", "sequence_no"],
    )
    op.create_index(
        "ix_eval_call_records_case_result",
        "eval_call_records",
        ["workspace_id", "case_result_id"],
    )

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
        sa.PrimaryKeyConstraint("id", name="pk_judge_calibrations"),
        sa.UniqueConstraint(
            "workspace_id", "id", name="uq_judge_calibrations_workspace_id_id"
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name="fk_judge_calibrations_workspace_id",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "project_id"],
            ["projects.workspace_id", "projects.id"],
            name="fk_judge_calibrations_project_id",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "calibration_dataset_version_id"],
            ["eval_dataset_versions.workspace_id", "eval_dataset_versions.id"],
            name="fk_judge_calibrations_dataset_version_id",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "source_eval_run_id"],
            ["eval_runs.workspace_id", "eval_runs.id"],
            name="fk_judge_calibrations_source_eval_run_id",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "calibrated_by"],
            ["users.workspace_id", "users.id"],
            name="fk_judge_calibrations_calibrated_by",
        ),
        sa.CheckConstraint(
            "version_no >= 1", name="ck_judge_calibrations_version_no"
        ),
        sa.CheckConstraint(
            "risk_tier IN ('DEV_EXPLORATORY', 'STANDARD_PRODUCTION', 'HIGH_RISK_PRODUCTION')",
            name="ck_judge_calibrations_risk_tier",
        ),
        sa.CheckConstraint(
            "status IN ('PENDING', 'QUALIFIED', 'FAILED', 'INSUFFICIENT_EVIDENCE', 'INVALIDATED', 'EXPIRED')",
            name="ck_judge_calibrations_status",
        ),
        sa.CheckConstraint(
            "independent_family_count >= 0 AND human_fail_count >= 0 "
            "AND false_pass_count >= 0 AND false_pass_count <= human_fail_count "
            "AND human_pass_count >= 0 AND false_block_count >= 0 "
            "AND false_block_count <= human_pass_count "
            "AND critical_human_fail_count >= 0 AND critical_false_pass_count >= 0 "
            "AND critical_false_pass_count <= critical_human_fail_count "
            "AND unknown_count >= 0",
            name="ck_judge_calibrations_counts",
        ),
    )
    op.create_index(
        "ix_judge_calibrations_project_fp_status",
        "judge_calibrations",
        ["workspace_id", "project_id", "fingerprint_sha256", "status"],
    )
    op.create_index(
        "ix_judge_calibrations_project_created",
        "judge_calibrations",
        ["workspace_id", "project_id", "created_at", "id"],
    )

    op.create_table(
        "gate_human_reviews",
        sa.Column("id", sa.String(36), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("workspace_id", sa.String(36), nullable=False),
        sa.Column("version_no", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("project_id", sa.String(36), nullable=False),
        sa.Column("pipeline_run_id", sa.String(36), nullable=False),
        sa.Column("policy_id", sa.String(36), nullable=False),
        sa.Column("eval_run_id", sa.String(36), nullable=True),
        sa.Column("status", sa.String(24), nullable=False, server_default="PENDING"),
        sa.Column("trigger_reasons_json", sa.JSON(none_as_null=True), nullable=False),
        sa.Column("pending_cases_json", sa.JSON(none_as_null=True), nullable=False),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("decided_by", sa.String(36), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decision_note", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_gate_human_reviews"),
        sa.UniqueConstraint(
            "workspace_id", "id", name="uq_gate_human_reviews_workspace_id_id"
        ),
        sa.UniqueConstraint(
            "workspace_id",
            "pipeline_run_id",
            name="uq_gate_human_reviews_workspace_run",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name="fk_gate_human_reviews_workspace_id",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "project_id"],
            ["projects.workspace_id", "projects.id"],
            name="fk_gate_human_reviews_project_id",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "pipeline_run_id"],
            ["pipeline_runs.workspace_id", "pipeline_runs.id"],
            name="fk_gate_human_reviews_pipeline_run_id",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "policy_id"],
            ["quality_gate_policies.workspace_id", "quality_gate_policies.id"],
            name="fk_gate_human_reviews_policy_id",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "eval_run_id"],
            ["eval_runs.workspace_id", "eval_runs.id"],
            name="fk_gate_human_reviews_eval_run_id",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "decided_by"],
            ["users.workspace_id", "users.id"],
            name="fk_gate_human_reviews_decided_by",
        ),
        sa.CheckConstraint(
            "version_no >= 1", name="ck_gate_human_reviews_version_no"
        ),
        sa.CheckConstraint(
            "status IN ('PENDING', 'APPROVED', 'REJECTED', 'TIMED_OUT')",
            name="ck_gate_human_reviews_status",
        ),
        sa.CheckConstraint(
            "(status IN ('APPROVED', 'REJECTED') AND decided_by IS NOT NULL AND decided_at IS NOT NULL) "
            "OR (status IN ('PENDING', 'TIMED_OUT') AND decided_by IS NULL AND decided_at IS NULL)",
            name="ck_gate_human_reviews_decision_consistency",
        ),
    )
    op.create_index(
        "ix_gate_human_reviews_project_status_due",
        "gate_human_reviews",
        ["workspace_id", "project_id", "status", "due_at"],
    )

    with op.batch_alter_table("eval_runs") as batch:
        batch.add_column(
            sa.Column("metric_registry_version", sa.String(32), nullable=True)
        )
        batch.add_column(sa.Column("sut_artifact_sha256", sa.String(64), nullable=True))
        batch.add_column(
            sa.Column("judge_calibration_id", sa.String(36), nullable=True)
        )
        batch.add_column(
            sa.Column("judge_fingerprint_sha256", sa.String(64), nullable=True)
        )
        batch.add_column(
            sa.Column("raw_llm_metrics_json", sa.JSON(none_as_null=True), nullable=True)
        )
        batch.add_column(
            sa.Column(
                "citation_summary_json", sa.JSON(none_as_null=True), nullable=True
            )
        )
        batch.create_foreign_key(
            "fk_eval_runs_judge_calibration_id",
            "judge_calibrations",
            ["workspace_id", "judge_calibration_id"],
            ["workspace_id", "id"],
        )

    with op.batch_alter_table("eval_case_results") as batch:
        batch.add_column(sa.Column("derived_status", sa.String(16), nullable=True))
        batch.add_column(
            sa.Column("raw_evidence_artifact_id", sa.String(36), nullable=True)
        )
        batch.add_column(
            sa.Column(
                "citation_verification_json", sa.JSON(none_as_null=True), nullable=True
            )
        )
        batch.add_column(
            sa.Column("judge_assessment_status", sa.String(16), nullable=True)
        )
        batch.create_foreign_key(
            "fk_eval_case_results_raw_evidence_artifact_id",
            "artifacts",
            ["workspace_id", "raw_evidence_artifact_id"],
            ["workspace_id", "id"],
        )
        batch.create_check_constraint(
            "ck_eval_case_results_derived_status",
            "derived_status IS NULL OR derived_status IN ('PASS', 'FAIL', 'ERROR', 'SKIPPED', 'UNKNOWN')",
        )
        batch.create_check_constraint(
            "ck_eval_case_results_judge_status",
            "judge_assessment_status IS NULL OR judge_assessment_status IN ('PASS', 'FAIL', 'UNKNOWN', 'ERROR')",
        )

    with op.batch_alter_table("quality_gate_policies") as batch:
        batch.add_column(
            sa.Column(
                "risk_tier",
                sa.String(32),
                nullable=False,
                server_default="STANDARD_PRODUCTION",
            )
        )
        batch.add_column(
            sa.Column(
                "calibration_preset_json", sa.JSON(none_as_null=True), nullable=True
            )
        )
        batch.add_column(
            sa.Column(
                "human_review_timeout_minutes",
                sa.Integer(),
                nullable=False,
                server_default="1440",
            )
        )
        batch.create_check_constraint(
            "ck_quality_gate_policies_risk_tier",
            "risk_tier IN ('DEV_EXPLORATORY', 'STANDARD_PRODUCTION', 'HIGH_RISK_PRODUCTION')",
        )
        batch.create_check_constraint(
            "ck_quality_gate_policies_review_timeout",
            "human_review_timeout_minutes >= 1 AND human_review_timeout_minutes <= 43200",
        )

    with op.batch_alter_table("remediation_proposals") as batch:
        batch.add_column(
            sa.Column(
                "verification_mode",
                sa.String(32),
                nullable=False,
                server_default="DUAL_MODE",
            )
        )
        batch.add_column(sa.Column("replay_policy_id", sa.String(36), nullable=True))
        batch.add_column(
            sa.Column("replay_summary_json", sa.JSON(none_as_null=True), nullable=True)
        )
        batch.create_foreign_key(
            "fk_remediation_proposals_replay_policy_id",
            "quality_gate_policies",
            ["workspace_id", "replay_policy_id"],
            ["workspace_id", "id"],
        )
        batch.create_check_constraint(
            "ck_remediation_proposals_verification_mode",
            "verification_mode IN ('REGRESSION_REPLAY', 'CURRENT_POLICY_VERIFICATION', 'DUAL_MODE')",
        )


def downgrade() -> None:
    guard_queries = (
        "SELECT 1 FROM eval_call_records LIMIT 1",
        "SELECT 1 FROM judge_calibrations LIMIT 1",
        "SELECT 1 FROM gate_human_reviews LIMIT 1",
        (
            "SELECT 1 FROM eval_runs WHERE metric_registry_version IS NOT NULL "
            "OR sut_artifact_sha256 IS NOT NULL OR judge_calibration_id IS NOT NULL "
            "OR judge_fingerprint_sha256 IS NOT NULL OR raw_llm_metrics_json IS NOT NULL "
            "OR citation_summary_json IS NOT NULL LIMIT 1"
        ),
        (
            "SELECT 1 FROM eval_case_results WHERE derived_status IS NOT NULL "
            "OR raw_evidence_artifact_id IS NOT NULL "
            "OR citation_verification_json IS NOT NULL "
            "OR judge_assessment_status IS NOT NULL LIMIT 1"
        ),
        (
            "SELECT 1 FROM quality_gate_policies "
            "WHERE risk_tier <> 'STANDARD_PRODUCTION' "
            "OR calibration_preset_json IS NOT NULL "
            "OR human_review_timeout_minutes <> 1440 LIMIT 1"
        ),
        (
            "SELECT 1 FROM remediation_proposals "
            "WHERE verification_mode <> 'DUAL_MODE' "
            "OR replay_policy_id IS NOT NULL "
            "OR replay_summary_json IS NOT NULL LIMIT 1"
        ),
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

    with op.batch_alter_table("remediation_proposals") as batch:
        batch.drop_constraint(
            "ck_remediation_proposals_verification_mode", type_="check"
        )
        batch.drop_constraint(
            "fk_remediation_proposals_replay_policy_id", type_="foreignkey"
        )
        batch.drop_column("replay_summary_json")
        batch.drop_column("replay_policy_id")
        batch.drop_column("verification_mode")

    with op.batch_alter_table("quality_gate_policies") as batch:
        batch.drop_constraint(
            "ck_quality_gate_policies_review_timeout", type_="check"
        )
        batch.drop_constraint("ck_quality_gate_policies_risk_tier", type_="check")
        batch.drop_column("human_review_timeout_minutes")
        batch.drop_column("calibration_preset_json")
        batch.drop_column("risk_tier")

    with op.batch_alter_table("eval_case_results") as batch:
        batch.drop_constraint("ck_eval_case_results_judge_status", type_="check")
        batch.drop_constraint("ck_eval_case_results_derived_status", type_="check")
        batch.drop_constraint(
            "fk_eval_case_results_raw_evidence_artifact_id", type_="foreignkey"
        )
        batch.drop_column("judge_assessment_status")
        batch.drop_column("citation_verification_json")
        batch.drop_column("raw_evidence_artifact_id")
        batch.drop_column("derived_status")

    with op.batch_alter_table("eval_runs") as batch:
        batch.drop_constraint("fk_eval_runs_judge_calibration_id", type_="foreignkey")
        batch.drop_column("citation_summary_json")
        batch.drop_column("raw_llm_metrics_json")
        batch.drop_column("judge_fingerprint_sha256")
        batch.drop_column("judge_calibration_id")
        batch.drop_column("sut_artifact_sha256")
        batch.drop_column("metric_registry_version")

    op.drop_index(
        "ix_gate_human_reviews_project_status_due", table_name="gate_human_reviews"
    )
    op.drop_table("gate_human_reviews")

    op.drop_index(
        "ix_judge_calibrations_project_created", table_name="judge_calibrations"
    )
    op.drop_index(
        "ix_judge_calibrations_project_fp_status", table_name="judge_calibrations"
    )
    op.drop_table("judge_calibrations")

    op.drop_index("ix_eval_call_records_case_result", table_name="eval_call_records")
    op.drop_index("ix_eval_call_records_run_trial_seq", table_name="eval_call_records")
    op.drop_table("eval_call_records")
