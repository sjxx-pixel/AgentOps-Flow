"""Add knowledge_sources, knowledge_snapshots, knowledge_snapshot_items, and EvalRun Cache Key v2 knowledge refs (v1.6-A)."""

import sqlalchemy as sa
from alembic import op

from app.models.base import constraint_name

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "knowledge_sources",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("workspace_id", sa.String(36), nullable=False),
        sa.Column("version_no", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("project_id", sa.String(36), nullable=True),
        sa.Column("name", sa.String(160), nullable=False),
        sa.Column("connector_kind", sa.String(24), nullable=False),
        sa.Column("authority_tier", sa.String(8), nullable=False),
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
        sa.Column("credential_id", sa.String(36), nullable=True),
        sa.Column("config_json", sa.JSON(), nullable=False),
        sa.Column("enabled_capabilities_json", sa.JSON(), nullable=False),
        sa.Column("read_budget_json", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="ACTIVE"),
        sa.UniqueConstraint(
            "workspace_id",
            "id",
            name=constraint_name("uq_knowledge_sources_workspace_id_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=constraint_name("fk_knowledge_sources_workspace_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "project_id"],
            ["projects.workspace_id", "projects.id"],
            name=constraint_name("fk_knowledge_sources_project_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "credential_id"],
            ["credentials.workspace_id", "credentials.id"],
            name=constraint_name("fk_knowledge_sources_credential_id"),
        ),
        sa.CheckConstraint(
            "version_no >= 1", name=constraint_name("ck_knowledge_sources_version_no")
        ),
        sa.CheckConstraint(
            "connector_kind IN ('LOCAL_FILE', 'HTTP_API', 'MYSQL_VIEW', 'MILVUS_REST')",
            name=constraint_name("ck_knowledge_sources_connector_kind"),
        ),
        sa.CheckConstraint(
            "authority_tier IN ('T1', 'T2', 'T3', 'T4', 'T5')",
            name=constraint_name("ck_knowledge_sources_authority_tier"),
        ),
        sa.CheckConstraint(
            "sensitivity_level IN ('PUBLIC', 'INTERNAL', 'RESTRICTED')",
            name=constraint_name("ck_knowledge_sources_sensitivity_level"),
        ),
        sa.CheckConstraint(
            "status IN ('ACTIVE', 'DISABLED')",
            name=constraint_name("ck_knowledge_sources_status"),
        ),
        sa.CheckConstraint(
            "connector_kind <> 'LOCAL_FILE' OR credential_id IS NULL",
            name=constraint_name("ck_knowledge_sources_local_no_cred"),
        ),
    )
    op.create_index(
        constraint_name("uq_knowledge_sources_ws_shared_name"),
        "knowledge_sources",
        ["workspace_id", "name"],
        unique=True,
        sqlite_where=sa.text("project_id IS NULL"),
        postgresql_where=sa.text("project_id IS NULL"),
    )
    op.create_index(
        constraint_name("uq_knowledge_sources_ws_project_name"),
        "knowledge_sources",
        ["workspace_id", "project_id", "name"],
        unique=True,
        sqlite_where=sa.text("project_id IS NOT NULL"),
        postgresql_where=sa.text("project_id IS NOT NULL"),
    )
    op.create_index(
        constraint_name("ix_knowledge_sources_ws_project"),
        "knowledge_sources",
        ["workspace_id", "project_id"],
    )

    op.create_table(
        "knowledge_snapshots",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("workspace_id", sa.String(36), nullable=False),
        sa.Column("source_id", sa.String(36), nullable=False),
        sa.Column("project_id", sa.String(36), nullable=True),
        sa.Column("connector_kind", sa.String(24), nullable=False),
        sa.Column("authority_tier", sa.String(8), nullable=False),
        sa.Column("sensitivity_level", sa.String(16), nullable=False),
        sa.Column("allow_external_llm", sa.Boolean(), nullable=False),
        sa.Column("version_strength", sa.String(24), nullable=False),
        sa.Column("coverage_status", sa.String(16), nullable=False),
        sa.Column("observed_total_items", sa.Integer(), nullable=True),
        sa.Column("captured_item_count", sa.Integer(), nullable=False),
        sa.Column("captured_bytes", sa.Integer(), nullable=False),
        sa.Column(
            "truncated", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
        sa.Column("source_version_label", sa.String(255), nullable=True),
        sa.Column("retrieval_config_json", sa.JSON(), nullable=False),
        sa.Column("retrieval_config_sha256", sa.String(64), nullable=False),
        sa.Column("content_sha256", sa.String(64), nullable=False),
        sa.Column("limitation_badges_json", sa.JSON(), nullable=False),
        sa.Column("provenance_json", sa.JSON(), nullable=False),
        sa.UniqueConstraint(
            "workspace_id",
            "id",
            name=constraint_name("uq_knowledge_snapshots_workspace_id_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=constraint_name("fk_knowledge_snapshots_workspace_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "source_id"],
            ["knowledge_sources.workspace_id", "knowledge_sources.id"],
            name=constraint_name("fk_knowledge_snapshots_source_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "project_id"],
            ["projects.workspace_id", "projects.id"],
            name=constraint_name("fk_knowledge_snapshots_project_id"),
        ),
        sa.CheckConstraint(
            "connector_kind IN ('LOCAL_FILE', 'HTTP_API', 'MYSQL_VIEW', 'MILVUS_REST')",
            name=constraint_name("ck_knowledge_snapshots_connector_kind"),
        ),
        sa.CheckConstraint(
            "authority_tier IN ('T1', 'T2', 'T3', 'T4', 'T5')",
            name=constraint_name("ck_knowledge_snapshots_authority_tier"),
        ),
        sa.CheckConstraint(
            "sensitivity_level IN ('PUBLIC', 'INTERNAL', 'RESTRICTED')",
            name=constraint_name("ck_knowledge_snapshots_sensitivity_level"),
        ),
        sa.CheckConstraint(
            "version_strength IN ('IMMUTABLE', 'CONSISTENT_SNAPSHOT', 'OBSERVED_HASH', 'WEAK', 'UNKNOWN')",
            name=constraint_name("ck_knowledge_snapshots_version_strength"),
        ),
        sa.CheckConstraint(
            "coverage_status IN ('COMPLETE', 'SAMPLED', 'UNKNOWN')",
            name=constraint_name("ck_knowledge_snapshots_coverage_status"),
        ),
        sa.CheckConstraint(
            "captured_item_count >= 0",
            name=constraint_name("ck_knowledge_snapshots_captured_item_count"),
        ),
        sa.CheckConstraint(
            "captured_bytes >= 0",
            name=constraint_name("ck_knowledge_snapshots_captured_bytes"),
        ),
        sa.CheckConstraint(
            "observed_total_items IS NULL OR observed_total_items >= 0",
            name=constraint_name("ck_knowledge_snapshots_observed_total_items"),
        ),
    )
    op.create_index(
        constraint_name("ix_knowledge_snapshots_ws_source_created"),
        "knowledge_snapshots",
        ["workspace_id", "source_id", "created_at", "id"],
    )
    op.create_index(
        constraint_name("ix_knowledge_snapshots_ws_project"),
        "knowledge_snapshots",
        ["workspace_id", "project_id"],
    )

    op.create_table(
        "knowledge_snapshot_items",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("workspace_id", sa.String(36), nullable=False),
        sa.Column("snapshot_id", sa.String(36), nullable=False),
        sa.Column("item_index", sa.Integer(), nullable=False),
        sa.Column("external_id", sa.String(255), nullable=False),
        sa.Column("title", sa.String(255), nullable=True),
        sa.Column("locator", sa.String(512), nullable=False),
        sa.Column("content_text", sa.Text(), nullable=False),
        sa.Column("content_sha256", sa.String(64), nullable=False),
        sa.Column("byte_size", sa.Integer(), nullable=False),
        sa.Column("metadata_json", sa.JSON(), nullable=False),
        sa.UniqueConstraint(
            "workspace_id",
            "id",
            name=constraint_name("uq_knowledge_snapshot_items_workspace_id_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=constraint_name("fk_knowledge_snapshot_items_workspace_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "snapshot_id"],
            ["knowledge_snapshots.workspace_id", "knowledge_snapshots.id"],
            name=constraint_name("fk_knowledge_snapshot_items_snapshot_id"),
        ),
        sa.UniqueConstraint(
            "workspace_id",
            "snapshot_id",
            "item_index",
            name=constraint_name("uq_knowledge_snapshot_items_ws_snap_idx"),
        ),
        sa.CheckConstraint(
            "item_index >= 0",
            name=constraint_name("ck_knowledge_snapshot_items_item_index"),
        ),
        sa.CheckConstraint(
            "byte_size >= 0",
            name=constraint_name("ck_knowledge_snapshot_items_byte_size"),
        ),
    )
    op.create_index(
        constraint_name("ix_knowledge_snapshot_items_ws_snap_ext"),
        "knowledge_snapshot_items",
        ["workspace_id", "snapshot_id", "external_id"],
    )

    with op.batch_alter_table("eval_runs", recreate="auto") as batch:
        batch.add_column(
            sa.Column("reference_knowledge_snapshot_id", sa.String(36), nullable=True)
        )
        batch.add_column(
            sa.Column("runtime_knowledge_snapshot_id", sa.String(36), nullable=True)
        )
        batch.add_column(
            sa.Column("retrieval_config_sha256", sa.String(64), nullable=True)
        )
        batch.create_foreign_key(
            constraint_name("fk_eval_runs_ref_knowledge_snapshot_id"),
            "knowledge_snapshots",
            ["workspace_id", "reference_knowledge_snapshot_id"],
            ["workspace_id", "id"],
        )
        batch.create_foreign_key(
            constraint_name("fk_eval_runs_rt_knowledge_snapshot_id"),
            "knowledge_snapshots",
            ["workspace_id", "runtime_knowledge_snapshot_id"],
            ["workspace_id", "id"],
        )


def downgrade() -> None:
    with op.batch_alter_table("eval_runs", recreate="auto") as batch:
        batch.drop_constraint(
            constraint_name("fk_eval_runs_rt_knowledge_snapshot_id"), type_="foreignkey"
        )
        batch.drop_constraint(
            constraint_name("fk_eval_runs_ref_knowledge_snapshot_id"), type_="foreignkey"
        )
        batch.drop_column("retrieval_config_sha256")
        batch.drop_column("runtime_knowledge_snapshot_id")
        batch.drop_column("reference_knowledge_snapshot_id")

    op.drop_index(
        constraint_name("ix_knowledge_snapshot_items_ws_snap_ext"),
        table_name="knowledge_snapshot_items",
    )
    op.drop_table("knowledge_snapshot_items")

    op.drop_index(
        constraint_name("ix_knowledge_snapshots_ws_project"),
        table_name="knowledge_snapshots",
    )
    op.drop_index(
        constraint_name("ix_knowledge_snapshots_ws_source_created"),
        table_name="knowledge_snapshots",
    )
    op.drop_table("knowledge_snapshots")

    op.drop_index(
        constraint_name("ix_knowledge_sources_ws_project"),
        table_name="knowledge_sources",
    )
    op.drop_index(
        constraint_name("uq_knowledge_sources_ws_project_name"),
        table_name="knowledge_sources",
    )
    op.drop_index(
        constraint_name("uq_knowledge_sources_ws_shared_name"),
        table_name="knowledge_sources",
    )
    op.drop_table("knowledge_sources")
