"""Add LOCAL_SDK origin on eval_runs and LOCAL_SDK trigger_type on pipeline_runs."""

import sqlalchemy as sa
from alembic import op

from app.models.base import constraint_name

revision = "0024"
down_revision = "0023"
branch_labels = None
depends_on = None

_PREV_ORIGINS = "'LEGACY', 'MANUAL_IMPORT', 'REPOSITORY_RUNNER', 'PLATFORM_RUNNER', 'CACHE'"
_NEW_ORIGINS = "'LEGACY', 'MANUAL_IMPORT', 'LOCAL_SDK', 'REPOSITORY_RUNNER', 'PLATFORM_RUNNER', 'CACHE'"
_CK_EVAL_ORIGIN = constraint_name("ck_eval_runs_origin")

_PREV_TRIGGERS = "'MANUAL', 'SCHEDULED', 'SCM_POLL', 'WEBHOOK', 'RETRY', 'REMEDIATION'"
_NEW_TRIGGERS = "'MANUAL', 'SCHEDULED', 'SCM_POLL', 'WEBHOOK', 'RETRY', 'REMEDIATION', 'LOCAL_SDK'"
_CK_RUN_TRIGGER = constraint_name("ck_pipeline_runs_trigger_type")


def upgrade() -> None:
    with op.batch_alter_table("eval_runs") as batch:
        batch.drop_constraint(_CK_EVAL_ORIGIN, type_="check")
        batch.create_check_constraint(
            _CK_EVAL_ORIGIN,
            f"origin IN ({_NEW_ORIGINS})",
        )

    with op.batch_alter_table("pipeline_runs") as batch:
        batch.drop_constraint(_CK_RUN_TRIGGER, type_="check")
        batch.create_check_constraint(
            _CK_RUN_TRIGGER,
            f"trigger_type IN ({_NEW_TRIGGERS})",
        )


def downgrade() -> None:
    op.execute(
        sa.text(
            "UPDATE eval_runs SET origin = 'MANUAL_IMPORT', trust_level = 'UNVERIFIED' "
            "WHERE origin = 'LOCAL_SDK'"
        )
    )
    op.execute(
        sa.text(
            "UPDATE pipeline_runs SET trigger_type = 'MANUAL' "
            "WHERE trigger_type = 'LOCAL_SDK'"
        )
    )

    with op.batch_alter_table("pipeline_runs") as batch:
        batch.drop_constraint(_CK_RUN_TRIGGER, type_="check")
        batch.create_check_constraint(
            _CK_RUN_TRIGGER,
            f"trigger_type IN ({_PREV_TRIGGERS})",
        )

    with op.batch_alter_table("eval_runs") as batch:
        batch.drop_constraint(_CK_EVAL_ORIGIN, type_="check")
        batch.create_check_constraint(
            _CK_EVAL_ORIGIN,
            f"origin IN ({_PREV_ORIGINS})",
        )
