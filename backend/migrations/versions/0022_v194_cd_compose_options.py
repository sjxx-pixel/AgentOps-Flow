"""Add per-environment compose_options_json for service selection, profiles, and image overrides (v1.9.4)."""

import sqlalchemy as sa
from alembic import op

revision = "0022"
down_revision = "0021"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("deployment_environments") as batch:
        batch.add_column(
            sa.Column(
                "compose_options_json",
                sa.JSON(none_as_null=True),
                nullable=True,
            )
        )


def downgrade() -> None:
    with op.batch_alter_table("deployment_environments") as batch:
        batch.drop_column("compose_options_json")
