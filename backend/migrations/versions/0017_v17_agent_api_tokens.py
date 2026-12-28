"""Add workspace-scoped revocable agent_api_tokens table for MCP Server access (v1.7)."""

import sqlalchemy as sa
from alembic import op

from app.models.base import UTCDateTime, constraint_name

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "agent_api_tokens",
        sa.Column("id", sa.String(36), nullable=False),
        sa.Column("workspace_id", sa.String(36), nullable=False),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("created_by_user_id", sa.String(36), nullable=False),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("role", sa.String(20), nullable=False),
        sa.Column("token_prefix", sa.String(20), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False),
        sa.Column("expires_at", UTCDateTime(), nullable=True),
        sa.Column("last_used_at", UTCDateTime(), nullable=True),
        sa.Column("revoked_at", UTCDateTime(), nullable=True),
        sa.PrimaryKeyConstraint("id", name=constraint_name("pk_agent_api_tokens")),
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
    )
    op.create_index(
        constraint_name("ix_agent_api_tokens_workspace_id_created_at_id"),
        "agent_api_tokens",
        ["workspace_id", "created_at", "id"],
    )


def downgrade() -> None:
    op.drop_index(
        constraint_name("ix_agent_api_tokens_workspace_id_created_at_id"),
        table_name="agent_api_tokens",
    )
    op.drop_table("agent_api_tokens")
