from datetime import datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column
from .base import Base, OwnedRow, Row, UTCDateTime, utcnow, constraint_name


class Workspace(Row, Base):
    __tablename__ = "workspaces"
    __table_args__ = (
        sa.UniqueConstraint("slug", name=constraint_name("uq_workspaces_slug")),
    )
    slug: Mapped[str] = mapped_column(sa.String(80), nullable=False)
    name: Mapped[str] = mapped_column(sa.String(160), nullable=False)
    jenkins_settings_json: Mapped[Any] = mapped_column(
        sa.JSON(none_as_null=True), nullable=False, default=dict
    )
    model_settings_json: Mapped[Any] = mapped_column(
        sa.JSON(none_as_null=True), nullable=False, default=dict
    )
    observability_settings_json: Mapped[dict[str, Any] | None] = mapped_column(
        sa.JSON(none_as_null=True), nullable=True
    )
    git_settings_json: Mapped[dict[str, Any] | None] = mapped_column(
        sa.JSON(none_as_null=True), nullable=True
    )


class User(OwnedRow, Base):
    __tablename__ = "users"
    __table_args__ = (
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
    )
    subject: Mapped[str] = mapped_column(sa.String(200), nullable=False)
    display_name: Mapped[str] = mapped_column(sa.String(160), nullable=False)
    password_hash: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    identity_provider: Mapped[str] = mapped_column(sa.String(40), nullable=False)
    enabled: Mapped[bool] = mapped_column(sa.Boolean(), nullable=False)


class WorkspaceMembership(OwnedRow, Base):
    __tablename__ = "workspace_memberships"
    __table_args__ = (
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
    )
    user_id: Mapped[str] = mapped_column(sa.String(36), nullable=False)
    role: Mapped[str] = mapped_column(sa.String(20), nullable=False)


class Credential(OwnedRow, Base):
    __tablename__ = "credentials"
    __table_args__ = (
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
    )
    name: Mapped[str] = mapped_column(sa.String(160), nullable=False)
    kind: Mapped[str] = mapped_column(sa.String(40), nullable=False)
    ciphertext: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    key_version: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utcnow, onupdate=utcnow
    )


class AuditEntry(OwnedRow, Base):
    __tablename__ = "audit_entries"
    __table_args__ = (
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
        sa.Index(
            constraint_name("ix_audit_entries_workspace_id_created_at_id"),
            "workspace_id",
            "created_at",
            "id",
        ),
        sa.Index(
            constraint_name("ix_audit_entries_workspace_id_correlation_id"),
            "workspace_id",
            "correlation_id",
        ),
    )
    actor_id: Mapped[str] = mapped_column(sa.String(36), nullable=False)
    operation: Mapped[str] = mapped_column(sa.String(100), nullable=False)
    resource_type: Mapped[str] = mapped_column(sa.String(80), nullable=False)
    resource_id: Mapped[str | None] = mapped_column(sa.String(36), nullable=True)
    correlation_id: Mapped[str] = mapped_column(sa.String(36), nullable=False)
    details_json: Mapped[Any] = mapped_column(
        sa.JSON(none_as_null=True), nullable=False
    )


class IdempotencyRecord(OwnedRow, Base):
    __tablename__ = "idempotency_records"
    __table_args__ = (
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
    )
    operation: Mapped[str] = mapped_column(sa.String(100), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(sa.String(128), nullable=False)
    request_hash: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    resource_id: Mapped[str] = mapped_column(sa.String(36), nullable=False)
    response_status: Mapped[int] = mapped_column(sa.Integer(), nullable=False)
    response_json: Mapped[Any] = mapped_column(
        sa.JSON(none_as_null=True), nullable=False
    )


class AgentApiToken(OwnedRow, Base):
    """Workspace-scoped, revocable machine token restricted to the Scoped Operation Catalog (/mcp)."""

    __tablename__ = "agent_api_tokens"
    __table_args__ = (
        sa.UniqueConstraint(
            "workspace_id",
            "id",
            name=constraint_name("uq_agent_api_tokens_workspace_id_id"),
        ),
        sa.UniqueConstraint(
            "token_hash",
            name=constraint_name("uq_agent_api_tokens_token_hash"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=constraint_name("fk_agent_api_tokens_workspace_id"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "created_by_user_id"],
            ["users.workspace_id", "users.id"],
            name=constraint_name("fk_agent_api_tokens_created_by_user_id"),
        ),
        sa.CheckConstraint(
            "role IN ('viewer', 'operator')",
            name=constraint_name("ck_agent_api_tokens_role"),
        ),
        sa.Index(
            constraint_name("ix_agent_api_tokens_workspace_id_created_at_id"),
            "workspace_id",
            "created_at",
            "id",
        ),
    )
    created_by_user_id: Mapped[str] = mapped_column(sa.String(36), nullable=False)
    name: Mapped[str] = mapped_column(sa.String(120), nullable=False)
    role: Mapped[str] = mapped_column(sa.String(20), nullable=False)
    token_prefix: Mapped[str] = mapped_column(sa.String(20), nullable=False)
    token_hash: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    last_used_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
