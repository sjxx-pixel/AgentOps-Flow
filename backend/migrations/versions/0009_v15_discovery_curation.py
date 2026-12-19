"""Add discovery_curation_json to authorized_roots for persisted discovery exclusions and grouping."""

import sqlalchemy as sa
from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("authorized_roots", recreate="never") as batch:
        batch.add_column(
            sa.Column(
                "discovery_curation_json",
                sa.JSON(none_as_null=True),
                nullable=True,
            )
        )


def downgrade() -> None:
    with op.batch_alter_table("authorized_roots", recreate="never") as batch:
        batch.drop_column("discovery_curation_json")
