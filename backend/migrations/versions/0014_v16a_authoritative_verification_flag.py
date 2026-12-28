"""Add explicit requires_authoritative_verification flag on eval_cases."""

import sqlalchemy as sa
from alembic import op

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("eval_cases") as batch_op:
        batch_op.add_column(
            sa.Column(
                "requires_authoritative_verification",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            )
        )


def downgrade() -> None:
    with op.batch_alter_table("eval_cases") as batch_op:
        batch_op.drop_column("requires_authoritative_verification")
