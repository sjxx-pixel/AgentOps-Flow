"""Add allow_skipped_eval option to quality_gate_policies for toggleable AI evaluation."""

import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("quality_gate_policies") as batch:
        batch.add_column(
            sa.Column(
                "allow_skipped_eval",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            )
        )


def downgrade() -> None:
    with op.batch_alter_table("quality_gate_policies") as batch:
        batch.drop_column("allow_skipped_eval")
