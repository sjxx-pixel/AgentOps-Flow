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
            "provider IN ('github', 'gitee', 'local')",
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
        sa.CheckConstraint(
            "trigger_type IN ('MANUAL', 'SCHEDULED', 'SCM_POLL', 'WEBHOOK', 'RETRY', 'REMEDIATION')",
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
