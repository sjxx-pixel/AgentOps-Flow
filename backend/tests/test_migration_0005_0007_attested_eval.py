"""Populated-database migration round-trip, downgrade guard, and PostgreSQL offline DDL test for Alembic 0005."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy.orm import Session

from app.core.db import create_db_engine
from app.models import EvalCallRecord
from test_migration_0003_eval_cache_remediation import INI, seed_0001


def test_migration_0005_populated_upgrade_downgrade_guard_and_pg_ddl(tmp_path: Path):
    url = f"sqlite:///{tmp_path}/populated_v14b.db"
    cfg = Config(str(INI))
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "0001")
    engine = create_db_engine(url)
    try:
        with engine.begin() as conn:
            seed_0001(conn)
        command.upgrade(cfg, "0004")

        # Upgrade 0004 -> 0005 on populated DB
        command.upgrade(cfg, "0005")
        with engine.connect() as conn:
            insp = sa.inspect(conn)
            assert "eval_executions" in insp.get_table_names()
            eval_cols = {c["name"] for c in insp.get_columns("eval_runs")}
            assert {"execution_id", "wire_version", "verified_at"}.issubset(eval_cols)
            assert MigrationContext.configure(conn).get_current_revision() == "0005"

        with engine.connect() as conn:
            eval_rows = conn.execute(
                sa.text("SELECT wire_version, execution_id, verified_at FROM eval_runs")
            ).fetchall()
            assert len(eval_rows) >= 1
            for wire_version, execution_id, verified_at in eval_rows:
                assert wire_version == 1
                assert execution_id is None
                assert verified_at is None
            pipe_rows = conn.execute(
                sa.text("SELECT execution_spec_sha256 FROM pipeline_runs")
            ).fetchall()
            assert len(pipe_rows) >= 1
            for (spec_sha,) in pipe_rows:
                assert spec_sha is None

        # Clean downgrade 0005 -> 0004 works when no attested/Wire v2 evidence exists
        command.downgrade(cfg, "0004")
        with engine.connect() as conn:
            assert "eval_executions" not in sa.inspect(conn).get_table_names()
        command.upgrade(cfg, "0005")

        # Audit F9: Insert an attested Wire v2 EvalRun + EvalExecution -> downgrade MUST be refused!
        now = datetime.now(timezone.utc).isoformat()
        later = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        with engine.begin() as conn:
            conn.execute(
                sa.text(
                    "INSERT INTO eval_executions (id, created_at, workspace_id, version_no, project_id, "
                    "pipeline_run_id, dataset_version_id, execution_mode, status, challenge_sha256, "
                    "input_fetch_token_sha256, dataset_input_sha256, dataset_full_sha256, "
                    "authoritative_config_sha256, verifier_key_id, expires_at, consumed_at, manifest_sha256) "
                    "VALUES (:id, :now, 'ws', 1, 'project', 'MANUAL', 'version', 'PLATFORM_ATTESTED', "
                    "'CONSUMED', :c1, :c2, :c3, :c4, :c5, :c6, :later, :now, :c7)"
                ),
                {
                    "id": "exec-v2",
                    "now": now,
                    "later": later,
                    "c1": "1" * 64,
                    "c2": "2" * 64,
                    "c3": "3" * 64,
                    "c4": "4" * 64,
                    "c5": "5" * 64,
                    "c6": "6" * 64,
                    "c7": "7" * 64,
                },
            )
            conn.execute(
                sa.text(
                    "INSERT INTO eval_runs (id, created_at, workspace_id, project_id, pipeline_run_id, "
                    "dataset_version_id, evaluator_type, evaluator_version, eval_config_hash, trial_index, "
                    "total_trials, metrics_json, status, origin, trust_level, integrity_status, execution_id, "
                    "wire_version, authoritative_config_sha256, evidence_manifest_sha256, verified_at) "
                    "VALUES ('eval-attested-v2', :now, 'ws', 'project', 'MANUAL', 'version', "
                    "'platform-deterministic-verifier', '2.0.0', :c8, 1, 1, '{\"ExactMatch\": \"1.000000\"}', "
                    "'COMPLETED', 'PLATFORM_RUNNER', 'ATTESTED', 'VERIFIED', 'exec-v2', 2, :c5, :c7, :now)"
                ),
                {"now": now, "c5": "5" * 64, "c7": "7" * 64, "c8": "8" * 64},
            )

        with pytest.raises(RuntimeError, match="Cannot downgrade migration 0005"):
            command.downgrade(cfg, "0004")

        with engine.connect() as conn:
            assert MigrationContext.configure(conn).get_current_revision() == "0005"

        # Offline PostgreSQL DDL verification
        sql = StringIO()
        pg_cfg = Config(str(INI), output_buffer=sql)
        pg_cfg.set_main_option("sqlalchemy.url", "postgresql://localhost/test")
        command.upgrade(pg_cfg, "0004:0005", sql=True)
        ddl = sql.getvalue()
        assert "CREATE TABLE eval_executions" in ddl
        assert "ADD COLUMN wire_version INTEGER DEFAULT '1' NOT NULL" in ddl
        assert all(
            word not in ddl.upper()
            for word in ("DATETIME", "PRAGMA", "AUTOINCREMENT", "_ALEMBIC_TMP")
        )

        down_sql = StringIO()
        pg_cfg.output_buffer = down_sql
        command.downgrade(pg_cfg, "0005:0004", sql=True)
        down_ddl = down_sql.getvalue()
        assert down_ddl.index("RAISE EXCEPTION") < down_ddl.index("DROP COLUMN")
    finally:
        engine.dispose()


def test_migration_0007_populated_upgrade_downgrade_guard_and_pg_ddl(tmp_path: Path):
    url = f"sqlite:///{tmp_path}/populated_v14b_0007.db"
    cfg = Config(str(INI))
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "0001")
    engine = create_db_engine(url)
    try:
        with engine.begin() as conn:
            seed_0001(conn)
        command.upgrade(cfg, "0006")
        command.upgrade(cfg, "0007")
        with engine.connect() as conn:
            insp = sa.inspect(conn)
            tables = set(insp.get_table_names())
            assert {
                "eval_call_records",
                "judge_calibrations",
                "gate_human_reviews",
            }.issubset(tables)
            assert MigrationContext.configure(conn).get_current_revision() == "0007"
            policy_rows = conn.execute(
                sa.text("SELECT risk_tier, human_review_timeout_minutes FROM quality_gate_policies")
            ).fetchall()
            assert policy_rows and all(
                r[0] == "STANDARD_PRODUCTION" and r[1] == 1440 for r in policy_rows
            )

        # Clean downgrade works when no 0007 evidence exists
        command.downgrade(cfg, "0006")
        with engine.connect() as conn:
            assert "judge_calibrations" not in sa.inspect(conn).get_table_names()
        command.upgrade(cfg, "0007")

        # F23: Populating ONLY new columns on existing tables (zero rows in new tables)
        # MUST still refuse downgrade so evidence/policy settings are never silently discarded!
        with engine.begin() as conn:
            conn.execute(
                sa.text(
                    "UPDATE eval_runs SET sut_artifact_sha256 = :sha WHERE id = (SELECT id FROM eval_runs LIMIT 1)"
                ),
                {"sha": "a" * 64},
            )
        with pytest.raises(RuntimeError, match="Cannot downgrade migration 0007"):
            command.downgrade(cfg, "0006")
        with engine.begin() as conn:
            conn.execute(sa.text("UPDATE eval_runs SET sut_artifact_sha256 = NULL"))
            conn.execute(
                sa.text(
                    "UPDATE quality_gate_policies SET risk_tier = 'HIGH_RISK_PRODUCTION' "
                    "WHERE id = (SELECT id FROM quality_gate_policies LIMIT 1)"
                )
            )
        with pytest.raises(RuntimeError, match="Cannot downgrade migration 0007"):
            command.downgrade(cfg, "0006")
        with engine.begin() as conn:
            conn.execute(
                sa.text("UPDATE quality_gate_policies SET risk_tier = 'STANDARD_PRODUCTION'")
            )

        # Once a call record exists, downgrade MUST refuse
        with Session(engine) as db:
            eval_id = db.scalar(sa.text("SELECT id FROM eval_runs LIMIT 1"))
            db.add(
                EvalCallRecord(
                    id="call-1",
                    workspace_id="ws",
                    eval_run_id=eval_id,
                    trial_index=1,
                    call_role="TARGET",
                    sequence_no=0,
                    status="OK",
                )
            )
            db.commit()

        with pytest.raises(RuntimeError, match="Cannot downgrade migration 0007"):
            command.downgrade(cfg, "0006")

        # Offline PostgreSQL DDL verification for 0006 -> 0007 and 0007 -> 0006
        sql = StringIO()
        pg_cfg = Config(str(INI), output_buffer=sql)
        pg_cfg.set_main_option("sqlalchemy.url", "postgresql://localhost/test")
        command.upgrade(pg_cfg, "0006:0007", sql=True)
        ddl = sql.getvalue()
        assert "CREATE TABLE eval_call_records" in ddl
        assert "CREATE TABLE judge_calibrations" in ddl
        assert "CREATE TABLE gate_human_reviews" in ddl
        assert all(
            word not in ddl.upper()
            for word in ("DATETIME", "PRAGMA", "AUTOINCREMENT", "_ALEMBIC_TMP")
        )
        down_sql = StringIO()
        pg_cfg.output_buffer = down_sql
        command.downgrade(pg_cfg, "0007:0006", sql=True)
        down_ddl = down_sql.getvalue()
        assert "sut_artifact_sha256 IS NOT NULL" in down_ddl
        assert "risk_tier <> 'STANDARD_PRODUCTION'" in down_ddl
        assert "derived_status IS NOT NULL" in down_ddl

        down_sql = StringIO()
        pg_cfg.output_buffer = down_sql
        command.downgrade(pg_cfg, "0007:0006", sql=True)
        down_ddl = down_sql.getvalue()
        assert down_ddl.index("RAISE EXCEPTION") < down_ddl.index("DROP TABLE")
    finally:
        engine.dispose()
