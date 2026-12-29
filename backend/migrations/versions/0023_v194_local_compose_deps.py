"""Add per-binding compose_deps_config_json and COMPOSE_DEPS host command type (v1.9.4)."""

import sqlalchemy as sa
from alembic import op

from app.models.base import constraint_name

revision = "0023"
down_revision = "0022"
branch_labels = None
depends_on = None

_PREV_HOST_COMMANDS = "'DISCOVER', 'START', 'STOP', 'OBSERVE', 'SNAPSHOT', 'DATA_PACKAGE'"
_NEW_HOST_COMMANDS = "'DISCOVER', 'START', 'STOP', 'OBSERVE', 'SNAPSHOT', 'DATA_PACKAGE', 'COMPOSE_DEPS'"
_CK_HOST_COMMANDS = constraint_name("ck_development_host_commands_command_type")


def upgrade() -> None:
    with op.batch_alter_table("local_project_bindings", recreate="never") as batch:
        batch.add_column(
            sa.Column(
                "compose_deps_config_json",
                sa.JSON(none_as_null=True),
                nullable=True,
            )
        )

    with op.batch_alter_table("development_host_commands") as batch:
        batch.drop_constraint(_CK_HOST_COMMANDS, type_="check")
        batch.create_check_constraint(
            _CK_HOST_COMMANDS,
            f"command_type IN ({_NEW_HOST_COMMANDS})",
        )


def downgrade() -> None:
    with op.batch_alter_table("development_host_commands") as batch:
        batch.drop_constraint(_CK_HOST_COMMANDS, type_="check")
        batch.create_check_constraint(
            _CK_HOST_COMMANDS,
            f"command_type IN ({_PREV_HOST_COMMANDS})",
        )

    with op.batch_alter_table("local_project_bindings", recreate="never") as batch:
        batch.drop_column("compose_deps_config_json")
