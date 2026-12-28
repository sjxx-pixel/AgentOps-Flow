"""Add evaluation_mode and frozen case_verification_spec_json to eval_cases (P11-C Slice 2)."""

import sqlalchemy as sa
from alembic import op

from app.models.base import constraint_name

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None

_CK_MODE = constraint_name("ck_eval_cases_evaluation_mode")


def upgrade() -> None:
    with op.batch_alter_table("eval_cases") as batch:
        batch.add_column(sa.Column("evaluation_mode", sa.String(32), nullable=True))
        batch.add_column(
            sa.Column("case_verification_spec_json", sa.JSON(none_as_null=True), nullable=True)
        )
        batch.create_check_constraint(
            _CK_MODE,
            "evaluation_mode IS NULL OR evaluation_mode IN "
            "('DETERMINISTIC_COMPONENT', 'HYBRID', 'SEMANTIC_OR_HUMAN')",
        )


def downgrade() -> None:
    with op.batch_alter_table("eval_cases") as batch:
        batch.drop_constraint(_CK_MODE, type_="check")
        batch.drop_column("case_verification_spec_json")
        batch.drop_column("evaluation_mode")
