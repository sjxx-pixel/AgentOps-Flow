"""Initial portable workspace schema."""

import hashlib
import sqlalchemy as sa
from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def constraint_name(name: str) -> str:
    if len(name) <= 63:
        return name
    return name[:54] + "_" + hashlib.sha256(name.encode()).hexdigest()[:8]


def upgrade():
    op.create_table(
        "workspaces",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("slug", sa.String(80), nullable=False),
        sa.Column("name", sa.String(160), nullable=False),
        sa.Column("jenkins_settings_json", sa.JSON(none_as_null=True), nullable=False),
        sa.Column("model_settings_json", sa.JSON(none_as_null=True), nullable=False),
        sa.UniqueConstraint("slug", name=constraint_name("uq_workspaces_slug")),
        sa.PrimaryKeyConstraint("id", name="pk_workspaces"),
    )

    op.create_table(
        "users",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("workspace_id", sa.String(36), nullable=False),
        sa.Column("subject", sa.String(200), nullable=False),
        sa.Column("display_name", sa.String(160), nullable=False),
        sa.Column("password_hash", sa.Text(), nullable=True),
        sa.Column("identity_provider", sa.String(40), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.UniqueConstraint(
            "workspace_id", "id", name=constraint_name("uq_users_workspace_id_id")
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=constraint_name("fk_users_workspace_id"),
        ),
        sa.UniqueConstraint(
            "workspace_id",
            "identity_provider",
            "subject",
            name=constraint_name("uq_users_workspace_id_identity_provider_subject"),
        ),
        sa.PrimaryKeyConstraint("id", name="pk_users"),
    )

    op.create_table(
        "workspace_memberships",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("workspace_id", sa.String(36), nullable=False),
        sa.Column("user_id", sa.String(36), nullable=False),
        sa.Column("role", sa.String(20), nullable=False),
        sa.UniqueConstraint(
            "workspace_id",
            "id",
            name=constraint_name("uq_workspace_memberships_workspace_id_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=constraint_name("fk_workspace_memberships_workspace_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "user_id"],
            ["users.workspace_id", "users.id"],
            name=constraint_name("fk_workspace_memberships_user_id"),
        ),
        sa.UniqueConstraint(
            "workspace_id",
            "user_id",
            name=constraint_name("uq_workspace_memberships_workspace_id_user_id"),
        ),
        sa.CheckConstraint(
            "role IN ('viewer', 'operator', 'admin')",
            name=constraint_name("ck_workspace_memberships_role"),
        ),
        sa.PrimaryKeyConstraint("id", name="pk_workspace_memberships"),
    )

    op.create_table(
        "credentials",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("workspace_id", sa.String(36), nullable=False),
        sa.Column("name", sa.String(160), nullable=False),
        sa.Column("kind", sa.String(40), nullable=False),
        sa.Column("ciphertext", sa.Text(), nullable=False),
        sa.Column("key_version", sa.String(64), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "workspace_id", "id", name=constraint_name("uq_credentials_workspace_id_id")
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=constraint_name("fk_credentials_workspace_id"),
        ),
        sa.UniqueConstraint(
            "workspace_id",
            "name",
            name=constraint_name("uq_credentials_workspace_id_name"),
        ),
        sa.PrimaryKeyConstraint("id", name="pk_credentials"),
    )

    op.create_table(
        "audit_entries",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("workspace_id", sa.String(36), nullable=False),
        sa.Column("actor_id", sa.String(36), nullable=False),
        sa.Column("operation", sa.String(100), nullable=False),
        sa.Column("resource_type", sa.String(80), nullable=False),
        sa.Column("resource_id", sa.String(36), nullable=True),
        sa.Column("correlation_id", sa.String(36), nullable=False),
        sa.Column("details_json", sa.JSON(none_as_null=True), nullable=False),
        sa.UniqueConstraint(
            "workspace_id",
            "id",
            name=constraint_name("uq_audit_entries_workspace_id_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=constraint_name("fk_audit_entries_workspace_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "actor_id"],
            ["users.workspace_id", "users.id"],
            name=constraint_name("fk_audit_entries_actor_id"),
        ),
        sa.PrimaryKeyConstraint("id", name="pk_audit_entries"),
    )
    op.create_index(
        constraint_name("ix_audit_entries_workspace_id_created_at_id"),
        "audit_entries",
        ["workspace_id", "created_at", "id"],
    )
    op.create_index(
        constraint_name("ix_audit_entries_workspace_id_correlation_id"),
        "audit_entries",
        ["workspace_id", "correlation_id"],
    )
    op.create_table(
        "idempotency_records",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("workspace_id", sa.String(36), nullable=False),
        sa.Column("operation", sa.String(100), nullable=False),
        sa.Column("idempotency_key", sa.String(128), nullable=False),
        sa.Column("request_hash", sa.String(64), nullable=False),
        sa.Column("resource_id", sa.String(36), nullable=False),
        sa.Column("response_status", sa.Integer(), nullable=False),
        sa.Column("response_json", sa.JSON(none_as_null=True), nullable=False),
        sa.UniqueConstraint(
            "workspace_id",
            "id",
            name=constraint_name("uq_idempotency_records_workspace_id_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=constraint_name("fk_idempotency_records_workspace_id"),
        ),
        sa.UniqueConstraint(
            "workspace_id",
            "operation",
            "idempotency_key",
            name=constraint_name(
                "uq_idempotency_records_workspace_id_operation_idempotency_key"
            ),
        ),
        sa.PrimaryKeyConstraint("id", name="pk_idempotency_records"),
    )

    op.create_table(
        "projects",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("workspace_id", sa.String(36), nullable=False),
        sa.Column("slug", sa.String(80), nullable=False),
        sa.Column("name", sa.String(160), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="ACTIVE"),
        sa.Column("provider", sa.String(40), nullable=False),
        sa.Column("repository_url", sa.Text(), nullable=False),
        sa.Column("default_branch", sa.String(255), nullable=False),
        sa.Column("credential_id", sa.String(36), nullable=True),
        sa.Column("stack_profile_json", sa.JSON(none_as_null=True), nullable=True),
        sa.Column("stack_overrides_json", sa.JSON(none_as_null=True), nullable=False),
        sa.Column("baseline_eval_run_id", sa.String(36), nullable=True),
        sa.Column("version_no", sa.Integer(), nullable=False, server_default="1"),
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
        sa.PrimaryKeyConstraint("id", name="pk_projects"),
    )

    op.create_table(
        "pipeline_blueprints",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("workspace_id", sa.String(36), nullable=False),
        sa.Column("project_id", sa.String(36), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("stage_config_json", sa.JSON(none_as_null=True), nullable=False),
        sa.Column("schedule_cron", sa.String(100), nullable=True),
        sa.Column("poll_scm_cron", sa.String(100), nullable=True),
        sa.Column("template_version", sa.String(64), nullable=False),
        sa.Column("rendered_jenkinsfile", sa.Text(), nullable=False),
        sa.Column("existing_jenkinsfile_mode", sa.String(16), nullable=False),
        sa.Column("version_no", sa.Integer(), nullable=False, server_default="1"),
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
        sa.PrimaryKeyConstraint("id", name="pk_pipeline_blueprints"),
    )

    op.create_table(
        "quality_gate_policies",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("workspace_id", sa.String(36), nullable=False),
        sa.Column("project_id", sa.String(36), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("rules_json", sa.JSON(none_as_null=True), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column(
            "block_warning", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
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
        sa.PrimaryKeyConstraint("id", name="pk_quality_gate_policies"),
    )

    op.create_table(
        "pipeline_runs",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("workspace_id", sa.String(36), nullable=False),
        sa.Column("project_id", sa.String(36), nullable=False),
        sa.Column("blueprint_id", sa.String(36), nullable=False),
        sa.Column("policy_id", sa.String(36), nullable=False),
        sa.Column("baseline_eval_run_id", sa.String(36), nullable=True),
        sa.Column("cancel_requested_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("retry_of_run_id", sa.String(36), nullable=True),
        sa.Column("client_run_token", sa.String(36), nullable=False),
        sa.Column("commit_sha", sa.String(64), nullable=True),
        sa.Column("branch", sa.String(255), nullable=False),
        sa.Column("parameters_json", sa.JSON(none_as_null=True), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("external_queue_id", sa.String(128), nullable=True),
        sa.Column("external_build_number", sa.Integer(), nullable=True),
        sa.Column("trigger_type", sa.String(16), nullable=False),
        sa.Column("test_summary_json", sa.JSON(none_as_null=True), nullable=True),
        sa.Column("queued_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("version_no", sa.Integer(), nullable=False, server_default="1"),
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
        sa.CheckConstraint(
            "trigger_type IN ('MANUAL', 'SCHEDULED', 'SCM_POLL', 'WEBHOOK', 'RETRY')",
            name=constraint_name("ck_pipeline_runs_trigger_type"),
        ),
        sa.CheckConstraint(
            "status IN ('CREATED', 'TRIGGERING', 'QUEUED', 'RUNNING', 'GATE_EVALUATING', 'SUCCEEDED', 'FAILED', 'ABORTED', 'SYNC_ERROR', 'GATE_BLOCKED', 'WAIVED')",
            name=constraint_name("ck_pipeline_runs_status"),
        ),
        sa.PrimaryKeyConstraint("id", name="pk_pipeline_runs"),
    )
    op.create_index(
        constraint_name("ix_pipeline_runs_workspace_id_project_id_created_at_id"),
        "pipeline_runs",
        ["workspace_id", "project_id", "created_at", "id"],
    )
    op.create_index(
        constraint_name("ix_pipeline_runs_workspace_id_status"),
        "pipeline_runs",
        ["workspace_id", "status"],
    )
    op.create_table(
        "stage_executions",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("workspace_id", sa.String(36), nullable=False),
        sa.Column("pipeline_run_id", sa.String(36), nullable=False),
        sa.Column("stage_key", sa.String(80), nullable=False),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("log_artifact_id", sa.String(36), nullable=True),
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
        sa.PrimaryKeyConstraint("id", name="pk_stage_executions"),
    )

    op.create_table(
        "artifacts",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("workspace_id", sa.String(36), nullable=False),
        sa.Column("project_id", sa.String(36), nullable=False),
        sa.Column("pipeline_run_id", sa.String(36), nullable=True),
        sa.Column("stage_execution_id", sa.String(36), nullable=True),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("media_type", sa.String(120), nullable=False),
        sa.Column("storage_key", sa.Text(), nullable=False),
        sa.Column("content_sha256", sa.String(64), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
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
        sa.CheckConstraint(
            "size_bytes >= 0", name=constraint_name("ck_artifacts_size_bytes")
        ),
        sa.PrimaryKeyConstraint("id", name="pk_artifacts"),
    )
    op.create_index(
        constraint_name("ix_artifacts_workspace_id_pipeline_run_id"),
        "artifacts",
        ["workspace_id", "pipeline_run_id"],
    )
    op.create_index(
        constraint_name("ix_artifacts_workspace_id_content_sha256"),
        "artifacts",
        ["workspace_id", "content_sha256"],
    )
    op.create_table(
        "eval_datasets",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("workspace_id", sa.String(36), nullable=False),
        sa.Column("project_id", sa.String(36), nullable=False),
        sa.Column("name", sa.String(160), nullable=False),
        sa.Column("sensitivity_level", sa.String(16), nullable=False),
        sa.Column(
            "allow_external_llm",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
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
        sa.PrimaryKeyConstraint("id", name="pk_eval_datasets"),
    )

    op.create_table(
        "eval_dataset_versions",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("workspace_id", sa.String(36), nullable=False),
        sa.Column("dataset_id", sa.String(36), nullable=False),
        sa.Column("version_tag", sa.String(80), nullable=False),
        sa.Column("content_sha256", sa.String(64), nullable=False),
        sa.Column("case_count", sa.Integer(), nullable=False),
        sa.Column("critical_case_count", sa.Integer(), nullable=False),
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
        sa.CheckConstraint(
            "0 <= critical_case_count AND critical_case_count <= case_count",
            name=constraint_name("ck_eval_dataset_versions_case_count"),
        ),
        sa.PrimaryKeyConstraint("id", name="pk_eval_dataset_versions"),
    )
    op.create_index(
        constraint_name(
            "ix_eval_dataset_versions_workspace_id_dataset_id_content_sha256"
        ),
        "eval_dataset_versions",
        ["workspace_id", "dataset_id", "content_sha256"],
    )
    op.create_table(
        "eval_cases",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("workspace_id", sa.String(36), nullable=False),
        sa.Column("dataset_version_id", sa.String(36), nullable=False),
        sa.Column("case_key", sa.String(160), nullable=False),
        sa.Column("category", sa.String(80), nullable=False),
        sa.Column("tags_json", sa.JSON(none_as_null=True), nullable=False),
        sa.Column("is_critical", sa.Boolean(), nullable=False),
        sa.Column("input_json", sa.JSON(none_as_null=True), nullable=False),
        sa.Column("expected_output_json", sa.JSON(none_as_null=True), nullable=True),
        sa.Column("expected_tools_json", sa.JSON(none_as_null=True), nullable=True),
        sa.Column("expected_contexts_json", sa.JSON(none_as_null=True), nullable=True),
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
        sa.PrimaryKeyConstraint("id", name="pk_eval_cases"),
    )

    op.create_table(
        "eval_runs",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("workspace_id", sa.String(36), nullable=False),
        sa.Column("project_id", sa.String(36), nullable=False),
        sa.Column("pipeline_run_id", sa.String(36), nullable=False),
        sa.Column("commit_sha", sa.String(64), nullable=True),
        sa.Column("dataset_version_id", sa.String(36), nullable=False),
        sa.Column("prompt_version", sa.String(160), nullable=True),
        sa.Column("evaluator_type", sa.String(80), nullable=False),
        sa.Column("evaluator_version", sa.String(80), nullable=False),
        sa.Column("eval_config_hash", sa.String(64), nullable=False),
        sa.Column("model_config_json", sa.JSON(none_as_null=True), nullable=True),
        sa.Column("env_fingerprint_json", sa.JSON(none_as_null=True), nullable=True),
        sa.Column("trial_index", sa.Integer(), nullable=False),
        sa.Column("total_trials", sa.Integer(), nullable=False),
        sa.Column("metrics_json", sa.JSON(none_as_null=True), nullable=True),
        sa.Column("p50_latency_ms", sa.Numeric(12, 6), nullable=True),
        sa.Column("p95_latency_ms", sa.Numeric(12, 6), nullable=True),
        sa.Column("prompt_tokens", sa.Integer(), nullable=True),
        sa.Column("completion_tokens", sa.Integer(), nullable=True),
        sa.Column("estimated_cost_usd", sa.Numeric(12, 6), nullable=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("failure_reason", sa.Text(), nullable=True),
        sa.Column("report_sha256", sa.String(64), nullable=True),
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
            "evaluator_type",
            "eval_config_hash",
            "trial_index",
            name=constraint_name(
                "uq_eval_runs_workspace_id_pipeline_run_id_dataset_version_id_evaluator_type_eval_config_hash_trial_index"
            ),
        ),
        sa.CheckConstraint(
            "1 <= trial_index AND trial_index <= total_trials",
            name=constraint_name("ck_eval_runs_trial_index"),
        ),
        sa.CheckConstraint(
            "status IN ('PENDING', 'RUNNING', 'COMPLETED', 'ERROR')",
            name=constraint_name("ck_eval_runs_status"),
        ),
        sa.PrimaryKeyConstraint("id", name="pk_eval_runs"),
    )
    op.create_index(
        constraint_name("ix_eval_runs_workspace_id_project_id_created_at_id"),
        "eval_runs",
        ["workspace_id", "project_id", "created_at", "id"],
    )
    op.create_table(
        "eval_case_results",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("workspace_id", sa.String(36), nullable=False),
        sa.Column("eval_run_id", sa.String(36), nullable=False),
        sa.Column("case_id", sa.String(36), nullable=False),
        sa.Column("input_hash", sa.String(64), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("actual_output_artifact_id", sa.String(36), nullable=True),
        sa.Column("metric_scores_json", sa.JSON(none_as_null=True), nullable=False),
        sa.Column("actual_tools_json", sa.JSON(none_as_null=True), nullable=True),
        sa.Column("latency_ms", sa.Numeric(12, 6), nullable=True),
        sa.Column("tokens", sa.Integer(), nullable=True),
        sa.Column("cost_usd", sa.Numeric(12, 6), nullable=True),
        sa.Column("failure_reason", sa.Text(), nullable=True),
        sa.Column("evidence_json", sa.JSON(none_as_null=True), nullable=True),
        sa.Column("review_status", sa.String(16), nullable=False),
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
        sa.PrimaryKeyConstraint("id", name="pk_eval_case_results"),
    )

    op.create_table(
        "quality_gate_decisions",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("workspace_id", sa.String(36), nullable=False),
        sa.Column("pipeline_run_id", sa.String(36), nullable=False),
        sa.Column("policy_id", sa.String(36), nullable=False),
        sa.Column("eval_run_id", sa.String(36), nullable=True),
        sa.Column("baseline_eval_run_id", sa.String(36), nullable=True),
        sa.Column("verdict", sa.String(16), nullable=False),
        sa.Column("comparability", sa.String(16), nullable=False),
        sa.Column("rule_results_json", sa.JSON(none_as_null=True), nullable=False),
        sa.Column("error_classification", sa.String(80), nullable=True),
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
        sa.PrimaryKeyConstraint("id", name="pk_quality_gate_decisions"),
    )

    op.create_table(
        "gate_waivers",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("workspace_id", sa.String(36), nullable=False),
        sa.Column("decision_id", sa.String(36), nullable=False),
        sa.Column("actor_id", sa.String(36), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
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
        sa.PrimaryKeyConstraint("id", name="pk_gate_waivers"),
    )

    op.create_table(
        "deployment_environments",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("workspace_id", sa.String(36), nullable=False),
        sa.Column("project_id", sa.String(36), nullable=False),
        sa.Column("name", sa.String(80), nullable=False),
        sa.Column("locked_by_release_id", sa.String(36), nullable=True),
        sa.Column("locked_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("current_healthy_release_id", sa.String(36), nullable=True),
        sa.Column("require_manual_approval", sa.Boolean(), nullable=False),
        sa.Column("compose_project_name", sa.String(80), nullable=False),
        sa.Column("version_no", sa.Integer(), nullable=False, server_default="1"),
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
            "(locked_until IS NULL) = (locked_by_release_id IS NULL)",
            name=constraint_name("ck_deployment_environments_lock"),
        ),
        sa.PrimaryKeyConstraint("id", name="pk_deployment_environments"),
    )

    op.create_table(
        "releases",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("workspace_id", sa.String(36), nullable=False),
        sa.Column("project_id", sa.String(36), nullable=False),
        sa.Column("environment_id", sa.String(36), nullable=False),
        sa.Column("pipeline_run_id", sa.String(36), nullable=False),
        sa.Column("commit_sha", sa.String(64), nullable=False),
        sa.Column("image_tag", sa.String(255), nullable=False),
        sa.Column("image_digest", sa.String(64), nullable=False),
        sa.Column("client_run_token", sa.String(36), nullable=False),
        sa.Column("is_rollback", sa.Boolean(), nullable=False),
        sa.Column("rollback_target_release_id", sa.String(36), nullable=True),
        sa.Column("rollback_of_release_id", sa.String(36), nullable=True),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("health_check_json", sa.JSON(none_as_null=True), nullable=True),
        sa.Column("approved_by", sa.String(36), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("version_no", sa.Integer(), nullable=False, server_default="1"),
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
        sa.CheckConstraint(
            "is_rollback = (rollback_target_release_id IS NOT NULL) AND is_rollback = (rollback_of_release_id IS NOT NULL)",
            name=constraint_name("ck_releases_rollback"),
        ),
        sa.CheckConstraint(
            "status IN ('PENDING_APPROVAL', 'ACQUIRING_LOCK', 'DEPLOYING', 'VERIFYING_HEALTH', 'HEALTHY', 'DEGRADED', 'ROLLING_BACK', 'ROLLED_BACK', 'FAILED')",
            name=constraint_name("ck_releases_status"),
        ),
        sa.PrimaryKeyConstraint("id", name="pk_releases"),
    )
    op.create_index(
        constraint_name("ix_releases_workspace_id_environment_id_created_at_id"),
        "releases",
        ["workspace_id", "environment_id", "created_at", "id"],
    )
    op.create_table(
        "diagnostic_reports",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("workspace_id", sa.String(36), nullable=False),
        sa.Column("pipeline_run_id", sa.String(36), nullable=False),
        sa.Column("eval_run_id", sa.String(36), nullable=True),
        sa.Column("facts_json", sa.JSON(none_as_null=True), nullable=False),
        sa.Column("hypotheses_json", sa.JSON(none_as_null=True), nullable=False),
        sa.Column("root_cause_category", sa.String(80), nullable=True),
        sa.Column("confidence", sa.Numeric(12, 6), nullable=True),
        sa.Column("recommended_fixes_json", sa.JSON(none_as_null=True), nullable=False),
        sa.Column("suggested_cases_json", sa.JSON(none_as_null=True), nullable=False),
        sa.Column(
            "feedback_status", sa.String(16), nullable=False, server_default="UNRATED"
        ),
        sa.Column("feedback_note", sa.Text(), nullable=True),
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
        sa.CheckConstraint(
            "confidence BETWEEN 0 AND 1",
            name=constraint_name("ck_diagnostic_reports_confidence"),
        ),
        sa.CheckConstraint(
            "feedback_status IN ('UNRATED', 'HELPFUL', 'UNHELPFUL')",
            name=constraint_name("ck_diagnostic_reports_feedback_status"),
        ),
        sa.PrimaryKeyConstraint("id", name="pk_diagnostic_reports"),
    )
    op.create_index(
        constraint_name(
            "ix_diagnostic_reports_workspace_id_pipeline_run_id_created_at_id"
        ),
        "diagnostic_reports",
        ["workspace_id", "pipeline_run_id", "created_at", "id"],
    )
    with op.batch_alter_table("projects") as batch:
        batch.create_foreign_key(
            "fk_projects_baseline_eval_run_id",
            "eval_runs",
            ["workspace_id", "baseline_eval_run_id"],
            ["workspace_id", "id"],
        )
    with op.batch_alter_table("pipeline_runs") as batch:
        batch.create_foreign_key(
            "fk_pipeline_runs_baseline_eval_run_id",
            "eval_runs",
            ["workspace_id", "baseline_eval_run_id"],
            ["workspace_id", "id"],
        )
    with op.batch_alter_table("stage_executions") as batch:
        batch.create_foreign_key(
            "fk_stage_executions_log_artifact_id",
            "artifacts",
            ["workspace_id", "log_artifact_id"],
            ["workspace_id", "id"],
        )
    with op.batch_alter_table("deployment_environments") as batch:
        batch.create_foreign_key(
            "fk_deployment_environments_locked_by_release_id",
            "releases",
            ["workspace_id", "locked_by_release_id"],
            ["workspace_id", "id"],
        )
    with op.batch_alter_table("deployment_environments") as batch:
        batch.create_foreign_key(
            "fk_deployment_environments_current_healthy_release_id",
            "releases",
            ["workspace_id", "current_healthy_release_id"],
            ["workspace_id", "id"],
        )


def downgrade():
    with op.batch_alter_table("projects") as batch:
        batch.drop_constraint("fk_projects_baseline_eval_run_id", type_="foreignkey")
    with op.batch_alter_table("pipeline_runs") as batch:
        batch.drop_constraint(
            "fk_pipeline_runs_baseline_eval_run_id", type_="foreignkey"
        )
    with op.batch_alter_table("stage_executions") as batch:
        batch.drop_constraint("fk_stage_executions_log_artifact_id", type_="foreignkey")
    with op.batch_alter_table("deployment_environments") as batch:
        batch.drop_constraint(
            "fk_deployment_environments_locked_by_release_id", type_="foreignkey"
        )
    with op.batch_alter_table("deployment_environments") as batch:
        batch.drop_constraint(
            "fk_deployment_environments_current_healthy_release_id", type_="foreignkey"
        )
    op.drop_table("diagnostic_reports")
    op.drop_table("releases")
    op.drop_table("deployment_environments")
    op.drop_table("gate_waivers")
    op.drop_table("quality_gate_decisions")
    op.drop_table("eval_case_results")
    op.drop_table("eval_runs")
    op.drop_table("eval_cases")
    op.drop_table("eval_dataset_versions")
    op.drop_table("eval_datasets")
    op.drop_table("artifacts")
    op.drop_table("stage_executions")
    op.drop_table("pipeline_runs")
    op.drop_table("quality_gate_policies")
    op.drop_table("pipeline_blueprints")
    op.drop_table("projects")
    op.drop_table("idempotency_records")
    op.drop_table("audit_entries")
    op.drop_table("credentials")
    op.drop_table("workspace_memberships")
    op.drop_table("users")
    op.drop_table("workspaces")
