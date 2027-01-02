from datetime import datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column
from .base import Base, OwnedRow, Versioned, UTCDateTime, constraint_name


class Project(Versioned, OwnedRow, Base):
    __tablename__ = "projects"
    __table_args__ = (
        sa.CheckConstraint(
            "(provider IS NULL AND repository_url IS NULL AND default_branch IS NULL) OR "
            "(provider IS NOT NULL AND repository_url IS NOT NULL AND default_branch IS NOT NULL)",
            name=constraint_name("ck_projects_git_binding_all_or_none"),
        ),
        sa.CheckConstraint(
            "provider IS NOT NULL OR "
            "(credential_id IS NULL AND webhook_credential_id IS NULL AND webhook_branch_filter IS NULL AND webhook_blueprint_id IS NULL AND auto_deploy_environment_id IS NULL)",
            name=constraint_name("ck_projects_local_only_no_git_links"),
        ),
        sa.CheckConstraint(
            "provider IS NULL OR "
            "provider IN ('github', 'gitee', 'gitlab', 'gitea', 'generic_git', 'local')",
            name=constraint_name("ck_projects_provider_values"),
        ),
        sa.UniqueConstraint(
            "workspace_id", "id", name=constraint_name("uq_projects_workspace_id_id")
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=constraint_name("fk_projects_workspace_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "credential_id"],
            ["credentials.workspace_id", "credentials.id"],
            name=constraint_name("fk_projects_credential_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "webhook_credential_id"],
            ["credentials.workspace_id", "credentials.id"],
            name=constraint_name("fk_projects_webhook_credential_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "webhook_blueprint_id"],
            ["pipeline_blueprints.workspace_id", "pipeline_blueprints.id"],
            name=constraint_name("fk_projects_webhook_blueprint_id"),
            use_alter=True,
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "auto_deploy_environment_id"],
            ["deployment_environments.workspace_id", "deployment_environments.id"],
            name=constraint_name("fk_projects_auto_deploy_environment_id"),
            use_alter=True,
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "baseline_eval_run_id"],
            ["eval_runs.workspace_id", "eval_runs.id"],
            name=constraint_name("fk_projects_baseline_eval_run_id"),
            use_alter=True,
        ),
        sa.CheckConstraint(
            "version_no >= 1", name=constraint_name("ck_projects_version_no")
        ),
        sa.UniqueConstraint(
            "workspace_id",
            "slug",
            name=constraint_name("uq_projects_workspace_id_slug"),
        ),
        sa.CheckConstraint(
            "status IN ('ACTIVE', 'ARCHIVED')",
            name=constraint_name("ck_projects_status"),
        ),
    )
    slug: Mapped[str] = mapped_column(sa.String(80), nullable=False)
    name: Mapped[str] = mapped_column(sa.String(160), nullable=False)
    status: Mapped[str] = mapped_column(
        sa.String(16), nullable=False, server_default="ACTIVE"
    )
    provider: Mapped[str | None] = mapped_column(sa.String(40), nullable=True)
    repository_url: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    default_branch: Mapped[str | None] = mapped_column(sa.String(255), nullable=True)
    credential_id: Mapped[str | None] = mapped_column(sa.String(36), nullable=True)
    webhook_credential_id: Mapped[str | None] = mapped_column(
        sa.String(36), nullable=True
    )
    webhook_branch_filter: Mapped[str | None] = mapped_column(
        sa.String(255), nullable=True
    )
    webhook_blueprint_id: Mapped[str | None] = mapped_column(
        sa.String(36), nullable=True
    )
    auto_deploy_environment_id: Mapped[str | None] = mapped_column(
        sa.String(36), nullable=True
    )
    stack_profile_json: Mapped[Any | None] = mapped_column(
        sa.JSON(none_as_null=True), nullable=True
    )
    stack_overrides_json: Mapped[Any] = mapped_column(
        sa.JSON(none_as_null=True), nullable=False, default=dict
    )
    baseline_eval_run_id: Mapped[str | None] = mapped_column(
        sa.String(36), nullable=True
    )
    remediation_allowed_roots_json: Mapped[list[str] | None] = mapped_column(
        sa.JSON(none_as_null=True), nullable=True
    )


class PipelineBlueprint(Versioned, OwnedRow, Base):
    __tablename__ = "pipeline_blueprints"
    __table_args__ = (
        sa.UniqueConstraint(
            "workspace_id",
            "id",
            name=constraint_name("uq_pipeline_blueprints_workspace_id_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=constraint_name("fk_pipeline_blueprints_workspace_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "project_id"],
            ["projects.workspace_id", "projects.id"],
            name=constraint_name("fk_pipeline_blueprints_project_id"),
        ),
        sa.CheckConstraint(
            "version_no >= 1", name=constraint_name("ck_pipeline_blueprints_version_no")
        ),
        sa.UniqueConstraint(
            "workspace_id",
            "project_id",
            "revision",
            name=constraint_name(
                "uq_pipeline_blueprints_workspace_id_project_id_revision"
            ),
        ),
        sa.CheckConstraint(
            "revision >= 1", name=constraint_name("ck_pipeline_blueprints_revision")
        ),
        sa.CheckConstraint(
            "existing_jenkinsfile_mode IN ('GENERATED', 'EXISTING')",
            name=constraint_name("ck_pipeline_blueprints_existing_jenkinsfile_mode"),
        ),
    )
    project_id: Mapped[str] = mapped_column(sa.String(36), nullable=False)
    revision: Mapped[int] = mapped_column(sa.Integer(), nullable=False)
    stage_config_json: Mapped[Any] = mapped_column(
        sa.JSON(none_as_null=True), nullable=False
    )
    schedule_cron: Mapped[str | None] = mapped_column(sa.String(100), nullable=True)
    poll_scm_cron: Mapped[str | None] = mapped_column(sa.String(100), nullable=True)
    template_version: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    rendered_jenkinsfile: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    existing_jenkinsfile_mode: Mapped[str] = mapped_column(
        sa.String(16), nullable=False
    )


class PipelineRun(Versioned, OwnedRow, Base):
    __tablename__ = "pipeline_runs"
    __table_args__ = (
        sa.UniqueConstraint(
            "workspace_id",
            "id",
            name=constraint_name("uq_pipeline_runs_workspace_id_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=constraint_name("fk_pipeline_runs_workspace_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "project_id"],
            ["projects.workspace_id", "projects.id"],
            name=constraint_name("fk_pipeline_runs_project_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "blueprint_id"],
            ["pipeline_blueprints.workspace_id", "pipeline_blueprints.id"],
            name=constraint_name("fk_pipeline_runs_blueprint_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "policy_id"],
            ["quality_gate_policies.workspace_id", "quality_gate_policies.id"],
            name=constraint_name("fk_pipeline_runs_policy_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "baseline_eval_run_id"],
            ["eval_runs.workspace_id", "eval_runs.id"],
            name=constraint_name("fk_pipeline_runs_baseline_eval_run_id"),
            use_alter=True,
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "retry_of_run_id"],
            ["pipeline_runs.workspace_id", "pipeline_runs.id"],
            name=constraint_name("fk_pipeline_runs_retry_of_run_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "source_snapshot_id"],
            ["source_snapshots.workspace_id", "source_snapshots.id"],
            name=constraint_name("fk_pipeline_runs_source_snapshot_id"),
        ),
        sa.CheckConstraint(
            "version_no >= 1", name=constraint_name("ck_pipeline_runs_version_no")
        ),
        sa.UniqueConstraint(
            "workspace_id",
            "client_run_token",
            name=constraint_name("uq_pipeline_runs_workspace_id_client_run_token"),
        ),
        sa.Index(
            constraint_name("ix_pipeline_runs_workspace_id_project_id_created_at_id"),
            "workspace_id",
            "project_id",
            "created_at",
            "id",
        ),
        sa.Index(
            constraint_name("ix_pipeline_runs_workspace_id_status"),
            "workspace_id",
            "status",
        ),
        sa.Index(
            constraint_name("ix_pipeline_runs_workspace_id_source_snapshot_id"),
            "workspace_id",
            "source_snapshot_id",
        ),
        sa.CheckConstraint(
            "trigger_type IN ('MANUAL', 'SCHEDULED', 'SCM_POLL', 'WEBHOOK', 'RETRY', 'REMEDIATION', 'LOCAL_SDK')",
            name=constraint_name("ck_pipeline_runs_trigger_type"),
        ),
        sa.CheckConstraint(
            "status IN ('CREATED', 'TRIGGERING', 'QUEUED', 'RUNNING', 'GATE_EVALUATING', 'SUCCEEDED', 'FAILED', 'ABORTED', 'SYNC_ERROR', 'GATE_BLOCKED', 'WAIVED')",
            name=constraint_name("ck_pipeline_runs_status"),
        ),
    )
    project_id: Mapped[str] = mapped_column(sa.String(36), nullable=False)
    blueprint_id: Mapped[str] = mapped_column(sa.String(36), nullable=False)
    policy_id: Mapped[str] = mapped_column(sa.String(36), nullable=False)
    baseline_eval_run_id: Mapped[str | None] = mapped_column(
        sa.String(36), nullable=True
    )
    cancel_requested_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime(), nullable=True
    )
    retry_of_run_id: Mapped[str | None] = mapped_column(sa.String(36), nullable=True)
    source_snapshot_id: Mapped[str | None] = mapped_column(
        sa.String(36), nullable=True
    )
    client_run_token: Mapped[str] = mapped_column(sa.String(36), nullable=False)
    commit_sha: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    branch: Mapped[str] = mapped_column(sa.String(255), nullable=False)
    parameters_json: Mapped[Any] = mapped_column(
        sa.JSON(none_as_null=True), nullable=False
    )
    status: Mapped[str] = mapped_column(sa.String(24), nullable=False)
    external_queue_id: Mapped[str | None] = mapped_column(sa.String(128), nullable=True)
    external_build_number: Mapped[int | None] = mapped_column(
        sa.Integer(), nullable=True
    )
    trigger_type: Mapped[str] = mapped_column(sa.String(16), nullable=False)
    eval_plan_json: Mapped[dict[str, Any] | None] = mapped_column(
        sa.JSON(none_as_null=True), nullable=True
    )
    controller_identity_sha256: Mapped[str | None] = mapped_column(
        sa.String(64), nullable=True
    )
    automation_policy_sha256: Mapped[str | None] = mapped_column(
        sa.String(64), nullable=True
    )
    execution_spec_sha256: Mapped[str | None] = mapped_column(
        sa.String(64), nullable=True
    )
    test_summary_json: Mapped[Any | None] = mapped_column(
        sa.JSON(none_as_null=True), nullable=True
    )
    queued_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)


class StageExecution(OwnedRow, Base):
    __tablename__ = "stage_executions"
    __table_args__ = (
        sa.UniqueConstraint(
            "workspace_id",
            "id",
            name=constraint_name("uq_stage_executions_workspace_id_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=constraint_name("fk_stage_executions_workspace_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "pipeline_run_id"],
            ["pipeline_runs.workspace_id", "pipeline_runs.id"],
            name=constraint_name("fk_stage_executions_pipeline_run_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "log_artifact_id"],
            ["artifacts.workspace_id", "artifacts.id"],
            name=constraint_name("fk_stage_executions_log_artifact_id"),
            use_alter=True,
        ),
        sa.UniqueConstraint(
            "workspace_id",
            "pipeline_run_id",
            "stage_key",
            name=constraint_name(
                "uq_stage_executions_workspace_id_pipeline_run_id_stage_key"
            ),
        ),
        sa.UniqueConstraint(
            "workspace_id",
            "pipeline_run_id",
            "ordinal",
            name=constraint_name(
                "uq_stage_executions_workspace_id_pipeline_run_id_ordinal"
            ),
        ),
        sa.CheckConstraint(
            "ordinal >= 0", name=constraint_name("ck_stage_executions_ordinal")
        ),
        sa.CheckConstraint(
            "status IN ('PENDING', 'RUNNING', 'SUCCEEDED', 'FAILED', 'SKIPPED', 'CANCELED', 'ERROR')",
            name=constraint_name("ck_stage_executions_status"),
        ),
    )
    pipeline_run_id: Mapped[str] = mapped_column(sa.String(36), nullable=False)
    stage_key: Mapped[str] = mapped_column(sa.String(80), nullable=False)
    ordinal: Mapped[int] = mapped_column(sa.Integer(), nullable=False)
    status: Mapped[str] = mapped_column(sa.String(24), nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    log_artifact_id: Mapped[str | None] = mapped_column(sa.String(36), nullable=True)


class Artifact(OwnedRow, Base):
    __tablename__ = "artifacts"
    __table_args__ = (
        sa.UniqueConstraint(
            "workspace_id", "id", name=constraint_name("uq_artifacts_workspace_id_id")
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=constraint_name("fk_artifacts_workspace_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "project_id"],
            ["projects.workspace_id", "projects.id"],
            name=constraint_name("fk_artifacts_project_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "pipeline_run_id"],
            ["pipeline_runs.workspace_id", "pipeline_runs.id"],
            name=constraint_name("fk_artifacts_pipeline_run_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "stage_execution_id"],
            ["stage_executions.workspace_id", "stage_executions.id"],
            name=constraint_name("fk_artifacts_stage_execution_id"),
        ),
        sa.Index(
            constraint_name("ix_artifacts_workspace_id_pipeline_run_id"),
            "workspace_id",
            "pipeline_run_id",
        ),
        sa.Index(
            constraint_name("ix_artifacts_workspace_id_content_sha256"),
            "workspace_id",
            "content_sha256",
        ),
        sa.CheckConstraint(
            "size_bytes >= 0", name=constraint_name("ck_artifacts_size_bytes")
        ),
    )
    project_id: Mapped[str] = mapped_column(sa.String(36), nullable=False)
    pipeline_run_id: Mapped[str | None] = mapped_column(sa.String(36), nullable=True)
    stage_execution_id: Mapped[str | None] = mapped_column(sa.String(36), nullable=True)
    name: Mapped[str] = mapped_column(sa.String(255), nullable=False)
    media_type: Mapped[str] = mapped_column(sa.String(120), nullable=False)
    storage_key: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    content_sha256: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    size_bytes: Mapped[int] = mapped_column(sa.BigInteger(), nullable=False)


class ProjectContextNote(Versioned, OwnedRow, Base):
    __tablename__ = "project_context_notes"
    __table_args__ = (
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
            "kind IN ('SPEC', 'RULE', 'LESSON', 'CONSTRAINT', 'TOOL_CONTRACT', 'STATE_MACHINE', 'IO_CONTRACT')",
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
        sa.Index(
            constraint_name("ix_project_context_notes_ws_project_status"),
            "workspace_id",
            "project_id",
            "review_status",
        ),
    )
    project_id: Mapped[str] = mapped_column(sa.String(36), nullable=False)
    kind: Mapped[str] = mapped_column(sa.String(24), nullable=False)
    title: Mapped[str] = mapped_column(sa.String(200), nullable=False)
    body_json: Mapped[Any] = mapped_column(sa.JSON(none_as_null=True), nullable=False)
    source_refs_json: Mapped[Any] = mapped_column(
        sa.JSON(none_as_null=True), nullable=False, default=list
    )
    sensitivity_level: Mapped[str] = mapped_column(
        sa.String(16), nullable=False, default="INTERNAL", server_default="INTERNAL"
    )
    allow_external_llm: Mapped[bool] = mapped_column(
        sa.Boolean(), nullable=False, default=False, server_default=sa.false()
    )
    content_sha256: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    review_status: Mapped[str] = mapped_column(
        sa.String(16), nullable=False, default="DRAFT", server_default="DRAFT"
    )
    reviewed_content_sha256: Mapped[str | None] = mapped_column(
        sa.String(64), nullable=True
    )
    reviewed_by: Mapped[str | None] = mapped_column(sa.String(120), nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)


class SourceSnapshot(OwnedRow, Base):
    __tablename__ = "source_snapshots"
    __table_args__ = (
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
            use_alter=True,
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
        sa.Index(
            constraint_name("ix_source_snapshots_workspace_project_created"),
            "workspace_id",
            "project_id",
            "created_at",
            "id",
        ),
        sa.Index(
            constraint_name("ix_source_snapshots_workspace_project_sha256"),
            "workspace_id",
            "project_id",
            "content_sha256",
        ),
        sa.Index(
            constraint_name("ix_source_snapshots_workspace_artifact"),
            "workspace_id",
            "artifact_id",
        ),
    )
    project_id: Mapped[str] = mapped_column(sa.String(36), nullable=False)
    artifact_id: Mapped[str | None] = mapped_column(sa.String(36), nullable=True)
    origin: Mapped[str] = mapped_column(sa.String(24), nullable=False)
    content_sha256: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    size_bytes: Mapped[int] = mapped_column(sa.BigInteger(), nullable=False)
    file_count: Mapped[int] = mapped_column(sa.Integer(), nullable=False)
    label: Mapped[str | None] = mapped_column(sa.String(160), nullable=True)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(
        sa.JSON(none_as_null=True), nullable=False, default=dict
    )
    archive_purged_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime(), nullable=True
    )
    created_by: Mapped[str | None] = mapped_column(sa.String(36), nullable=True)


class SourceSnapshotGrant(OwnedRow, Base):
    __tablename__ = "source_snapshot_grants"
    __table_args__ = (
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
        sa.Index(
            constraint_name("ix_source_snapshot_grants_ws_target"),
            "workspace_id",
            "target_kind",
            "target_id",
            "status",
        ),
        sa.Index(
            constraint_name("ix_source_snapshot_grants_ws_snapshot"),
            "workspace_id",
            "snapshot_id",
        ),
    )
    project_id: Mapped[str] = mapped_column(sa.String(36), nullable=False)
    snapshot_id: Mapped[str] = mapped_column(sa.String(36), nullable=False)
    target_kind: Mapped[str] = mapped_column(sa.String(24), nullable=False)
    target_id: Mapped[str] = mapped_column(sa.String(36), nullable=False)
    token_sha256: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    status: Mapped[str] = mapped_column(
        sa.String(16), nullable=False, default="ISSUED", server_default="ISSUED"
    )
    fetch_count: Mapped[int] = mapped_column(
        sa.Integer(), nullable=False, default=0, server_default="0"
    )
    max_fetches: Mapped[int] = mapped_column(
        sa.Integer(), nullable=False, default=5, server_default="5"
    )
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
