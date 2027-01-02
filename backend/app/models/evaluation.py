from datetime import datetime
from decimal import Decimal
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column
from .base import Base, ExactNumeric, OwnedRow, UTCDateTime, Versioned, constraint_name


class EvalDataset(OwnedRow, Base):
    __tablename__ = "eval_datasets"
    __table_args__ = (
        sa.UniqueConstraint(
            "workspace_id",
            "id",
            name=constraint_name("uq_eval_datasets_workspace_id_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=constraint_name("fk_eval_datasets_workspace_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "project_id"],
            ["projects.workspace_id", "projects.id"],
            name=constraint_name("fk_eval_datasets_project_id"),
        ),
        sa.UniqueConstraint(
            "workspace_id",
            "project_id",
            "name",
            name=constraint_name("uq_eval_datasets_workspace_id_project_id_name"),
        ),
        sa.CheckConstraint(
            "sensitivity_level IN ('PUBLIC', 'INTERNAL', 'RESTRICTED')",
            name=constraint_name("ck_eval_datasets_sensitivity_level"),
        ),
    )
    project_id: Mapped[str] = mapped_column(sa.String(36), nullable=False)
    name: Mapped[str] = mapped_column(sa.String(160), nullable=False)
    sensitivity_level: Mapped[str] = mapped_column(sa.String(16), nullable=False)
    allow_external_llm: Mapped[bool] = mapped_column(
        sa.Boolean(), nullable=False, server_default=sa.false()
    )


class EvalDatasetVersion(OwnedRow, Base):
    __tablename__ = "eval_dataset_versions"
    __table_args__ = (
        sa.UniqueConstraint(
            "workspace_id",
            "id",
            name=constraint_name("uq_eval_dataset_versions_workspace_id_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=constraint_name("fk_eval_dataset_versions_workspace_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "dataset_id"],
            ["eval_datasets.workspace_id", "eval_datasets.id"],
            name=constraint_name("fk_eval_dataset_versions_dataset_id"),
        ),
        sa.UniqueConstraint(
            "workspace_id",
            "dataset_id",
            "version_tag",
            name=constraint_name(
                "uq_eval_dataset_versions_workspace_id_dataset_id_version_tag"
            ),
        ),
        sa.Index(
            constraint_name(
                "ix_eval_dataset_versions_workspace_id_dataset_id_content_sha256"
            ),
            "workspace_id",
            "dataset_id",
            "content_sha256",
        ),
        sa.CheckConstraint(
            "0 <= critical_case_count AND critical_case_count <= case_count",
            name=constraint_name("ck_eval_dataset_versions_case_count"),
        ),
    )
    dataset_id: Mapped[str] = mapped_column(sa.String(36), nullable=False)
    version_tag: Mapped[str] = mapped_column(sa.String(80), nullable=False)
    content_sha256: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    case_count: Mapped[int] = mapped_column(sa.Integer(), nullable=False)
    critical_case_count: Mapped[int] = mapped_column(sa.Integer(), nullable=False)
    approval_manifest_json: Mapped[Any | None] = mapped_column(
        sa.JSON(none_as_null=True), nullable=True
    )


class EvalCase(OwnedRow, Base):
    __tablename__ = "eval_cases"
    __table_args__ = (
        sa.UniqueConstraint(
            "workspace_id", "id", name=constraint_name("uq_eval_cases_workspace_id_id")
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=constraint_name("fk_eval_cases_workspace_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "dataset_version_id"],
            ["eval_dataset_versions.workspace_id", "eval_dataset_versions.id"],
            name=constraint_name("fk_eval_cases_dataset_version_id"),
        ),
        sa.UniqueConstraint(
            "workspace_id",
            "dataset_version_id",
            "case_key",
            name=constraint_name(
                "uq_eval_cases_workspace_id_dataset_version_id_case_key"
            ),
        ),
        sa.CheckConstraint(
            "evaluation_mode IS NULL OR evaluation_mode IN "
            "('DETERMINISTIC_COMPONENT', 'HYBRID', 'SEMANTIC_OR_HUMAN')",
            name=constraint_name("ck_eval_cases_evaluation_mode"),
        ),
    )
    dataset_version_id: Mapped[str] = mapped_column(sa.String(36), nullable=False)
    case_key: Mapped[str] = mapped_column(sa.String(160), nullable=False)
    category: Mapped[str] = mapped_column(sa.String(80), nullable=False)
    tags_json: Mapped[Any] = mapped_column(sa.JSON(none_as_null=True), nullable=False)
    is_critical: Mapped[bool] = mapped_column(sa.Boolean(), nullable=False)
    requires_authoritative_verification: Mapped[bool] = mapped_column(
        sa.Boolean(), nullable=False, default=False, server_default=sa.false()
    )
    input_json: Mapped[Any] = mapped_column(sa.JSON(none_as_null=True), nullable=False)
    expected_output_json: Mapped[Any | None] = mapped_column(
        sa.JSON(none_as_null=True), nullable=True
    )
    expected_tools_json: Mapped[Any | None] = mapped_column(
        sa.JSON(none_as_null=True), nullable=True
    )
    expected_contexts_json: Mapped[Any | None] = mapped_column(
        sa.JSON(none_as_null=True), nullable=True
    )
    evaluation_mode: Mapped[str | None] = mapped_column(sa.String(32), nullable=True)
    case_verification_spec_json: Mapped[Any | None] = mapped_column(
        sa.JSON(none_as_null=True), nullable=True
    )


class EvalExecution(Versioned, OwnedRow, Base):
    __tablename__ = "eval_executions"
    __table_args__ = (
        sa.UniqueConstraint(
            "workspace_id",
            "id",
            name=constraint_name("uq_eval_executions_workspace_id_id"),
        ),
        sa.UniqueConstraint(
            "workspace_id",
            "challenge_sha256",
            name=constraint_name("uq_eval_executions_workspace_challenge"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=constraint_name("fk_eval_executions_workspace_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "project_id"],
            ["projects.workspace_id", "projects.id"],
            name=constraint_name("fk_eval_executions_project_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "pipeline_run_id"],
            ["pipeline_runs.workspace_id", "pipeline_runs.id"],
            name=constraint_name("fk_eval_executions_pipeline_run_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "dataset_version_id"],
            ["eval_dataset_versions.workspace_id", "eval_dataset_versions.id"],
            name=constraint_name("fk_eval_executions_dataset_version_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "dataset_artifact_id"],
            ["artifacts.workspace_id", "artifacts.id"],
            name=constraint_name("fk_eval_executions_dataset_artifact_id"),
        ),
        sa.CheckConstraint(
            "version_no >= 1", name=constraint_name("ck_eval_executions_version_no")
        ),
        sa.CheckConstraint(
            "execution_mode IN ('LEGACY_INLINE', 'PLATFORM_ATTESTED')",
            name=constraint_name("ck_eval_executions_execution_mode"),
        ),
        sa.CheckConstraint(
            "status IN ('ISSUED', 'CONSUMED', 'EXPIRED', 'REVOKED', 'FAILED')",
            name=constraint_name("ck_eval_executions_status"),
        ),
        sa.Index(
            constraint_name("ix_eval_executions_workspace_pipeline_run"),
            "workspace_id",
            "pipeline_run_id",
        ),
        sa.Index(
            constraint_name("uq_eval_executions_active_run_dataset"),
            "workspace_id",
            "pipeline_run_id",
            "dataset_version_id",
            unique=True,
            sqlite_where=sa.text("status IN ('ISSUED', 'CONSUMED')"),
            postgresql_where=sa.text("status IN ('ISSUED', 'CONSUMED')"),
        ),
    )
    project_id: Mapped[str] = mapped_column(sa.String(36), nullable=False)
    pipeline_run_id: Mapped[str] = mapped_column(sa.String(36), nullable=False)
    dataset_version_id: Mapped[str] = mapped_column(sa.String(36), nullable=False)
    execution_mode: Mapped[str] = mapped_column(
        sa.String(24),
        nullable=False,
        default="PLATFORM_ATTESTED",
        server_default="PLATFORM_ATTESTED",
    )
    status: Mapped[str] = mapped_column(
        sa.String(24), nullable=False, default="ISSUED", server_default="ISSUED"
    )
    challenge_sha256: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    sealed_challenge: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    sealed_challenge_key_version: Mapped[str | None] = mapped_column(
        sa.String(32), nullable=True
    )
    input_fetch_token_sha256: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    dataset_input_sha256: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    dataset_full_sha256: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    dataset_artifact_id: Mapped[str | None] = mapped_column(
        sa.String(36), nullable=True
    )
    authoritative_config_sha256: Mapped[str] = mapped_column(
        sa.String(64), nullable=False
    )
    verifier_key_id: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    manifest_sha256: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)


class EvalRun(OwnedRow, Base):
    __tablename__ = "eval_runs"
    __table_args__ = (
        sa.UniqueConstraint(
            "workspace_id", "id", name=constraint_name("uq_eval_runs_workspace_id_id")
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=constraint_name("fk_eval_runs_workspace_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "project_id"],
            ["projects.workspace_id", "projects.id"],
            name=constraint_name("fk_eval_runs_project_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "pipeline_run_id"],
            ["pipeline_runs.workspace_id", "pipeline_runs.id"],
            name=constraint_name("fk_eval_runs_pipeline_run_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "dataset_version_id"],
            ["eval_dataset_versions.workspace_id", "eval_dataset_versions.id"],
            name=constraint_name("fk_eval_runs_dataset_version_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "cache_source_eval_run_id"],
            ["eval_runs.workspace_id", "eval_runs.id"],
            name=constraint_name("fk_eval_runs_cache_source"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "execution_id"],
            ["eval_executions.workspace_id", "eval_executions.id"],
            name=constraint_name("fk_eval_runs_execution_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "reference_knowledge_snapshot_id"],
            ["knowledge_snapshots.workspace_id", "knowledge_snapshots.id"],
            name=constraint_name("fk_eval_runs_ref_knowledge_snapshot_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "runtime_knowledge_snapshot_id"],
            ["knowledge_snapshots.workspace_id", "knowledge_snapshots.id"],
            name=constraint_name("fk_eval_runs_rt_knowledge_snapshot_id"),
        ),
        sa.UniqueConstraint(
            "workspace_id",
            "execution_id",
            name=constraint_name("uq_eval_runs_workspace_execution_id"),
        ),
        sa.CheckConstraint(
            "wire_version IN (1, 2)",
            name=constraint_name("ck_eval_runs_wire_version"),
        ),
        sa.CheckConstraint(
            "cache_source_eval_run_id IS NULL OR cache_source_eval_run_id <> id",
            name=constraint_name("ck_eval_runs_cache_not_self"),
        ),
        sa.Index(
            constraint_name("ix_eval_runs_cache_lookup"),
            "workspace_id",
            "project_id",
            "dataset_version_id",
            "commit_sha",
            "eval_config_hash",
            "total_trials",
            "cache_key_sha256",
            "status",
            "created_at",
        ),
        sa.CheckConstraint(
            "p50_latency_ms >= 0 AND p50_latency_ms < 1000000",
            name=constraint_name("ck_eval_runs_p50_latency_ms"),
        ),
        sa.CheckConstraint(
            "p95_latency_ms >= 0 AND p95_latency_ms < 1000000",
            name=constraint_name("ck_eval_runs_p95_latency_ms"),
        ),
        sa.CheckConstraint(
            "prompt_tokens >= 0", name=constraint_name("ck_eval_runs_prompt_tokens")
        ),
        sa.CheckConstraint(
            "completion_tokens >= 0",
            name=constraint_name("ck_eval_runs_completion_tokens"),
        ),
        sa.CheckConstraint(
            "estimated_cost_usd >= 0 AND estimated_cost_usd < 1000000",
            name=constraint_name("ck_eval_runs_estimated_cost_usd"),
        ),
        sa.UniqueConstraint(
            "workspace_id",
            "pipeline_run_id",
            "dataset_version_id",
            "origin",
            "evaluator_type",
            "eval_config_hash",
            "trial_index",
            name=constraint_name("uq_eval_runs_origin_binding"),
        ),
        sa.CheckConstraint(
            "origin IN ('LEGACY', 'MANUAL_IMPORT', 'LOCAL_SDK', 'REPOSITORY_RUNNER', 'PLATFORM_RUNNER', 'CACHE')",
            name=constraint_name("ck_eval_runs_origin"),
        ),
        sa.CheckConstraint(
            "trust_level IN ('UNVERIFIED', 'SELF_REPORTED', 'OBSERVED', 'ATTESTED')",
            name=constraint_name("ck_eval_runs_trust_level"),
        ),
        sa.CheckConstraint(
            "integrity_status IN ('UNKNOWN', 'VERIFIED', 'FAILED')",
            name=constraint_name("ck_eval_runs_integrity_status"),
        ),
        sa.Index(
            constraint_name("ix_eval_runs_workspace_id_project_id_created_at_id"),
            "workspace_id",
            "project_id",
            "created_at",
            "id",
        ),
        sa.CheckConstraint(
            "1 <= trial_index AND trial_index <= total_trials",
            name=constraint_name("ck_eval_runs_trial_index"),
        ),
        sa.CheckConstraint(
            "status IN ('PENDING', 'RUNNING', 'COMPLETED', 'ERROR')",
            name=constraint_name("ck_eval_runs_status"),
        ),
    )
    project_id: Mapped[str] = mapped_column(sa.String(36), nullable=False)
    pipeline_run_id: Mapped[str] = mapped_column(sa.String(36), nullable=False)
    commit_sha: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    dataset_version_id: Mapped[str] = mapped_column(sa.String(36), nullable=False)
    prompt_version: Mapped[str | None] = mapped_column(sa.String(160), nullable=True)
    evaluator_type: Mapped[str] = mapped_column(sa.String(80), nullable=False)
    evaluator_version: Mapped[str] = mapped_column(sa.String(80), nullable=False)
    eval_config_hash: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    model_config_json: Mapped[Any | None] = mapped_column(
        sa.JSON(none_as_null=True), nullable=True
    )
    env_fingerprint_json: Mapped[Any | None] = mapped_column(
        sa.JSON(none_as_null=True), nullable=True
    )
    trial_index: Mapped[int] = mapped_column(sa.Integer(), nullable=False)
    total_trials: Mapped[int] = mapped_column(sa.Integer(), nullable=False)
    metrics_json: Mapped[Any | None] = mapped_column(
        sa.JSON(none_as_null=True), nullable=True
    )
    p50_latency_ms: Mapped[Decimal | None] = mapped_column(
        ExactNumeric(), nullable=True
    )
    p95_latency_ms: Mapped[Decimal | None] = mapped_column(
        ExactNumeric(), nullable=True
    )
    prompt_tokens: Mapped[int | None] = mapped_column(sa.Integer(), nullable=True)
    completion_tokens: Mapped[int | None] = mapped_column(sa.Integer(), nullable=True)
    estimated_cost_usd: Mapped[Decimal | None] = mapped_column(
        ExactNumeric(), nullable=True
    )
    status: Mapped[str] = mapped_column(sa.String(16), nullable=False)
    failure_reason: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    report_sha256: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    trial_stats_json: Mapped[dict[str, Any] | None] = mapped_column(
        sa.JSON(none_as_null=True), nullable=True
    )
    cache_key_sha256: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    cache_source_eval_run_id: Mapped[str | None] = mapped_column(
        sa.String(36), nullable=True
    )
    verified_evidence_sha256: Mapped[str | None] = mapped_column(
        sa.String(64), nullable=True
    )
    origin: Mapped[str] = mapped_column(
        sa.String(24), nullable=False, default="LEGACY", server_default="LEGACY"
    )
    trust_level: Mapped[str] = mapped_column(
        sa.String(24), nullable=False, default="UNVERIFIED", server_default="UNVERIFIED"
    )
    integrity_status: Mapped[str] = mapped_column(
        sa.String(24), nullable=False, default="UNKNOWN", server_default="UNKNOWN"
    )
    integrity_reasons_json: Mapped[list[str] | None] = mapped_column(
        sa.JSON(none_as_null=True), nullable=True
    )
    execution_id: Mapped[str | None] = mapped_column(sa.String(36), nullable=True)
    wire_version: Mapped[int] = mapped_column(
        sa.Integer(), nullable=False, default=1, server_default="1"
    )
    authoritative_config_sha256: Mapped[str | None] = mapped_column(
        sa.String(64), nullable=True
    )
    evidence_manifest_sha256: Mapped[str | None] = mapped_column(
        sa.String(64), nullable=True
    )
    verified_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    reference_knowledge_snapshot_id: Mapped[str | None] = mapped_column(
        sa.String(36), nullable=True
    )
    runtime_knowledge_snapshot_id: Mapped[str | None] = mapped_column(
        sa.String(36), nullable=True
    )
    retrieval_config_sha256: Mapped[str | None] = mapped_column(
        sa.String(64), nullable=True
    )
    metric_registry_version: Mapped[str | None] = mapped_column(
        sa.String(32), nullable=True
    )
    sut_artifact_sha256: Mapped[str | None] = mapped_column(
        sa.String(64), nullable=True
    )
    judge_fingerprint_sha256: Mapped[str | None] = mapped_column(
        sa.String(64), nullable=True
    )
    raw_llm_metrics_json: Mapped[dict[str, Any] | None] = mapped_column(
        sa.JSON(none_as_null=True), nullable=True
    )
    citation_summary_json: Mapped[dict[str, Any] | None] = mapped_column(
        sa.JSON(none_as_null=True), nullable=True
    )
    engines_json: Mapped[list[dict[str, Any]] | None] = mapped_column(
        sa.JSON(none_as_null=True), nullable=True
    )
    engine_versions_json: Mapped[dict[str, str] | None] = mapped_column(
        sa.JSON(none_as_null=True), nullable=True
    )


class EvalCaseResult(OwnedRow, Base):
    __tablename__ = "eval_case_results"
    __table_args__ = (
        sa.UniqueConstraint(
            "workspace_id",
            "id",
            name=constraint_name("uq_eval_case_results_workspace_id_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=constraint_name("fk_eval_case_results_workspace_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "eval_run_id"],
            ["eval_runs.workspace_id", "eval_runs.id"],
            name=constraint_name("fk_eval_case_results_eval_run_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "case_id"],
            ["eval_cases.workspace_id", "eval_cases.id"],
            name=constraint_name("fk_eval_case_results_case_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "actual_output_artifact_id"],
            ["artifacts.workspace_id", "artifacts.id"],
            name=constraint_name("fk_eval_case_results_actual_output_artifact_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "raw_evidence_artifact_id"],
            ["artifacts.workspace_id", "artifacts.id"],
            name=constraint_name("fk_eval_case_results_raw_evidence_artifact_id"),
        ),
        sa.CheckConstraint(
            "latency_ms >= 0 AND latency_ms < 1000000",
            name=constraint_name("ck_eval_case_results_latency_ms"),
        ),
        sa.CheckConstraint(
            "tokens >= 0", name=constraint_name("ck_eval_case_results_tokens")
        ),
        sa.CheckConstraint(
            "cost_usd >= 0 AND cost_usd < 1000000",
            name=constraint_name("ck_eval_case_results_cost_usd"),
        ),
        sa.UniqueConstraint(
            "workspace_id",
            "eval_run_id",
            "case_id",
            name=constraint_name(
                "uq_eval_case_results_workspace_id_eval_run_id_case_id"
            ),
        ),
        sa.CheckConstraint(
            "status IN ('PASS', 'FAIL', 'ERROR', 'SKIPPED')",
            name=constraint_name("ck_eval_case_results_status"),
        ),
        sa.CheckConstraint(
            "review_status IN ('UNREVIEWED', 'ACCEPTED', 'DISMISSED')",
            name=constraint_name("ck_eval_case_results_review_status"),
        ),
        sa.CheckConstraint(
            "derived_status IS NULL OR derived_status IN ('PASS', 'FAIL', 'ERROR', 'SKIPPED', 'UNKNOWN')",
            name=constraint_name("ck_eval_case_results_derived_status"),
        ),
        sa.CheckConstraint(
            "judge_assessment_status IS NULL OR judge_assessment_status IN ('PASS', 'FAIL', 'UNKNOWN', 'ERROR')",
            name=constraint_name("ck_eval_case_results_judge_status"),
        ),
    )
    eval_run_id: Mapped[str] = mapped_column(sa.String(36), nullable=False)
    case_id: Mapped[str] = mapped_column(sa.String(36), nullable=False)
    input_hash: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    status: Mapped[str] = mapped_column(sa.String(16), nullable=False)
    actual_output_artifact_id: Mapped[str | None] = mapped_column(
        sa.String(36), nullable=True
    )
    metric_scores_json: Mapped[Any] = mapped_column(
        sa.JSON(none_as_null=True), nullable=False
    )
    actual_tools_json: Mapped[Any | None] = mapped_column(
        sa.JSON(none_as_null=True), nullable=True
    )
    latency_ms: Mapped[Decimal | None] = mapped_column(ExactNumeric(), nullable=True)
    tokens: Mapped[int | None] = mapped_column(sa.Integer(), nullable=True)
    cost_usd: Mapped[Decimal | None] = mapped_column(ExactNumeric(), nullable=True)
    failure_reason: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    evidence_json: Mapped[Any | None] = mapped_column(
        sa.JSON(none_as_null=True), nullable=True
    )
    review_status: Mapped[str] = mapped_column(sa.String(16), nullable=False)
    trial_stats_json: Mapped[dict[str, Any] | None] = mapped_column(
        sa.JSON(none_as_null=True), nullable=True
    )
    derived_status: Mapped[str | None] = mapped_column(sa.String(16), nullable=True)
    raw_evidence_artifact_id: Mapped[str | None] = mapped_column(
        sa.String(36), nullable=True
    )
    citation_verification_json: Mapped[dict[str, Any] | None] = mapped_column(
        sa.JSON(none_as_null=True), nullable=True
    )
    judge_assessment_status: Mapped[str | None] = mapped_column(
        sa.String(16), nullable=True
    )
    external_trace_id: Mapped[str | None] = mapped_column(
        sa.String(128), nullable=True
    )
    external_trace_url: Mapped[str | None] = mapped_column(
        sa.String(512), nullable=True
    )


class QualityGatePolicy(OwnedRow, Base):
    __tablename__ = "quality_gate_policies"
    __table_args__ = (
        sa.UniqueConstraint(
            "workspace_id",
            "id",
            name=constraint_name("uq_quality_gate_policies_workspace_id_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=constraint_name("fk_quality_gate_policies_workspace_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "project_id"],
            ["projects.workspace_id", "projects.id"],
            name=constraint_name("fk_quality_gate_policies_project_id"),
        ),
        sa.UniqueConstraint(
            "workspace_id",
            "project_id",
            "revision",
            name=constraint_name(
                "uq_quality_gate_policies_workspace_id_project_id_revision"
            ),
        ),
        sa.CheckConstraint(
            "revision >= 1", name=constraint_name("ck_quality_gate_policies_revision")
        ),
        sa.CheckConstraint(
            "risk_tier IN ('DEV_EXPLORATORY', 'STANDARD_PRODUCTION', 'HIGH_RISK_PRODUCTION')",
            name=constraint_name("ck_quality_gate_policies_risk_tier"),
        ),
        sa.CheckConstraint(
            "human_review_timeout_minutes >= 1 AND human_review_timeout_minutes <= 43200",
            name=constraint_name("ck_quality_gate_policies_review_timeout"),
        ),
    )
    project_id: Mapped[str] = mapped_column(sa.String(36), nullable=False)
    revision: Mapped[int] = mapped_column(sa.Integer(), nullable=False)
    rules_json: Mapped[Any] = mapped_column(sa.JSON(none_as_null=True), nullable=False)
    enabled: Mapped[bool] = mapped_column(sa.Boolean(), nullable=False)
    block_warning: Mapped[bool] = mapped_column(
        sa.Boolean(), nullable=False, server_default=sa.false()
    )
    allow_skipped_eval: Mapped[bool] = mapped_column(
        sa.Boolean(), nullable=False, default=False, server_default=sa.false()
    )
    risk_tier: Mapped[str] = mapped_column(
        sa.String(32),
        nullable=False,
        default="STANDARD_PRODUCTION",
        server_default="STANDARD_PRODUCTION",
    )
    calibration_preset_json: Mapped[dict[str, Any] | None] = mapped_column(
        sa.JSON(none_as_null=True), nullable=True
    )
    human_review_timeout_minutes: Mapped[int] = mapped_column(
        sa.Integer(), nullable=False, default=1440, server_default="1440"
    )


class QualityGateDecision(OwnedRow, Base):
    __tablename__ = "quality_gate_decisions"
    __table_args__ = (
        sa.UniqueConstraint(
            "workspace_id",
            "id",
            name=constraint_name("uq_quality_gate_decisions_workspace_id_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=constraint_name("fk_quality_gate_decisions_workspace_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "pipeline_run_id"],
            ["pipeline_runs.workspace_id", "pipeline_runs.id"],
            name=constraint_name("fk_quality_gate_decisions_pipeline_run_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "policy_id"],
            ["quality_gate_policies.workspace_id", "quality_gate_policies.id"],
            name=constraint_name("fk_quality_gate_decisions_policy_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "eval_run_id"],
            ["eval_runs.workspace_id", "eval_runs.id"],
            name=constraint_name("fk_quality_gate_decisions_eval_run_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "baseline_eval_run_id"],
            ["eval_runs.workspace_id", "eval_runs.id"],
            name=constraint_name("fk_quality_gate_decisions_baseline_eval_run_id"),
        ),
        sa.UniqueConstraint(
            "workspace_id",
            "pipeline_run_id",
            name=constraint_name(
                "uq_quality_gate_decisions_workspace_id_pipeline_run_id"
            ),
        ),
        sa.CheckConstraint(
            "verdict IN ('PASS', 'FAIL', 'WARNING', 'SKIPPED', 'ERROR')",
            name=constraint_name("ck_quality_gate_decisions_verdict"),
        ),
        sa.CheckConstraint(
            "comparability IN ('DIRECT', 'LIMITED', 'INCOMPATIBLE', 'NO_BASELINE')",
            name=constraint_name("ck_quality_gate_decisions_comparability"),
        ),
    )
    pipeline_run_id: Mapped[str] = mapped_column(sa.String(36), nullable=False)
    policy_id: Mapped[str] = mapped_column(sa.String(36), nullable=False)
    eval_run_id: Mapped[str | None] = mapped_column(sa.String(36), nullable=True)
    baseline_eval_run_id: Mapped[str | None] = mapped_column(
        sa.String(36), nullable=True
    )
    verdict: Mapped[str] = mapped_column(sa.String(16), nullable=False)
    comparability: Mapped[str] = mapped_column(sa.String(16), nullable=False)
    rule_results_json: Mapped[Any] = mapped_column(
        sa.JSON(none_as_null=True), nullable=False
    )
    error_classification: Mapped[str | None] = mapped_column(
        sa.String(80), nullable=True
    )


class GateWaiver(OwnedRow, Base):
    __tablename__ = "gate_waivers"
    __table_args__ = (
        sa.UniqueConstraint(
            "workspace_id",
            "id",
            name=constraint_name("uq_gate_waivers_workspace_id_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=constraint_name("fk_gate_waivers_workspace_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "decision_id"],
            ["quality_gate_decisions.workspace_id", "quality_gate_decisions.id"],
            name=constraint_name("fk_gate_waivers_decision_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "actor_id"],
            ["users.workspace_id", "users.id"],
            name=constraint_name("fk_gate_waivers_actor_id"),
        ),
        sa.UniqueConstraint(
            "workspace_id",
            "decision_id",
            name=constraint_name("uq_gate_waivers_workspace_id_decision_id"),
        ),
        sa.CheckConstraint(
            "length(reason) > 0", name=constraint_name("ck_gate_waivers_length")
        ),
    )
    decision_id: Mapped[str] = mapped_column(sa.String(36), nullable=False)
    actor_id: Mapped[str] = mapped_column(sa.String(36), nullable=False)
    reason: Mapped[str] = mapped_column(sa.Text(), nullable=False)


class EvalCallRecord(OwnedRow, Base):
    __tablename__ = "eval_call_records"
    __table_args__ = (
        sa.UniqueConstraint(
            "workspace_id",
            "id",
            name=constraint_name("uq_eval_call_records_workspace_id_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=constraint_name("fk_eval_call_records_workspace_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "eval_run_id"],
            ["eval_runs.workspace_id", "eval_runs.id"],
            name=constraint_name("fk_eval_call_records_eval_run_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "case_result_id"],
            ["eval_case_results.workspace_id", "eval_case_results.id"],
            name=constraint_name("fk_eval_call_records_case_result_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "raw_artifact_id"],
            ["artifacts.workspace_id", "artifacts.id"],
            name=constraint_name("fk_eval_call_records_raw_artifact_id"),
        ),
        sa.CheckConstraint(
            "trial_index >= 1", name=constraint_name("ck_eval_call_records_trial_index")
        ),
        sa.CheckConstraint(
            "sequence_no >= 0", name=constraint_name("ck_eval_call_records_sequence_no")
        ),
        sa.CheckConstraint(
            "call_role IN ('TARGET', 'JUDGE', 'VERIFIER', 'TOOL', 'RETRIEVAL')",
            name=constraint_name("ck_eval_call_records_call_role"),
        ),
        sa.CheckConstraint(
            "status IN ('OK', 'ERROR', 'TIMEOUT')",
            name=constraint_name("ck_eval_call_records_status"),
        ),
        sa.CheckConstraint(
            "latency_ms IS NULL OR (latency_ms >= 0 AND latency_ms < 1000000)",
            name=constraint_name("ck_eval_call_records_latency_ms"),
        ),
        sa.CheckConstraint(
            "prompt_tokens IS NULL OR prompt_tokens >= 0",
            name=constraint_name("ck_eval_call_records_prompt_tokens"),
        ),
        sa.CheckConstraint(
            "completion_tokens IS NULL OR completion_tokens >= 0",
            name=constraint_name("ck_eval_call_records_completion_tokens"),
        ),
        sa.CheckConstraint(
            "cost_usd IS NULL OR (cost_usd >= 0 AND cost_usd < 1000000)",
            name=constraint_name("ck_eval_call_records_cost_usd"),
        ),
        sa.Index(
            constraint_name("ix_eval_call_records_run_trial_seq"),
            "workspace_id",
            "eval_run_id",
            "trial_index",
            "sequence_no",
        ),
        sa.Index(
            constraint_name("ix_eval_call_records_case_result"),
            "workspace_id",
            "case_result_id",
        ),
    )
    eval_run_id: Mapped[str] = mapped_column(sa.String(36), nullable=False)
    case_result_id: Mapped[str | None] = mapped_column(sa.String(36), nullable=True)
    trial_index: Mapped[int] = mapped_column(
        sa.Integer(), nullable=False, default=1, server_default="1"
    )
    call_role: Mapped[str] = mapped_column(sa.String(24), nullable=False)
    sequence_no: Mapped[int] = mapped_column(
        sa.Integer(), nullable=False, default=0, server_default="0"
    )
    model_profile_id: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    model_name: Mapped[str | None] = mapped_column(sa.String(160), nullable=True)
    resolved_model_revision: Mapped[str | None] = mapped_column(
        sa.String(160), nullable=True
    )
    protocol: Mapped[str | None] = mapped_column(sa.String(40), nullable=True)
    status: Mapped[str] = mapped_column(
        sa.String(16), nullable=False, default="OK", server_default="OK"
    )
    latency_ms: Mapped[Decimal | None] = mapped_column(ExactNumeric(), nullable=True)
    prompt_tokens: Mapped[int | None] = mapped_column(sa.Integer(), nullable=True)
    completion_tokens: Mapped[int | None] = mapped_column(sa.Integer(), nullable=True)
    cost_usd: Mapped[Decimal | None] = mapped_column(ExactNumeric(), nullable=True)
    request_sha256: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    response_sha256: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    raw_artifact_id: Mapped[str | None] = mapped_column(sa.String(36), nullable=True)
    error_code: Mapped[str | None] = mapped_column(sa.String(80), nullable=True)


class GateHumanReview(Versioned, OwnedRow, Base):
    __tablename__ = "gate_human_reviews"
    __table_args__ = (
        sa.UniqueConstraint(
            "workspace_id",
            "id",
            name=constraint_name("uq_gate_human_reviews_workspace_id_id"),
        ),
        sa.UniqueConstraint(
            "workspace_id",
            "pipeline_run_id",
            name=constraint_name("uq_gate_human_reviews_workspace_run"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=constraint_name("fk_gate_human_reviews_workspace_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "project_id"],
            ["projects.workspace_id", "projects.id"],
            name=constraint_name("fk_gate_human_reviews_project_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "pipeline_run_id"],
            ["pipeline_runs.workspace_id", "pipeline_runs.id"],
            name=constraint_name("fk_gate_human_reviews_pipeline_run_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "policy_id"],
            ["quality_gate_policies.workspace_id", "quality_gate_policies.id"],
            name=constraint_name("fk_gate_human_reviews_policy_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "eval_run_id"],
            ["eval_runs.workspace_id", "eval_runs.id"],
            name=constraint_name("fk_gate_human_reviews_eval_run_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "decided_by"],
            ["users.workspace_id", "users.id"],
            name=constraint_name("fk_gate_human_reviews_decided_by"),
        ),
        sa.CheckConstraint(
            "version_no >= 1", name=constraint_name("ck_gate_human_reviews_version_no")
        ),
        sa.CheckConstraint(
            "status IN ('PENDING', 'APPROVED', 'REJECTED', 'TIMED_OUT')",
            name=constraint_name("ck_gate_human_reviews_status"),
        ),
        sa.CheckConstraint(
            "(status IN ('APPROVED', 'REJECTED') AND decided_by IS NOT NULL AND decided_at IS NOT NULL) "
            "OR (status IN ('PENDING', 'TIMED_OUT') AND decided_by IS NULL AND decided_at IS NULL)",
            name=constraint_name("ck_gate_human_reviews_decision_consistency"),
        ),
        sa.Index(
            constraint_name("ix_gate_human_reviews_project_status_due"),
            "workspace_id",
            "project_id",
            "status",
            "due_at",
        ),
    )
    project_id: Mapped[str] = mapped_column(sa.String(36), nullable=False)
    pipeline_run_id: Mapped[str] = mapped_column(sa.String(36), nullable=False)
    policy_id: Mapped[str] = mapped_column(sa.String(36), nullable=False)
    eval_run_id: Mapped[str | None] = mapped_column(sa.String(36), nullable=True)
    status: Mapped[str] = mapped_column(
        sa.String(24), nullable=False, default="PENDING", server_default="PENDING"
    )
    trigger_reasons_json: Mapped[list[str]] = mapped_column(
        sa.JSON(none_as_null=True), nullable=False
    )
    pending_cases_json: Mapped[list[dict[str, Any]]] = mapped_column(
        sa.JSON(none_as_null=True), nullable=False
    )
    due_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    decided_by: Mapped[str | None] = mapped_column(sa.String(36), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    decision_note: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)


class TestGenerationRun(Versioned, OwnedRow, Base):
    __tablename__ = "test_generation_runs"
    __table_args__ = (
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
        sa.Index(
            constraint_name("ix_test_generation_runs_ws_project_status"),
            "workspace_id",
            "project_id",
            "status",
        ),
        sa.Index(
            constraint_name("ix_test_generation_runs_ws_dataset_created"),
            "workspace_id",
            "dataset_id",
            "created_at",
        ),
    )
    project_id: Mapped[str] = mapped_column(sa.String(36), nullable=False)
    dataset_id: Mapped[str] = mapped_column(sa.String(36), nullable=False)
    requested_by: Mapped[str] = mapped_column(sa.String(120), nullable=False)
    producer: Mapped[str] = mapped_column(sa.String(24), nullable=False)
    status: Mapped[str] = mapped_column(
        sa.String(16), nullable=False, default="RUNNING", server_default="RUNNING"
    )
    playbook_id: Mapped[str | None] = mapped_column(sa.String(80), nullable=True)
    playbook_version: Mapped[str | None] = mapped_column(sa.String(32), nullable=True)
    playbook_sha256: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    context_sha256: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    generation_config_json: Mapped[Any] = mapped_column(
        sa.JSON(none_as_null=True), nullable=False
    )
    source_manifest_json: Mapped[Any] = mapped_column(
        sa.JSON(none_as_null=True), nullable=False
    )
    probe_applicability_json: Mapped[Any] = mapped_column(
        sa.JSON(none_as_null=True), nullable=False, default=list
    )
    egress_json: Mapped[Any] = mapped_column(sa.JSON(none_as_null=True), nullable=False)
    request_sha256: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    candidate_count: Mapped[int] = mapped_column(
        sa.Integer(), nullable=False, default=0, server_default="0"
    )
    rejected_draft_count: Mapped[int] = mapped_column(
        sa.Integer(), nullable=False, default=0, server_default="0"
    )
    cost_usd: Mapped[Decimal | None] = mapped_column(ExactNumeric(), nullable=True)
    error_message: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)


class EvaluationCandidate(Versioned, OwnedRow, Base):
    __tablename__ = "evaluation_candidates"
    __table_args__ = (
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
        sa.Index(
            constraint_name("ix_evaluation_candidates_ws_dataset_status"),
            "workspace_id",
            "dataset_id",
            "approval_status",
        ),
        sa.Index(
            constraint_name("ix_evaluation_candidates_ws_dataset_sha"),
            "workspace_id",
            "dataset_id",
            "content_sha256",
        ),
        sa.Index(
            constraint_name("ix_evaluation_candidates_ws_project"),
            "workspace_id",
            "project_id",
        ),
    )
    project_id: Mapped[str] = mapped_column(sa.String(36), nullable=False)
    dataset_id: Mapped[str] = mapped_column(sa.String(36), nullable=False)
    generation_run_id: Mapped[str | None] = mapped_column(sa.String(36), nullable=True)
    case_key: Mapped[str] = mapped_column(sa.String(160), nullable=False)
    case_json: Mapped[Any] = mapped_column(sa.JSON(none_as_null=True), nullable=False)
    provenance_json: Mapped[Any] = mapped_column(
        sa.JSON(none_as_null=True), nullable=False
    )
    content_sha256: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    approval_status: Mapped[str] = mapped_column(
        sa.String(16), nullable=False, default="DRAFT", server_default="DRAFT"
    )
    approved_content_sha256: Mapped[str | None] = mapped_column(
        sa.String(64), nullable=True
    )
    approved_by: Mapped[str | None] = mapped_column(sa.String(120), nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    review_reason: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    published_dataset_version_id: Mapped[str | None] = mapped_column(
        sa.String(36), nullable=True
    )
