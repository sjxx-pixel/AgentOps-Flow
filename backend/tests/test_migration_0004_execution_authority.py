from datetime import datetime, timezone
from io import StringIO
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy.orm import Session

from app.core.db import create_db_engine
from app.models import DeploymentEnvironment, EvalRun, PipelineRun, Release
from app.schemas.deployments import ReleaseView
from app.schemas.evaluations import EvalRunView
from app.schemas.runs import RunView
from test_migration_0003_eval_cache_remediation import INI, seed_0001, snapshot


@pytest.fixture
def populated_v13(tmp_path: Path):
    url = f"sqlite:///{tmp_path}/populated_v14a.db"
    cfg = Config(str(INI))
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "0001")
    engine = create_db_engine(url)
    try:
        with engine.begin() as conn:
            seed_0001(conn)
            schema = sa.MetaData()
            schema.reflect(conn)
            now = datetime.now(timezone.utc)
            conn.execute(
                schema.tables["deployment_environments"]
                .insert()
                .values(
                    id="env-prod",
                    workspace_id="ws",
                    project_id="project",
                    name="Production",
                    require_manual_approval=True,
                    compose_project_name="demo-production",
                    created_at=now,
                )
            )
            conn.execute(
                schema.tables["deployment_environments"]
                .insert()
                .values(
                    id="env-prod-ws",
                    workspace_id="ws",
                    project_id="project",
                    name="\u3000\xa0\t pRoD \x0b\t",
                    require_manual_approval=False,
                    compose_project_name="demo-prod-ws",
                    created_at=now,
                )
            )
            conn.execute(
                schema.tables["artifacts"]
                .insert()
                .values(
                    id="art-tampered-oci",
                    workspace_id="ws",
                    project_id="project",
                    pipeline_run_id="MANUAL",
                    name="demo:tampered",
                    content_sha256="a" * 64,
                    storage_key="b" * 64,
                    media_type="application/vnd.oci.image.manifest.v1+json",
                    size_bytes=42,
                    created_at=now,
                )
            )
        command.upgrade(cfg, "0003")
        yield cfg, engine
    finally:
        engine.dispose()


def test_populated_0003_to_0004_round_trip_and_backfill(populated_v13):
    cfg, engine = populated_v13
    pre = sa.MetaData()
    pre.reflect(engine)
    with engine.connect() as conn:
        expected = snapshot(conn, pre)

    for migrate, revision in [
        (command.upgrade, "0004"),
        (command.downgrade, "0003"),
        (command.upgrade, "0004"),
    ]:
        migrate(cfg, revision)
        with engine.connect() as conn:
            assert MigrationContext.configure(conn).get_current_revision() == revision
            assert conn.exec_driver_sql("PRAGMA foreign_key_check").all() == []
        # Verify F01 quarantine of mismatched OCI artifact and F23 trimmed prod backfill.
        if revision == "0004":
            with engine.connect() as conn:
                q_mt = conn.execute(
                    sa.text("SELECT media_type FROM artifacts WHERE id = 'art-tampered-oci'")
                ).scalar_one()
                assert q_mt == "application/vnd.aof.quarantined-manifest+json"
                # Restore snapshot expectation for the intentionally mutated quarantined row / backfilled prod approval.
        else:
            with engine.connect() as conn:
                assert snapshot(conn, pre)["eval_runs"] == expected["eval_runs"]

    command.upgrade(cfg, "head")
    with Session(engine) as db:
        legacy_eval = db.get(EvalRun, "eval")
        assert legacy_eval is not None
        assert (
            legacy_eval.origin,
            legacy_eval.trust_level,
            legacy_eval.integrity_status,
        ) == ("LEGACY", "UNVERIFIED", "UNKNOWN")

        staging = db.get(DeploymentEnvironment, "env")
        prod = db.get(DeploymentEnvironment, "env-prod")
        prod_ws = db.get(DeploymentEnvironment, "env-prod-ws")
        assert staging is not None and prod is not None and prod_ws is not None
        assert (staging.protection_level, staging.allow_skipped_gate) == (
            "STANDARD",
            True,
        )
        assert (prod.protection_level, prod.allow_skipped_gate, prod.require_manual_approval) == (
            "PROTECTED",
            False,
            True,
        )
        assert (
            prod_ws.protection_level,
            prod_ws.allow_skipped_gate,
            prod_ws.require_manual_approval,
        ) == ("PROTECTED", False, True)

        # Public DTO checks: expose origin/trust on EvalRunView, hide internal hashes on RunView/ReleaseView.
        run = db.get(PipelineRun, "MANUAL")
        rel = db.get(Release, "release")
        assert run is not None and rel is not None
        # Historical pre-0004 releases leave deploy_mode NULL (unprovable mode cannot auto-qualify rollback — F02).
        assert rel.deploy_mode is None
        run.controller_identity_sha256 = "1" * 64
        run.automation_policy_sha256 = "2" * 64
        rel.environment_config_sha256 = "3" * 64
        rel.authorization_snapshot_sha256 = "4" * 64
        rel.automation_policy_sha256 = "5" * 64
        rel.controller_identity_sha256 = "6" * 64
        rel.health_check_json = {
            "recovery": "ok",
            "dispatch_claimed": True,
            "execution": {"controller_id": "6" * 64, "queue_id": "1", "build_number": 1},
        }
        db.commit()
        run_view = RunView.model_validate(run).model_dump()
        assert not {"controller_identity_sha256", "automation_policy_sha256"} & run_view.keys()
        rel_view = ReleaseView.model_validate(rel).model_dump()
        assert not {
            "environment_config_sha256",
            "authorization_snapshot_sha256",
            "automation_policy_sha256",
            "controller_identity_sha256",
            "compose_content_sha256",
            "submitted_at",
        } & rel_view.keys()
        # N07: ReleaseView strips internal dispatch/execution metadata from health_check_json.
        assert rel_view["health_check_json"] == {"recovery": "ok"}
        eval_view = EvalRunView.model_validate(legacy_eval).model_dump()
        assert eval_view["origin"] == "LEGACY"
        assert eval_view["trust_level"] == "UNVERIFIED"
        assert eval_view["integrity_status"] == "UNKNOWN"


def test_0004_downgrade_refuses_cross_origin_collisions(populated_v13):
    cfg, engine = populated_v13
    command.upgrade(cfg, "0004")
    with engine.begin() as conn:
        schema = sa.MetaData()
        schema.reflect(conn)
        # Insert a second EvalRun with the same logical binding but different origin (allowed in 0004).
        conn.execute(
            schema.tables["eval_runs"]
            .insert()
            .values(
                id="eval-manual",
                workspace_id="ws",
                project_id="project",
                pipeline_run_id="MANUAL",
                dataset_version_id="version",
                evaluator_type="demo",
                evaluator_version="1",
                eval_config_hash="c" * 64,
                trial_index=1,
                total_trials=1,
                metrics_json={"score": "0.500000"},
                status="COMPLETED",
                origin="MANUAL_IMPORT",
                trust_level="UNVERIFIED",
                integrity_status="VERIFIED",
                created_at=datetime.now(timezone.utc),
            )
        )
    with engine.connect() as conn:
        before = conn.exec_driver_sql("SELECT * FROM sqlite_master ORDER BY name").all()

    with pytest.raises(RuntimeError, match="Cannot downgrade migration 0004"):
        command.downgrade(cfg, "0003")

    with engine.connect() as conn:
        assert MigrationContext.configure(conn).get_current_revision() == "0004"
        assert (
            conn.exec_driver_sql("SELECT * FROM sqlite_master ORDER BY name").all()
            == before
        )


def test_0004_check_constraints_and_postgresql_offline(populated_v13):
    cfg, engine = populated_v13
    command.upgrade(cfg, "0004")
    with Session(engine) as db:
        with pytest.raises(sa.exc.IntegrityError, match="ck_eval_runs_origin"):
            with db.begin_nested():
                db.execute(sa.update(EvalRun).values(origin="SPOOFED"))
        with pytest.raises(sa.exc.IntegrityError, match="ck_eval_runs_trust_level"):
            with db.begin_nested():
                db.execute(sa.update(EvalRun).values(trust_level="ROOT"))
        with pytest.raises(
            sa.exc.IntegrityError, match="ck_deployment_environments_eval_skip_policy"
        ):
            with db.begin_nested():
                db.execute(
                    sa.update(DeploymentEnvironment)
                    .where(DeploymentEnvironment.id == "env")
                    .values(require_evaluation=True, allow_skipped_gate=True)
                )

    sql = StringIO()
    pg_cfg = Config(str(INI), output_buffer=sql)
    pg_cfg.set_main_option("sqlalchemy.url", "postgresql://localhost/test")
    command.upgrade(pg_cfg, "0003:0004", sql=True)
    ddl = sql.getvalue()
    assert "ADD COLUMN origin VARCHAR(24) DEFAULT 'LEGACY' NOT NULL" in ddl
    assert "uq_eval_runs_origin_binding" in ddl
    assert "ADD COLUMN authorization_snapshot_sha256 VARCHAR(64)" in ddl
    assert all(
        word not in ddl.upper()
        for word in ("DATETIME", "PRAGMA", "AUTOINCREMENT", "_ALEMBIC_TMP")
    )

    sql = StringIO()
    pg_cfg.output_buffer = sql
    command.downgrade(pg_cfg, "0004:0003", sql=True)
    down_ddl = sql.getvalue()
    assert down_ddl.index("RAISE EXCEPTION") < down_ddl.index("DROP COLUMN")
