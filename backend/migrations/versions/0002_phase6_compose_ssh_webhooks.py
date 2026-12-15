"""Phase 6 v1.1 multi-container Compose, configurable probes, encrypted env bundles, remote SSH targets, and Webhooks."""

import hashlib
import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def constraint_name(name: str) -> str:
    if len(name) <= 63:
        return name
    return name[:54] + "_" + hashlib.sha256(name.encode()).hexdigest()[:8]


def upgrade():
    with op.batch_alter_table("deployment_environments") as batch:
        batch.add_column(
            sa.Column(
                "deploy_mode",
                sa.String(24),
                nullable=False,
                server_default="MANAGED_IMAGE",
            )
        )
        batch.add_column(
            sa.Column(
                "target_type",
                sa.String(24),
                nullable=False,
                server_default="LOCAL_COMPOSE",
            )
        )
        batch.add_column(
            sa.Column(
                "compose_file",
                sa.String(255),
                nullable=False,
                server_default="docker-compose.yml",
            )
        )
        batch.add_column(sa.Column("entry_service", sa.String(120), nullable=True))
        batch.add_column(
            sa.Column(
                "container_port",
                sa.Integer(),
                nullable=False,
                server_default="8080",
            )
        )
        batch.add_column(
            sa.Column(
                "probe_mode",
                sa.String(16),
                nullable=False,
                server_default="HTTP",
            )
        )
        batch.add_column(
            sa.Column(
                "health_path",
                sa.String(255),
                nullable=False,
                server_default="/health",
            )
        )
        batch.add_column(sa.Column("ready_path", sa.String(255), nullable=True))
        batch.add_column(sa.Column("env_credential_id", sa.String(36), nullable=True))
        batch.add_column(
            sa.Column(
                "allowed_bind_prefixes_json",
                sa.JSON(none_as_null=True),
                nullable=False,
                server_default="[]",
            )
        )
        batch.add_column(sa.Column("ssh_host", sa.String(255), nullable=True))
        batch.add_column(
            sa.Column(
                "ssh_port",
                sa.Integer(),
                nullable=False,
                server_default="22",
            )
        )
        batch.add_column(sa.Column("ssh_user", sa.String(120), nullable=True))
        batch.add_column(sa.Column("ssh_credential_id", sa.String(36), nullable=True))
        batch.add_column(sa.Column("ssh_known_hosts", sa.Text(), nullable=True))
        batch.add_column(sa.Column("remote_deploy_dir", sa.String(512), nullable=True))
        batch.create_foreign_key(
            constraint_name("fk_deployment_environments_env_credential_id"),
            "credentials",
            ["workspace_id", "env_credential_id"],
            ["workspace_id", "id"],
        )
        batch.create_foreign_key(
            constraint_name("fk_deployment_environments_ssh_credential_id"),
            "credentials",
            ["workspace_id", "ssh_credential_id"],
            ["workspace_id", "id"],
        )
        batch.create_check_constraint(
            constraint_name("ck_deployment_environments_deploy_mode"),
            "deploy_mode IN ('MANAGED_IMAGE', 'REPO_COMPOSE')",
        )
        batch.create_check_constraint(
            constraint_name("ck_deployment_environments_target_type"),
            "target_type IN ('LOCAL_COMPOSE', 'REMOTE_SSH_COMPOSE')",
        )
        batch.create_check_constraint(
            constraint_name("ck_deployment_environments_probe_mode"),
            "probe_mode IN ('HTTP', 'TCP')",
        )
        batch.create_check_constraint(
            constraint_name("ck_deployment_environments_container_port"),
            "container_port BETWEEN 1 AND 65535",
        )
        batch.create_check_constraint(
            constraint_name("ck_deployment_environments_ssh_port"),
            "ssh_port BETWEEN 1 AND 65535",
        )
    op.execute(
        "UPDATE deployment_environments SET ready_path = '/ready' "
        "WHERE deploy_mode = 'MANAGED_IMAGE' AND ready_path IS NULL"
    )

    with op.batch_alter_table("projects") as batch:
        batch.add_column(sa.Column("webhook_credential_id", sa.String(36), nullable=True))
        batch.add_column(sa.Column("webhook_branch_filter", sa.String(255), nullable=True))
        batch.add_column(sa.Column("webhook_blueprint_id", sa.String(36), nullable=True))
        batch.add_column(
            sa.Column("auto_deploy_environment_id", sa.String(36), nullable=True)
        )
        batch.create_foreign_key(
            constraint_name("fk_projects_webhook_credential_id"),
            "credentials",
            ["workspace_id", "webhook_credential_id"],
            ["workspace_id", "id"],
        )
        batch.create_foreign_key(
            constraint_name("fk_projects_webhook_blueprint_id"),
            "pipeline_blueprints",
            ["workspace_id", "webhook_blueprint_id"],
            ["workspace_id", "id"],
        )
        batch.create_foreign_key(
            constraint_name("fk_projects_auto_deploy_environment_id"),
            "deployment_environments",
            ["workspace_id", "auto_deploy_environment_id"],
            ["workspace_id", "id"],
        )


def downgrade():
    with op.batch_alter_table("projects") as batch:
        batch.drop_constraint(
            constraint_name("fk_projects_auto_deploy_environment_id"),
            type_="foreignkey",
        )
        batch.drop_constraint(
            constraint_name("fk_projects_webhook_blueprint_id"), type_="foreignkey"
        )
        batch.drop_constraint(
            constraint_name("fk_projects_webhook_credential_id"), type_="foreignkey"
        )
        batch.drop_column("auto_deploy_environment_id")
        batch.drop_column("webhook_blueprint_id")
        batch.drop_column("webhook_branch_filter")
        batch.drop_column("webhook_credential_id")

    with op.batch_alter_table("deployment_environments") as batch:
        batch.drop_constraint(
            constraint_name("ck_deployment_environments_ssh_port"), type_="check"
        )
        batch.drop_constraint(
            constraint_name("ck_deployment_environments_container_port"), type_="check"
        )
        batch.drop_constraint(
            constraint_name("ck_deployment_environments_probe_mode"), type_="check"
        )
        batch.drop_constraint(
            constraint_name("ck_deployment_environments_target_type"), type_="check"
        )
        batch.drop_constraint(
            constraint_name("ck_deployment_environments_deploy_mode"), type_="check"
        )
        batch.drop_constraint(
            constraint_name("fk_deployment_environments_ssh_credential_id"),
            type_="foreignkey",
        )
        batch.drop_constraint(
            constraint_name("fk_deployment_environments_env_credential_id"),
            type_="foreignkey",
        )
        batch.drop_column("remote_deploy_dir")
        batch.drop_column("ssh_known_hosts")
        batch.drop_column("ssh_credential_id")
        batch.drop_column("ssh_user")
        batch.drop_column("ssh_port")
        batch.drop_column("ssh_host")
        batch.drop_column("allowed_bind_prefixes_json")
        batch.drop_column("env_credential_id")
        batch.drop_column("ready_path")
        batch.drop_column("health_path")
        batch.drop_column("probe_mode")
        batch.drop_column("container_port")
        batch.drop_column("entry_service")
        batch.drop_column("compose_file")
        batch.drop_column("target_type")
        batch.drop_column("deploy_mode")
