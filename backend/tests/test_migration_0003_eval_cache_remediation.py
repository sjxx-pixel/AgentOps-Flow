from datetime import datetime, timezone
from io import StringIO
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.migration import MigrationContext
from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.core.db import create_db_engine
from app.models import EvalCaseResult, EvalRun, PipelineRun, RemediationProposal
from app.schemas.evaluations import EvalCaseResultView, EvalRunView
from app.schemas.governance import ModelSettings
from app.schemas.remediations import CreateRemediationInput, RemediationView
from app.schemas.runs import RunView

INI = Path(__file__).resolve().parents[1] / "alembic.ini"
LEGACY_TRIGGERS = ("MANUAL", "SCHEDULED", "SCM_POLL", "WEBHOOK", "RETRY")


@pytest.fixture
def populated(tmp_path):
    url = f"sqlite:///{tmp_path}/populated.db"
    cfg = Config(str(INI))
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "0001")
    engine = create_db_engine(url)
    try:
        with engine.begin() as conn:
            seed_0001(conn)
        yield cfg, engine
    finally:
        engine.dispose()


def seed_0001(conn: sa.Connection) -> None:
    # Reflect the historical schema so the fixture cannot insert v1.3 columns.
    schema = sa.MetaData()
    schema.reflect(conn)
    now = datetime.now(timezone.utc)

    def add(table: str, key: str, **values):
        if table != "workspaces":
            values["workspace_id"] = "ws"
        conn.execute(
            schema.tables[table].insert().values(id=key, created_at=now, **values)
        )

    add(
        "workspaces",
        "ws",
        slug="demo",
        name="Demo",
        jenkins_settings_json={},
        model_settings_json={},
    )
    add(
        "users",
        "actor",
        subject="user",
        display_name="User",
        identity_provider="local",
        enabled=True,
    )
    add(
        "projects",
        "project",
        slug="demo",
        name="Demo",
        provider="local",
        repository_url="/demo",
        default_branch="main",
        stack_overrides_json={},
    )
    add(
        "pipeline_blueprints",
        "bp",
        project_id="project",
        revision=1,
        stage_config_json=[],
        template_version="1",
        rendered_jenkinsfile="",
        existing_jenkinsfile_mode="GENERATED",
    )
    add(
        "quality_gate_policies",
        "policy",
        project_id="project",
        revision=1,
        rules_json={},
        enabled=False,
    )
    for trigger in LEGACY_TRIGGERS:
        add(
            "pipeline_runs",
            trigger,
            project_id="project",
            blueprint_id="bp",
            policy_id="policy",
            client_run_token=trigger,
            trigger_type=trigger,
            commit_sha="a" * 40,
            branch="main",
            status="SUCCEEDED",
            parameters_json={"stage": "check"},
            retry_of_run_id="MANUAL" if trigger == "RETRY" else None,
        )
    add(
        "eval_datasets",
        "data",
        project_id="project",
        name="Demo",
        sensitivity_level="INTERNAL",
    )
    add(
        "eval_dataset_versions",
        "version",
        dataset_id="data",
        version_tag="v1",
        content_sha256="b" * 64,
        case_count=1,
        critical_case_count=0,
    )
    add(
        "eval_cases",
        "case",
        dataset_version_id="version",
        case_key="example",
        category="demo",
        tags_json=[],
        is_critical=False,
        input_json={"query": "test"},
    )
    add(
        "eval_runs",
        "eval",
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
    )
    add(
        "eval_case_results",
        "result",
        eval_run_id="eval",
        case_id="case",
        input_hash="d" * 64,
        status="PASS",
        metric_scores_json={"score": "0.500000"},
        review_status="ACCEPTED",
    )
    add(
        "diagnostic_reports",
        "report",
        pipeline_run_id="MANUAL",
        eval_run_id="eval",
        facts_json={},
        hypotheses_json=[],
        recommended_fixes_json=["Review"],
        suggested_cases_json=[],
    )
    add(
        "deployment_environments",
        "env",
        project_id="project",
        name="staging",
        require_manual_approval=False,
        compose_project_name="demo-staging",
    )
    add(
        "releases",
        "release",
        project_id="project",
        environment_id="env",
        pipeline_run_id="MANUAL",
        commit_sha="a" * 40,
        image_tag="demo:1",
        image_digest="e" * 64,
        client_run_token="release",
        status="HEALTHY",
        is_rollback=False,
    )
    # Exercise cyclic references across the tables Alembic rebuilds.
    runs = schema.tables["pipeline_runs"]
    conn.execute(
        runs.update().where(runs.c.id == "RETRY").values(baseline_eval_run_id="eval")
    )
    conn.execute(
        schema.tables["deployment_environments"]
        .update()
        .values(current_healthy_release_id="release")
    )


def snapshot(conn, schema):
    return {
        name: conn.execute(sa.select(table).order_by(table.c.id)).all()
        for name, table in schema.tables.items()
        if name != "alembic_version"
    }


def test_populated_round_trip(populated):
    cfg, engine = populated
    legacy = sa.MetaData()
    legacy.reflect(engine)
    with engine.connect() as conn:
        expected = snapshot(conn, legacy)
    for migrate, revision in [
        (command.upgrade, "0002"),
        (command.upgrade, "0003"),
        (command.downgrade, "0002"),
        (command.upgrade, "0003"),
    ]:
        migrate(cfg, revision)
        with engine.connect() as conn:
            assert MigrationContext.configure(conn).get_current_revision() == revision
            assert conn.exec_driver_sql("PRAGMA foreign_key_check").all() == []
            assert snapshot(conn, legacy) == expected
            if (
                revision == "0002"
                and "deploy_mode" not in legacy.tables["deployment_environments"].c
            ):
                # Include every 0002 field and backfilled value in subsequent comparisons.
                legacy = sa.MetaData()
                legacy.reflect(conn)
                expected = snapshot(conn, legacy)
            inspector = sa.inspect(conn)
            assert inspector.has_table("remediation_proposals") == (revision == "0003")
            for table, names in {
                "pipeline_runs": {"eval_plan_json"},
                "eval_runs": {
                    "trial_stats_json",
                    "cache_key_sha256",
                    "cache_source_eval_run_id",
                    "verified_evidence_sha256",
                },
                "eval_case_results": {"trial_stats_json"},
            }.items():
                columns = {col["name"] for col in inspector.get_columns(table)}
                assert columns & names == (names if revision == "0003" else set())
            if revision == "0002":
                with pytest.raises(
                    sa.exc.IntegrityError, match="ck_pipeline_runs_trigger_type"
                ):
                    conn.execute(
                        sa.update(PipelineRun).values(trigger_type="REMEDIATION")
                    )


def test_refuse_downgrade_before_ddl(populated):
    cfg, engine = populated
    command.upgrade(cfg, "0003")
    with engine.begin() as conn:
        conn.execute(
            sa.update(PipelineRun)
            .where(PipelineRun.id == "WEBHOOK")
            .values(trigger_type="REMEDIATION", eval_plan_json={"total_trials": 3})
        )
        before = conn.exec_driver_sql("SELECT * FROM sqlite_master ORDER BY name").all()
    with pytest.raises(
        RuntimeError,
        match="^Cannot downgrade migration 0003 while REMEDIATION pipeline runs exist$",
    ):
        command.downgrade(cfg, "0002")
    with engine.connect() as conn:
        assert MigrationContext.configure(conn).get_current_revision() == "0003"
        assert (
            conn.exec_driver_sql("SELECT * FROM sqlite_master ORDER BY name").all()
            == before
        )
        assert conn.scalar(
            sa.select(PipelineRun.eval_plan_json).where(
                PipelineRun.trigger_type == "REMEDIATION"
            )
        ) == {"total_trials": 3}


def test_postgresql_offline():
    sql = StringIO()
    cfg = Config(str(INI), output_buffer=sql)
    cfg.set_main_option("sqlalchemy.url", "postgresql://localhost/test")
    command.upgrade(cfg, "0002:0003", sql=True)
    ddl = sql.getvalue()
    assert "CREATE TABLE remediation_proposals" in ddl
    assert "CONSTRAINT ck_remediation_proposals_verification" in ddl
    assert "CONSTRAINT uq_remediation_proposals_preparation_token" in ddl
    assert "TIMESTAMP WITH TIME ZONE" in ddl
    assert "BOOLEAN DEFAULT false" in ddl
    assert "ADD COLUMN eval_plan_json JSON" in ddl
    assert "CREATE INDEX ix_eval_runs_cache_lookup" in ddl
    assert "CONSTRAINT fk_eval_runs_cache_source" in ddl
    assert all(
        word not in ddl.upper()
        for word in ("DATETIME", "PRAGMA", "AUTOINCREMENT", "_ALEMBIC_TMP")
    )
    sql = StringIO()
    cfg.output_buffer = sql
    command.downgrade(cfg, "0003:0002", sql=True)
    ddl = sql.getvalue()
    assert ddl.index("RAISE EXCEPTION") < ddl.index("DROP TABLE remediation_proposals")


def test_remediation_and_cache_integrity(populated):
    cfg, engine = populated
    command.upgrade(cfg, "head")
    with Session(engine) as db:
        proposal = RemediationProposal(
            workspace_id="ws",
            project_id="project",
            source_run_id="MANUAL",
            diagnostic_report_id="report",
            requested_by="actor",
            routing_tier="FAST",
            model_profile_id="fast",
            model_config_sha256="0" * 64,
            target_branch="main",
            proposal_branch="fix/demo",
            base_commit_sha="a" * 40,
            source_paths_json=["app.py"],
            preparation_token="internal",
        )
        db.add(proposal)
        db.flush()
        assert (proposal.status, proposal.review_only, proposal.version_no) == (
            "DRAFT",
            False,
            1,
        )
        assert (
            RemediationProposal.__mapper__.version_id_col
            is RemediationProposal.__table__.c.version_no
        )
        public = RemediationView.model_validate(proposal).model_dump()
        assert not {"preparation_token", "model_config_sha256"} & public.keys()

        patch = dict(
            patch_unified_diff="diff",
            patch_sha256="1" * 64,
            touched_files_json=["app.py"],
        )
        invalid: list[tuple[str, dict[str, object]]] = [
            ("version", dict(version_no=0)),
            ("status", dict(status="UNKNOWN")),
            ("tier", dict(routing_tier="OTHER")),
            ("approval", dict(status="APPROVED", **patch)),
            ("approval", dict(approved_by="actor")),
            ("patch", dict(status="PROPOSED")),
            ("patch", dict(patch, status="VERIFYING", touched_files_json=None)),
            (
                "verification",
                dict(status="VERIFIED_PASS", verification_run_id="RETRY", **patch),
            ),
            (
                "verification",
                dict(status="VERIFIED_BLOCKED", candidate_commit_sha="f" * 40, **patch),
            ),
        ]
        for check, changes in invalid:
            with pytest.raises(
                sa.exc.IntegrityError, match=f"ck_remediation_proposals_{check}"
            ):
                with db.begin_nested():
                    db.execute(sa.update(RemediationProposal).values(**changes))
        with pytest.raises(sa.exc.IntegrityError, match="ck_eval_runs_cache_not_self"):
            with db.begin_nested():
                db.execute(sa.update(EvalRun).values(cache_source_eval_run_id="eval"))
        with pytest.raises(sa.exc.IntegrityError, match="FOREIGN KEY"):
            with db.begin_nested():
                db.execute(
                    sa.update(EvalRun).values(cache_source_eval_run_id="missing")
                )

        proposal.status = "VERIFIED_PASS"
        proposal.patch_unified_diff = "diff"
        proposal.patch_sha256 = "1" * 64
        proposal.touched_files_json = ["app.py"]
        proposal.candidate_commit_sha = "f" * 40
        proposal.verification_run_id = "RETRY"
        db.flush()
        assert proposal.version_no == 2


def test_public_eval_views(populated):
    cfg, engine = populated
    command.upgrade(cfg, "head")
    with Session(engine) as db:
        run = db.get(PipelineRun, "MANUAL")
        evaluation = db.get(EvalRun, "eval")
        case = db.get(EvalCaseResult, "result")
        assert run and evaluation and case
        stats = {
            "total_trials": 1,
            "metrics": {"score": {"count": 1, "mean": "0.500000"}},
        }
        run.eval_plan_json = {"internal": True}
        evaluation.cache_key_sha256 = "2" * 64
        evaluation.verified_evidence_sha256 = "3" * 64
        evaluation.trial_stats_json = case.trial_stats_json = stats
        db.commit()
        assert (
            not {"eval_plan_json", "client_run_token"}
            & RunView.model_validate(run).model_dump().keys()
        )
        result = EvalRunView.model_validate(evaluation).model_dump(mode="json")
        assert not {"cache_key_sha256", "verified_evidence_sha256"} & result.keys()
        assert result["trial_stats_json"]["metrics"]["score"]["mean"] == "0.500000"
        assert (
            EvalCaseResultView.model_validate(case).model_dump(mode="json")[
                "trial_stats_json"
            ]
            == result["trial_stats_json"]
        )
        assert (
            EvalRunView.model_validate(dict(result, cache_status="HIT")).cache_status
            == "HIT"
        )
        with pytest.raises(ValidationError):
            EvalRunView.model_validate(dict(result, cache_status="OTHER"))


def test_source_paths_bounds():
    for count in (1, 8):
        assert (
            len(
                CreateRemediationInput(
                    source_paths=[str(i) for i in range(count)]
                ).source_paths
            )
            == count
        )
    for count in (0, 9):
        with pytest.raises(ValidationError):
            CreateRemediationInput(source_paths=[str(i) for i in range(count)])


def test_diagnostic_routing(authenticated):
    _, client, headers = authenticated
    path = "/api/v1/settings/models"
    profile = dict(endpoint="http://127.0.0.1:11434", model="local")
    profiles = [dict(profile, id=name, name=name) for name in ("fast", "deep")]
    routing = dict(fast_profile_id="fast", deep_profile_id="deep")
    saved = client.put(
        path, headers=headers, json=dict(profiles=profiles, diagnostic_routing=routing)
    )
    assert saved.status_code == 200
    assert saved.json()["diagnostic_routing"] == routing
    for key in routing:
        for available in ([], profiles):
            body = dict(profiles=available, diagnostic_routing={key: "unknown"})
            assert client.put(path, headers=headers, json=body).status_code == 422
    assert client.get(path, headers=headers).json() == saved.json()
    legacy = ModelSettings.model_validate(
        dict(profile, diagnostic_routing={"fast_profile_id": "default"})
    )
    assert legacy.default_profile_id == "default"
    assert "diagnostic_routing" not in ModelSettings().model_dump(mode="json")
