"""Add v1.4-A execution authority, origin/trust separation, and release authorization snapshots."""

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None

_OLD_EVAL_UQ = "uq_eval_runs_workspace_id_pipeline_run_id_dataset_vers_fbdf1d81"
_DOWNGRADE_GUARD = (
    "Cannot downgrade migration 0004 while multiple EvalRun origins share the same "
    "(workspace_id, pipeline_run_id, dataset_version_id, evaluator_type, eval_config_hash, trial_index)"
)


def upgrade() -> None:
    with op.batch_alter_table("pipeline_runs") as batch:
        batch.add_column(sa.Column("controller_identity_sha256", sa.String(64), nullable=True))
        batch.add_column(sa.Column("automation_policy_sha256", sa.String(64), nullable=True))

    with op.batch_alter_table("eval_runs") as batch:
        batch.add_column(
            sa.Column("origin", sa.String(24), nullable=False, server_default="LEGACY")
        )
        batch.add_column(
            sa.Column(
                "trust_level", sa.String(24), nullable=False, server_default="UNVERIFIED"
            )
        )
        batch.add_column(
            sa.Column(
                "integrity_status",
                sa.String(24),
                nullable=False,
                server_default="UNKNOWN",
            )
        )
        batch.add_column(
            sa.Column(
                "integrity_reasons_json", sa.JSON(none_as_null=True), nullable=True
            )
        )
        batch.drop_constraint(_OLD_EVAL_UQ, type_="unique")
        batch.create_unique_constraint(
            "uq_eval_runs_origin_binding",
            [
                "workspace_id",
                "pipeline_run_id",
                "dataset_version_id",
                "origin",
                "evaluator_type",
                "eval_config_hash",
                "trial_index",
            ],
        )
        batch.create_check_constraint(
            "ck_eval_runs_origin",
            "origin IN ('LEGACY', 'MANUAL_IMPORT', 'REPOSITORY_RUNNER', 'PLATFORM_RUNNER', 'CACHE')",
        )
        batch.create_check_constraint(
            "ck_eval_runs_trust_level",
            "trust_level IN ('UNVERIFIED', 'SELF_REPORTED', 'OBSERVED', 'ATTESTED')",
        )
        batch.create_check_constraint(
            "ck_eval_runs_integrity_status",
            "integrity_status IN ('UNKNOWN', 'VERIFIED', 'FAILED')",
        )

    with op.batch_alter_table("deployment_environments") as batch:
        batch.add_column(
            sa.Column(
                "protection_level",
                sa.String(16),
                nullable=False,
                server_default="STANDARD",
            )
        )
        batch.add_column(
            sa.Column(
                "minimum_evidence_trust",
                sa.String(24),
                nullable=False,
                server_default="UNVERIFIED",
            )
        )
        batch.add_column(
            sa.Column(
                "require_evaluation",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            )
        )
        batch.add_column(
            sa.Column(
                "allow_skipped_gate",
                sa.Boolean(),
                nullable=False,
                server_default=sa.true(),
            )
        )
        batch.create_check_constraint(
            "ck_deployment_environments_protection_level",
            "protection_level IN ('STANDARD', 'PROTECTED')",
        )
        batch.create_check_constraint(
            "ck_deployment_environments_minimum_evidence_trust",
            "minimum_evidence_trust IN ('UNVERIFIED', 'SELF_REPORTED', 'OBSERVED', 'ATTESTED')",
        )
        batch.create_check_constraint(
            "ck_deployment_environments_eval_skip_policy",
            "NOT (require_evaluation AND allow_skipped_gate)",
        )

    # Backfill pre-existing prod/production or manual-approval environments conservatively (F23).
    if op.get_context().dialect.name == "postgresql":
        norm_name = "LOWER(BTRIM(name, E' \\t\\n\\r\\x0b\\x0c' || CHR(160) || CHR(12288)))"
    else:
        norm_name = (
            "LOWER(TRIM(name, ' ' || CHAR(9) || CHAR(10) || CHAR(11) || CHAR(12) "
            "|| CHAR(13) || CHAR(160) || CHAR(12288)))"
        )
    op.execute(
        sa.text(
            "UPDATE deployment_environments "
            "SET protection_level = 'PROTECTED', allow_skipped_gate = FALSE, require_manual_approval = TRUE "
            f"WHERE {norm_name} IN ('prod', 'production')"
        )
    )
    op.execute(
        sa.text(
            "UPDATE deployment_environments "
            "SET protection_level = 'PROTECTED', allow_skipped_gate = FALSE "
            "WHERE require_manual_approval = TRUE"
        )
    )

    # Quarantine historical OCI manifest artifacts whose storage_key diverges from content_sha256 (AC51 / F01).
    op.execute(
        sa.text(
            "UPDATE artifacts "
            "SET media_type = 'application/vnd.aof.quarantined-manifest+json' "
            "WHERE media_type IN ("
            "  'application/vnd.oci.image.manifest.v1+json', "
            "  'application/vnd.docker.distribution.manifest.v2+json'"
            ") AND storage_key != content_sha256"
        )
    )

    with op.batch_alter_table("releases") as batch:
        batch.add_column(sa.Column("deploy_mode", sa.String(24), nullable=True))
        batch.add_column(sa.Column("environment_config_sha256", sa.String(64), nullable=True))
        batch.add_column(sa.Column("authorization_snapshot_sha256", sa.String(64), nullable=True))
        batch.add_column(sa.Column("automation_policy_sha256", sa.String(64), nullable=True))
        batch.add_column(sa.Column("controller_identity_sha256", sa.String(64), nullable=True))
        batch.add_column(sa.Column("compose_content_sha256", sa.String(64), nullable=True))
        batch.add_column(sa.Column("submitted_at", sa.DateTime(timezone=True), nullable=True))
        batch.create_check_constraint(
            "ck_releases_deploy_mode",
            "deploy_mode IS NULL OR deploy_mode IN ('MANAGED_IMAGE', 'REPO_COMPOSE')",
        )

    # Historical releases leave deploy_mode NULL (unprovable pre-0004 mode cannot act as
    # a rollback predecessor without explicit reauthorization — F02).
    op.execute(
        sa.text(
            "UPDATE releases "
            "SET submitted_at = started_at "
            "WHERE started_at IS NOT NULL "
            "  AND status IN ('VERIFYING_HEALTH', 'HEALTHY', 'DEGRADED', 'ROLLING_BACK', 'ROLLED_BACK')"
        )
    )


def downgrade() -> None:
    guard_query = (
        "SELECT 1 FROM eval_runs "
        "GROUP BY workspace_id, pipeline_run_id, dataset_version_id, "
        "evaluator_type, eval_config_hash, trial_index "
        "HAVING COUNT(*) > 1 LIMIT 1"
    )
    if op.get_context().as_sql:
        op.execute(
            f"DO $$ BEGIN IF EXISTS ({guard_query}) THEN "
            f"RAISE EXCEPTION '{_DOWNGRADE_GUARD}'; END IF; END $$"
        )
    elif op.get_bind().scalar(sa.text(guard_query)):
        raise RuntimeError(_DOWNGRADE_GUARD)

    with op.batch_alter_table("releases") as batch:
        batch.drop_constraint("ck_releases_deploy_mode", type_="check")
        batch.drop_column("submitted_at")
        batch.drop_column("compose_content_sha256")
        batch.drop_column("controller_identity_sha256")
        batch.drop_column("automation_policy_sha256")
        batch.drop_column("authorization_snapshot_sha256")
        batch.drop_column("environment_config_sha256")
        batch.drop_column("deploy_mode")

    with op.batch_alter_table("deployment_environments") as batch:
        batch.drop_constraint(
            "ck_deployment_environments_eval_skip_policy", type_="check"
        )
        batch.drop_constraint(
            "ck_deployment_environments_minimum_evidence_trust", type_="check"
        )
        batch.drop_constraint(
            "ck_deployment_environments_protection_level", type_="check"
        )
        batch.drop_column("allow_skipped_gate")
        batch.drop_column("require_evaluation")
        batch.drop_column("minimum_evidence_trust")
        batch.drop_column("protection_level")

    with op.batch_alter_table("eval_runs") as batch:
        batch.drop_constraint("ck_eval_runs_integrity_status", type_="check")
        batch.drop_constraint("ck_eval_runs_trust_level", type_="check")
        batch.drop_constraint("ck_eval_runs_origin", type_="check")
        batch.drop_constraint("uq_eval_runs_origin_binding", type_="unique")
        batch.create_unique_constraint(
            _OLD_EVAL_UQ,
            [
                "workspace_id",
                "pipeline_run_id",
                "dataset_version_id",
                "evaluator_type",
                "eval_config_hash",
                "trial_index",
            ],
        )
        batch.drop_column("integrity_reasons_json")
        batch.drop_column("integrity_status")
        batch.drop_column("trust_level")
        batch.drop_column("origin")

    with op.batch_alter_table("pipeline_runs") as batch:
        batch.drop_column("automation_policy_sha256")
        batch.drop_column("controller_identity_sha256")
