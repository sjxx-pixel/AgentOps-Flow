"""Allow IO_CONTRACT kind on project_context_notes."""

import sqlalchemy as sa
from alembic import op

from app.models.base import constraint_name

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None

_LEGACY_KINDS = "'SPEC', 'RULE', 'LESSON', 'CONSTRAINT', 'TOOL_CONTRACT', 'STATE_MACHINE'"
_CK_NAME = constraint_name("ck_project_context_notes_kind")


def upgrade() -> None:
    with op.batch_alter_table("project_context_notes") as batch:
        batch.drop_constraint(_CK_NAME, type_="check")
        batch.create_check_constraint(
            _CK_NAME,
            f"kind IN ({_LEGACY_KINDS}, 'IO_CONTRACT')",
        )


def downgrade() -> None:
    query = "SELECT 1 FROM project_context_notes WHERE kind = 'IO_CONTRACT' LIMIT 1"
    message = "Cannot downgrade migration 0015 while IO_CONTRACT project context notes exist"
    if op.get_context().as_sql:
        if op.get_context().dialect.name == "postgresql":
            op.execute(
                f"DO $$ BEGIN IF EXISTS ({query}) THEN RAISE EXCEPTION '{message}'; END IF; END $$"
            )
    elif op.get_bind().scalar(sa.text(query)):
        raise RuntimeError(message)
    with op.batch_alter_table("project_context_notes") as batch:
        batch.drop_constraint(_CK_NAME, type_="check")
        batch.create_check_constraint(_CK_NAME, f"kind IN ({_LEGACY_KINDS})")
