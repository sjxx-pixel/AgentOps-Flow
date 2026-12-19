"""Add nullable directory_identity_json to local_project_bindings for cross-root ownership checks."""

import sqlalchemy as sa
from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("local_project_bindings", recreate="never") as batch:
        batch.add_column(
            sa.Column("directory_identity_json", sa.JSON(), nullable=True)
        )


def downgrade() -> None:
    with op.batch_alter_table("local_project_bindings", recreate="never") as batch:
        batch.drop_column("directory_identity_json")
