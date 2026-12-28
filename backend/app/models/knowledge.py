"""Workspace-owned external read-only knowledge sources and immutable snapshots (v1.6-A)."""

from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base, OwnedRow, Versioned, constraint_name


def _owned(table: str, *, versioned: bool = False):
    yield sa.UniqueConstraint(
        "workspace_id", "id", name=constraint_name(f"uq_{table}_workspace_id_id")
    )
    yield sa.ForeignKeyConstraint(
        ["workspace_id"],
        ["workspaces.id"],
        name=constraint_name(f"fk_{table}_workspace_id"),
    )
    if versioned:
        yield sa.CheckConstraint(
            "version_no >= 1", name=constraint_name(f"ck_{table}_version_no")
        )


def _reference(table: str, column: str, target: str):
    return sa.ForeignKeyConstraint(
        ["workspace_id", column],
        [f"{target}.workspace_id", f"{target}.id"],
        name=constraint_name(f"fk_{table}_{column}"),
    )


class KnowledgeSource(Versioned, OwnedRow, Base):
    __tablename__ = "knowledge_sources"
    __table_args__ = (
        *_owned("knowledge_sources", versioned=True),
        _reference("knowledge_sources", "project_id", "projects"),
        _reference("knowledge_sources", "credential_id", "credentials"),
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
        sa.Index(
            constraint_name("uq_knowledge_sources_ws_shared_name"),
            "workspace_id",
            "name",
            unique=True,
            sqlite_where=sa.text("project_id IS NULL"),
            postgresql_where=sa.text("project_id IS NULL"),
        ),
        sa.Index(
            constraint_name("uq_knowledge_sources_ws_project_name"),
            "workspace_id",
            "project_id",
            "name",
            unique=True,
            sqlite_where=sa.text("project_id IS NOT NULL"),
            postgresql_where=sa.text("project_id IS NOT NULL"),
        ),
        sa.Index(
            constraint_name("ix_knowledge_sources_ws_project"),
            "workspace_id",
            "project_id",
        ),
    )
    project_id: Mapped[str | None] = mapped_column(sa.String(36), nullable=True)
    name: Mapped[str] = mapped_column(sa.String(160), nullable=False)
    connector_kind: Mapped[str] = mapped_column(sa.String(24), nullable=False)
    authority_tier: Mapped[str] = mapped_column(sa.String(8), nullable=False)
    sensitivity_level: Mapped[str] = mapped_column(
        sa.String(16), nullable=False, default="INTERNAL", server_default="INTERNAL"
    )
    allow_external_llm: Mapped[bool] = mapped_column(
        sa.Boolean(), nullable=False, default=False, server_default=sa.false()
    )
    credential_id: Mapped[str | None] = mapped_column(sa.String(36), nullable=True)
    config_json: Mapped[dict[str, Any]] = mapped_column(
        sa.JSON(none_as_null=True), nullable=False, default=dict
    )
    enabled_capabilities_json: Mapped[list[str]] = mapped_column(
        sa.JSON(none_as_null=True), nullable=False, default=list
    )
    read_budget_json: Mapped[dict[str, Any]] = mapped_column(
        sa.JSON(none_as_null=True), nullable=False, default=dict
    )
    status: Mapped[str] = mapped_column(
        sa.String(16), nullable=False, default="ACTIVE", server_default="ACTIVE"
    )


class KnowledgeSnapshot(OwnedRow, Base):
    __tablename__ = "knowledge_snapshots"
    __table_args__ = (
        *_owned("knowledge_snapshots", versioned=False),
        _reference("knowledge_snapshots", "source_id", "knowledge_sources"),
        _reference("knowledge_snapshots", "project_id", "projects"),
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
        sa.Index(
            constraint_name("ix_knowledge_snapshots_ws_source_created"),
            "workspace_id",
            "source_id",
            "created_at",
            "id",
        ),
        sa.Index(
            constraint_name("ix_knowledge_snapshots_ws_project"),
            "workspace_id",
            "project_id",
        ),
    )
    source_id: Mapped[str] = mapped_column(sa.String(36), nullable=False)
    project_id: Mapped[str | None] = mapped_column(sa.String(36), nullable=True)
    connector_kind: Mapped[str] = mapped_column(sa.String(24), nullable=False)
    authority_tier: Mapped[str] = mapped_column(sa.String(8), nullable=False)
    sensitivity_level: Mapped[str] = mapped_column(sa.String(16), nullable=False)
    allow_external_llm: Mapped[bool] = mapped_column(sa.Boolean(), nullable=False)
    version_strength: Mapped[str] = mapped_column(sa.String(24), nullable=False)
    coverage_status: Mapped[str] = mapped_column(sa.String(16), nullable=False)
    observed_total_items: Mapped[int | None] = mapped_column(sa.Integer(), nullable=True)
    captured_item_count: Mapped[int] = mapped_column(sa.Integer(), nullable=False)
    captured_bytes: Mapped[int] = mapped_column(sa.Integer(), nullable=False)
    truncated: Mapped[bool] = mapped_column(
        sa.Boolean(), nullable=False, default=False, server_default=sa.false()
    )
    source_version_label: Mapped[str | None] = mapped_column(
        sa.String(255), nullable=True
    )
    retrieval_config_json: Mapped[dict[str, Any]] = mapped_column(
        sa.JSON(none_as_null=True), nullable=False, default=dict
    )
    retrieval_config_sha256: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    content_sha256: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    limitation_badges_json: Mapped[list[str]] = mapped_column(
        sa.JSON(none_as_null=True), nullable=False, default=list
    )
    provenance_json: Mapped[dict[str, Any]] = mapped_column(
        sa.JSON(none_as_null=True), nullable=False, default=dict
    )


class KnowledgeSnapshotItem(OwnedRow, Base):
    __tablename__ = "knowledge_snapshot_items"
    __table_args__ = (
        *_owned("knowledge_snapshot_items", versioned=False),
        _reference("knowledge_snapshot_items", "snapshot_id", "knowledge_snapshots"),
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
        sa.Index(
            constraint_name("ix_knowledge_snapshot_items_ws_snap_ext"),
            "workspace_id",
            "snapshot_id",
            "external_id",
        ),
    )
    snapshot_id: Mapped[str] = mapped_column(sa.String(36), nullable=False)
    item_index: Mapped[int] = mapped_column(sa.Integer(), nullable=False)
    external_id: Mapped[str] = mapped_column(sa.String(255), nullable=False)
    title: Mapped[str | None] = mapped_column(sa.String(255), nullable=True)
    locator: Mapped[str] = mapped_column(sa.String(512), nullable=False)
    content_text: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    content_sha256: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    byte_size: Mapped[int] = mapped_column(sa.Integer(), nullable=False)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(
        sa.JSON(none_as_null=True), nullable=False, default=dict
    )
