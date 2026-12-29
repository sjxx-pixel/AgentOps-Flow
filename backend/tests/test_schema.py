from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from alembic import command
from alembic.config import Config
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError
from app.core.db import create_db_engine
from app.models import (
    Base,
    Project,
    DiagnosticReport,
    PipelineBlueprint,
    PipelineRun,
    QualityGatePolicy,
)
from app.models.base import new_id


def test_migration(tmp_path):
    url = f"sqlite:///{tmp_path}/migration.db"
    cfg = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", url)
    engine = create_db_engine(url)
    for step in ("up", "down", "up"):
        if step == "down":
            command.downgrade(cfg, "base")
            assert sa.inspect(engine).get_table_names() == ["alembic_version"]
        else:
            command.upgrade(cfg, "head")
            with engine.connect() as conn:
                assert len(Base.metadata.tables) == 44
                insp = sa.inspect(conn)
                table_names = set(insp.get_table_names())
                assert "judge_calibrations" not in table_names
                assert {
                    "eval_executions",
                    "remediation_proposals",
                    "remediation_attempts",
                    "eval_call_records",
                    "gate_human_reviews",
                    "development_hosts",
                    "authorized_roots",
                    "local_project_bindings",
                    "development_services",
                    "development_runtimes",
                    "port_leases",
                    "development_host_commands",
                    "knowledge_sources",
                    "knowledge_snapshots",
                    "knowledge_snapshot_items",
                    "project_context_notes",
                    "test_generation_runs",
                    "evaluation_candidates",
                    "agent_api_tokens",
                    "source_snapshots",
                    "source_snapshot_grants",
                    "data_bootstrap_jobs",
                }.issubset(table_names)
                ws_cols = {c["name"] for c in insp.get_columns("workspaces")}
                assert {"observability_settings_json", "git_settings_json"}.issubset(
                    ws_cols
                )
                pr_cols = {c["name"] for c in insp.get_columns("pipeline_runs")}
                assert "source_snapshot_id" in pr_cols
                env_cols = {c["name"] for c in insp.get_columns("deployment_environments")}
                assert {
                    "locked_by_bootstrap_job_id",
                    "persistence_policy_json",
                    "compose_options_json",
                }.issubset(env_cols)
                bind_cols = {c["name"] for c in insp.get_columns("local_project_bindings")}
                assert "compose_deps_config_json" in bind_cols
                rel_cols = {c["name"] for c in insp.get_columns("releases")}
                assert {"migration_command_sha256", "migration_result_json"}.issubset(
                    rel_cols
                )
                run_cols = {c["name"] for c in insp.get_columns("eval_runs")}
                assert {"engines_json", "engine_versions_json"}.issubset(run_cols)
                assert "judge_calibration_id" not in run_cols
                case_cols = {c["name"] for c in insp.get_columns("eval_case_results")}
                assert {"external_trace_id", "external_trace_url"}.issubset(case_cols)
                assert (
                    compare_metadata(MigrationContext.configure(conn), Base.metadata)
                    == []
                )
                assert conn.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
                assert conn.exec_driver_sql("PRAGMA journal_mode").scalar() == "wal"
    engine.dispose()


def test_precision_time_and_concurrency(platform):
    app, client, _ = platform
    wid = app.state.bootstrap_workspace_id
    moment = datetime(2020, 4, 3, 10, 30, tzinfo=timezone(timedelta(hours=8)))
    with Session(app.state.engine, expire_on_commit=False) as session:
        project = Project(
            workspace_id=wid,
            name="Example",
            slug="sample",
            provider="github",
            repository_url="repo",
            default_branch="main",
            created_at=moment,
        )
        session.add(project)
        session.flush()
        bp = PipelineBlueprint(
            workspace_id=wid,
            project_id=project.id,
            revision=1,
            stage_config_json={},
            template_version="1",
            rendered_jenkinsfile="",
            existing_jenkinsfile_mode="GENERATED",
        )
        policy = QualityGatePolicy(
            workspace_id=wid,
            project_id=project.id,
            revision=1,
            rules_json={},
            enabled=False,
        )
        session.add_all([bp, policy])
        session.flush()
        run = PipelineRun(
            workspace_id=wid,
            project_id=project.id,
            blueprint_id=bp.id,
            policy_id=policy.id,
            client_run_token=new_id(),
            branch="main",
            parameters_json={},
            status="CREATED",
            trigger_type="MANUAL",
        )
        session.add(run)
        session.flush()
        report = DiagnosticReport(
            workspace_id=wid,
            pipeline_run_id=run.id,
            facts_json=[],
            hypotheses_json=[],
            confidence=Decimal("0.123456"),
            recommended_fixes_json=[],
            suggested_cases_json=[],
        )
        session.add(report)
        session.commit()
        session.refresh(report)
        session.refresh(project)
        assert report.confidence == Decimal("0.123456")
        assert (
            project.created_at == moment and project.created_at.tzinfo is timezone.utc
        )
        session.commit()
        with Session(app.state.engine) as other:
            current = other.get(Project, project.id)
            assert current is not None
            current.name = "Updated"
            other.commit()
        project.name = "Stale"
        with pytest.raises(StaleDataError):
            session.commit()

    @app.get("/test-stale")
    def stale():
        raise StaleDataError()

    r = client.get("/test-stale")
    assert r.status_code == 409 and r.json()["error"]["code"] == "STALE_VERSION"
