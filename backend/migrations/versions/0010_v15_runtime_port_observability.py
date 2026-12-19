"""Add target_port and observed_port to development_runtimes for port conflict closure."""

import sqlalchemy as sa
from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("development_runtimes", recreate="never") as batch:
        batch.add_column(sa.Column("target_port", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("observed_port", sa.Integer(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("development_runtimes", recreate="never") as batch:
        batch.drop_column("observed_port")
        batch.drop_column("target_port")
