from datetime import datetime
from decimal import Decimal
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column
from .base import Base, ExactNumeric, OwnedRow, Versioned, UTCDateTime, constraint_name


class DeploymentEnvironment(Versioned, OwnedRow, Base):
    __tablename__ = "deployment_environments"
    __table_args__ = (
        sa.UniqueConstraint(
            "workspace_id",
            "id",
            name=constraint_name("uq_deployment_environments_workspace_id_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=constraint_name("fk_deployment_environments_workspace_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "project_id"],
            ["projects.workspace_id", "projects.id"],
            name=constraint_name("fk_deployment_environments_project_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "env_credential_id"],
            ["credentials.workspace_id", "credentials.id"],
            name=constraint_name("fk_deployment_environments_env_credential_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "ssh_credential_id"],
            ["credentials.workspace_id", "credentials.id"],
            name=constraint_name("fk_deployment_environments_ssh_credential_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "locked_by_release_id"],
            ["releases.workspace_id", "releases.id"],
            name=constraint_name("fk_deployment_environments_locked_by_release_id"),
            use_alter=True,
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "locked_by_bootstrap_job_id"],
            ["data_bootstrap_jobs.workspace_id", "data_bootstrap_jobs.id"],
            name=constraint_name("fk_deployment_environments_locked_by_bootstrap_job_id"),
            use_alter=True,
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "current_healthy_release_id"],
            ["releases.workspace_id", "releases.id"],
            name=constraint_name(
                "fk_deployment_environments_current_healthy_release_id"
            ),
            use_alter=True,
        ),
        sa.CheckConstraint(
            "version_no >= 1",
            name=constraint_name("ck_deployment_environments_version_no"),
        ),
        sa.UniqueConstraint(
            "workspace_id",
            "project_id",
            "name",
            name=constraint_name(
                "uq_deployment_environments_workspace_id_project_id_name"
            ),
        ),
        sa.UniqueConstraint(
            "compose_project_name",
            name=constraint_name("uq_deployment_environments_compose_project_name"),
        ),
        sa.CheckConstraint(
            "(locked_until IS NULL) = (locked_by_release_id IS NULL AND locked_by_bootstrap_job_id IS NULL)",
            name=constraint_name("ck_deployment_environments_lock"),
        ),
        sa.CheckConstraint(
            "NOT (locked_by_release_id IS NOT NULL AND locked_by_bootstrap_job_id IS NOT NULL)",
            name=constraint_name("ck_deployment_environments_lock_exclusive"),
        ),
        sa.CheckConstraint(
            "deploy_mode IN ('MANAGED_IMAGE', 'REPO_COMPOSE')",
            name=constraint_name("ck_deployment_environments_deploy_mode"),
        ),
        sa.CheckConstraint(
            "target_type IN ('LOCAL_COMPOSE', 'REMOTE_SSH_COMPOSE')",
            name=constraint_name("ck_deployment_environments_target_type"),
        ),
        sa.CheckConstraint(
            "probe_mode IN ('HTTP', 'TCP')",
            name=constraint_name("ck_deployment_environments_probe_mode"),
        ),
        sa.CheckConstraint(
            "container_port BETWEEN 1 AND 65535",
            name=constraint_name("ck_deployment_environments_container_port"),
        ),
        sa.CheckConstraint(
            "ssh_port BETWEEN 1 AND 65535",
            name=constraint_name("ck_deployment_environments_ssh_port"),
        ),
        sa.CheckConstraint(
            "protection_level IN ('STANDARD', 'PROTECTED')",
            name=constraint_name("ck_deployment_environments_protection_level"),
        ),
        sa.CheckConstraint(
            "minimum_evidence_trust IN ('UNVERIFIED', 'SELF_REPORTED', 'OBSERVED', 'ATTESTED')",
            name=constraint_name("ck_deployment_environments_minimum_evidence_trust"),
        ),
        sa.CheckConstraint(
            "NOT (require_evaluation AND allow_skipped_gate)",
            name=constraint_name("ck_deployment_environments_eval_skip_policy"),
        ),
    )
    project_id: Mapped[str] = mapped_column(sa.String(36), nullable=False)
    name: Mapped[str] = mapped_column(sa.String(80), nullable=False)
    deploy_mode: Mapped[str] = mapped_column(
        sa.String(24),
        nullable=False,
        default="MANAGED_IMAGE",
        server_default="MANAGED_IMAGE",
    )
    target_type: Mapped[str] = mapped_column(
        sa.String(24),
        nullable=False,
        default="LOCAL_COMPOSE",
        server_default="LOCAL_COMPOSE",
    )
    compose_file: Mapped[str] = mapped_column(
        sa.String(255),
        nullable=False,
        default="docker-compose.yml",
        server_default="docker-compose.yml",
    )
    entry_service: Mapped[str | None] = mapped_column(sa.String(120), nullable=True)
    container_port: Mapped[int] = mapped_column(
        sa.Integer(), nullable=False, default=8080, server_default="8080"
    )
    probe_mode: Mapped[str] = mapped_column(
        sa.String(16), nullable=False, default="HTTP", server_default="HTTP"
    )
    health_path: Mapped[str] = mapped_column(
        sa.String(255), nullable=False, default="/health", server_default="/health"
    )
    ready_path: Mapped[str | None] = mapped_column(sa.String(255), nullable=True)
    env_credential_id: Mapped[str | None] = mapped_column(sa.String(36), nullable=True)
    allowed_bind_prefixes_json: Mapped[Any] = mapped_column(
        sa.JSON(none_as_null=True),
        nullable=False,
        default=list,
        server_default="[]",
    )
    ssh_host: Mapped[str | None] = mapped_column(sa.String(255), nullable=True)
    ssh_port: Mapped[int] = mapped_column(
        sa.Integer(), nullable=False, default=22, server_default="22"
    )
    ssh_user: Mapped[str | None] = mapped_column(sa.String(120), nullable=True)
    ssh_credential_id: Mapped[str | None] = mapped_column(sa.String(36), nullable=True)
    ssh_known_hosts: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    remote_deploy_dir: Mapped[str | None] = mapped_column(sa.String(512), nullable=True)
    locked_by_release_id: Mapped[str | None] = mapped_column(
        sa.String(36), nullable=True
    )
    locked_by_bootstrap_job_id: Mapped[str | None] = mapped_column(
        sa.String(36), nullable=True
    )
    locked_until: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    current_healthy_release_id: Mapped[str | None] = mapped_column(
        sa.String(36), nullable=True
    )
    require_manual_approval: Mapped[bool] = mapped_column(sa.Boolean(), nullable=False)
    protection_level: Mapped[str] = mapped_column(
        sa.String(16), nullable=False, default="STANDARD", server_default="STANDARD"
    )
    minimum_evidence_trust: Mapped[str] = mapped_column(
        sa.String(24), nullable=False, default="UNVERIFIED", server_default="UNVERIFIED"
    )
    require_evaluation: Mapped[bool] = mapped_column(
        sa.Boolean(), nullable=False, default=False, server_default=sa.false()
    )
    allow_skipped_gate: Mapped[bool] = mapped_column(
        sa.Boolean(), nullable=False, default=True, server_default=sa.true()
    )
    persistence_policy_json: Mapped[Any | None] = mapped_column(
        sa.JSON(none_as_null=True), nullable=True
    )
    compose_options_json: Mapped[Any | None] = mapped_column(
        sa.JSON(none_as_null=True), nullable=True
    )
    compose_project_name: Mapped[str] = mapped_column(sa.String(80), nullable=False)

    @property
    def compose_options(self) -> Any | None:
        return self.compose_options_json


class Release(Versioned, OwnedRow, Base):
    __tablename__ = "releases"
    __table_args__ = (
        sa.UniqueConstraint(
            "workspace_id", "id", name=constraint_name("uq_releases_workspace_id_id")
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=constraint_name("fk_releases_workspace_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "project_id"],
            ["projects.workspace_id", "projects.id"],
            name=constraint_name("fk_releases_project_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "environment_id"],
            ["deployment_environments.workspace_id", "deployment_environments.id"],
            name=constraint_name("fk_releases_environment_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "pipeline_run_id"],
            ["pipeline_runs.workspace_id", "pipeline_runs.id"],
            name=constraint_name("fk_releases_pipeline_run_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "rollback_target_release_id"],
            ["releases.workspace_id", "releases.id"],
            name=constraint_name("fk_releases_rollback_target_release_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "rollback_of_release_id"],
            ["releases.workspace_id", "releases.id"],
            name=constraint_name("fk_releases_rollback_of_release_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "approved_by"],
            ["users.workspace_id", "users.id"],
            name=constraint_name("fk_releases_approved_by"),
        ),
        sa.CheckConstraint(
            "version_no >= 1", name=constraint_name("ck_releases_version_no")
        ),
        sa.UniqueConstraint(
            "workspace_id",
            "client_run_token",
            name=constraint_name("uq_releases_workspace_id_client_run_token"),
        ),
        sa.Index(
            constraint_name("ix_releases_workspace_id_environment_id_created_at_id"),
            "workspace_id",
            "environment_id",
            "created_at",
            "id",
        ),
        sa.CheckConstraint(
            "is_rollback = (rollback_target_release_id IS NOT NULL) AND is_rollback = (rollback_of_release_id IS NOT NULL)",
            name=constraint_name("ck_releases_rollback"),
        ),
        sa.CheckConstraint(
            "status IN ('PENDING_APPROVAL', 'ACQUIRING_LOCK', 'DEPLOYING', 'VERIFYING_HEALTH', 'HEALTHY', 'DEGRADED', 'ROLLING_BACK', 'ROLLED_BACK', 'FAILED')",
            name=constraint_name("ck_releases_status"),
        ),
        sa.CheckConstraint(
            "deploy_mode IS NULL OR deploy_mode IN ('MANAGED_IMAGE', 'REPO_COMPOSE')",
            name=constraint_name("ck_releases_deploy_mode"),
        ),
    )
    project_id: Mapped[str] = mapped_column(sa.String(36), nullable=False)
    environment_id: Mapped[str] = mapped_column(sa.String(36), nullable=False)
    pipeline_run_id: Mapped[str] = mapped_column(sa.String(36), nullable=False)
    commit_sha: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    image_tag: Mapped[str] = mapped_column(sa.String(255), nullable=False)
    image_digest: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    client_run_token: Mapped[str] = mapped_column(sa.String(36), nullable=False)
    is_rollback: Mapped[bool] = mapped_column(sa.Boolean(), nullable=False)
    rollback_target_release_id: Mapped[str | None] = mapped_column(
        sa.String(36), nullable=True
    )
    rollback_of_release_id: Mapped[str | None] = mapped_column(
        sa.String(36), nullable=True
    )
    status: Mapped[str] = mapped_column(sa.String(24), nullable=False)
    health_check_json: Mapped[Any | None] = mapped_column(
        sa.JSON(none_as_null=True), nullable=True
    )
    approved_by: Mapped[str | None] = mapped_column(sa.String(36), nullable=True)
    deploy_mode: Mapped[str | None] = mapped_column(sa.String(24), nullable=True)
    environment_config_sha256: Mapped[str | None] = mapped_column(
        sa.String(64), nullable=True
    )
    authorization_snapshot_sha256: Mapped[str | None] = mapped_column(
        sa.String(64), nullable=True
    )
    automation_policy_sha256: Mapped[str | None] = mapped_column(
        sa.String(64), nullable=True
    )
    controller_identity_sha256: Mapped[str | None] = mapped_column(
        sa.String(64), nullable=True
    )
    compose_content_sha256: Mapped[str | None] = mapped_column(
        sa.String(64), nullable=True
    )
    migration_command_sha256: Mapped[str | None] = mapped_column(
        sa.String(64), nullable=True
    )
    migration_result_json: Mapped[Any | None] = mapped_column(
        sa.JSON(none_as_null=True), nullable=True
    )
    submitted_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)


class DataBootstrapJob(Versioned, OwnedRow, Base):
    __tablename__ = "data_bootstrap_jobs"
    __table_args__ = (
        sa.UniqueConstraint(
            "workspace_id",
            "id",
            name=constraint_name("uq_data_bootstrap_jobs_workspace_id_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=constraint_name("fk_data_bootstrap_jobs_workspace_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "project_id"],
            ["projects.workspace_id", "projects.id"],
            name=constraint_name("fk_data_bootstrap_jobs_project_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "environment_id"],
            ["deployment_environments.workspace_id", "deployment_environments.id"],
            name=constraint_name("fk_data_bootstrap_jobs_environment_id"),
        ),
        sa.UniqueConstraint(
            "workspace_id",
            "client_run_token",
            name=constraint_name("uq_data_bootstrap_jobs_workspace_id_client_run_token"),
        ),
        sa.CheckConstraint(
            "version_no >= 1",
            name=constraint_name("ck_data_bootstrap_jobs_version_no"),
        ),
        sa.CheckConstraint(
            "source_kind IN ('HOST_PATH', 'DIRECT_UPLOAD')",
            name=constraint_name("ck_data_bootstrap_jobs_source_kind"),
        ),
        sa.CheckConstraint(
            "payload_kind IN ('SQLITE_DB', 'DIRECTORY_ARCHIVE', 'SQL_DUMP')",
            name=constraint_name("ck_data_bootstrap_jobs_payload_kind"),
        ),
        sa.CheckConstraint(
            "mode IN ('IF_EMPTY', 'BACKUP_AND_REPLACE')",
            name=constraint_name("ck_data_bootstrap_jobs_mode"),
        ),
        sa.CheckConstraint(
            "status IN ('PENDING', 'ACQUIRING_LOCK', 'PACKAGING', 'BACKING_UP', 'IMPORTING', 'SUCCEEDED', 'FAILED', 'ABORTED')",
            name=constraint_name("ck_data_bootstrap_jobs_status"),
        ),
        sa.Index(
            constraint_name("ix_data_bootstrap_jobs_workspace_id_env_id_created_at"),
            "workspace_id",
            "environment_id",
            "created_at",
            "id",
        ),
    )
    project_id: Mapped[str] = mapped_column(sa.String(36), nullable=False)
    environment_id: Mapped[str] = mapped_column(sa.String(36), nullable=False)
    client_run_token: Mapped[str] = mapped_column(sa.String(36), nullable=False)
    source_kind: Mapped[str] = mapped_column(sa.String(24), nullable=False)
    payload_kind: Mapped[str] = mapped_column(sa.String(24), nullable=False)
    mode: Mapped[str] = mapped_column(sa.String(24), nullable=False, default="IF_EMPTY")
    target_service: Mapped[str] = mapped_column(sa.String(120), nullable=False)
    target_path: Mapped[str] = mapped_column(sa.String(512), nullable=False)
    source_relative_path: Mapped[str | None] = mapped_column(sa.String(512), nullable=True)
    host_command_id: Mapped[str | None] = mapped_column(sa.String(36), nullable=True)
    payload_sha256: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    payload_bytes: Mapped[int] = mapped_column(sa.BigInteger(), nullable=False, default=0)
    backup_ref: Mapped[str | None] = mapped_column(sa.String(512), nullable=True)
    status: Mapped[str] = mapped_column(sa.String(24), nullable=False)
    result_json: Mapped[Any | None] = mapped_column(sa.JSON(none_as_null=True), nullable=True)
    initiated_by: Mapped[str | None] = mapped_column(sa.String(36), nullable=True)
    reason: Mapped[str | None] = mapped_column(sa.String(256), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)


class DiagnosticReport(OwnedRow, Base):
    __tablename__ = "diagnostic_reports"
    __table_args__ = (
        sa.UniqueConstraint(
            "workspace_id",
            "id",
            name=constraint_name("uq_diagnostic_reports_workspace_id_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=constraint_name("fk_diagnostic_reports_workspace_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "pipeline_run_id"],
            ["pipeline_runs.workspace_id", "pipeline_runs.id"],
            name=constraint_name("fk_diagnostic_reports_pipeline_run_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "eval_run_id"],
            ["eval_runs.workspace_id", "eval_runs.id"],
            name=constraint_name("fk_diagnostic_reports_eval_run_id"),
        ),
        sa.Index(
            constraint_name(
                "ix_diagnostic_reports_workspace_id_pipeline_run_id_created_at_id"
            ),
            "workspace_id",
            "pipeline_run_id",
            "created_at",
            "id",
        ),
        sa.CheckConstraint(
            "confidence BETWEEN 0 AND 1",
            name=constraint_name("ck_diagnostic_reports_confidence"),
        ),
        sa.CheckConstraint(
            "feedback_status IN ('UNRATED', 'HELPFUL', 'UNHELPFUL')",
            name=constraint_name("ck_diagnostic_reports_feedback_status"),
        ),
    )
    pipeline_run_id: Mapped[str] = mapped_column(sa.String(36), nullable=False)
    eval_run_id: Mapped[str | None] = mapped_column(sa.String(36), nullable=True)
    facts_json: Mapped[Any] = mapped_column(sa.JSON(none_as_null=True), nullable=False)
    hypotheses_json: Mapped[Any] = mapped_column(
        sa.JSON(none_as_null=True), nullable=False
    )
    root_cause_category: Mapped[str | None] = mapped_column(
        sa.String(80), nullable=True
    )
    confidence: Mapped[Decimal | None] = mapped_column(ExactNumeric(), nullable=True)
    recommended_fixes_json: Mapped[Any] = mapped_column(
        sa.JSON(none_as_null=True), nullable=False
    )
    suggested_cases_json: Mapped[Any] = mapped_column(
        sa.JSON(none_as_null=True), nullable=False
    )
    feedback_status: Mapped[str] = mapped_column(
        sa.String(16), nullable=False, server_default="UNRATED"
    )
    feedback_note: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
