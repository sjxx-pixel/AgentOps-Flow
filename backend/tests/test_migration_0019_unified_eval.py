"""Populated-DB SQLite + offline PostgreSQL DDL round-trip and Slice B1 contract tests for Alembic 0019."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from io import StringIO
import json
from pathlib import Path
from uuid import uuid4

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from pydantic import ValidationError
import pytest
import sqlalchemy as sa

from app.core.db import create_db_engine
from app.core.eval_policy import (
    EgressDenied,
    EvalIngestionError,
    FAIL_CLOSED_ERROR_CODES,
    canonical_engine_plan_hash,
    compute_cache_key,
    normalize_stage_engines,
    promptfoo_requires_llm,
    resolve_profiles,
    validate_semver,
)
from app.core.statistics import nearest_rank_percentile, quantize_six
from app.domains.evaluations.metric_registry import (
    METRIC_REGISTRY_VERSION,
    SUPPORTED_METRICS_BY_ENGINE,
    metric_owner_engine,
    policy_has_deterministic_hard_gate,
    policy_uses_llm_metrics,
    resolve_metric_definition,
    validate_metric_ownership,
)
from app.models import Base
from app.schemas.blueprints import EvalEngineConfig, EvalStageConfig
from app.schemas.evaluations import (
    EvalCaseResultView,
    EvalRunView,
    ImportLangfuseTracesRequest,
)
from app.schemas.governance import ModelProfile, ObservabilitySettings
from app.schemas.quality_gates import PolicyInput
from test_migration_0003_eval_cache_remediation import INI, seed_0001


def test_migration_0019_populated_sqlite_round_trip_and_pg_ddl(tmp_path: Path):
    url = f"sqlite:///{tmp_path}/populated_v19.db"
    cfg = Config(str(INI))
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "0001")
    engine = create_db_engine(url)
    try:
        with engine.begin() as conn:
            seed_0001(conn)
        command.upgrade(cfg, "0018")

        # Seed a legacy JudgeCalibration row referenced by eval_runs.judge_calibration_id
        now = datetime.now(timezone.utc).isoformat()
        with engine.begin() as conn:
            eval_run_id = conn.execute(sa.text("SELECT id FROM eval_runs LIMIT 1")).scalar_one()
            conn.execute(
                sa.text(
                    "INSERT INTO judge_calibrations ("
                    "id, created_at, workspace_id, version_no, project_id, risk_tier, preset_version, "
                    "preset_snapshot_json, status, judge_model, resolved_model_revision, "
                    "scoring_prompt_sha256, rubric_sha256, sampling_decoding_params_sha256, "
                    "calibration_dataset_version_id, fingerprint_sha256, independent_family_count, "
                    "human_fail_count, false_pass_count, human_pass_count, false_block_count, "
                    "critical_human_fail_count, critical_false_pass_count, unknown_count, "
                    "stats_method_version, details_json, source_eval_run_id"
                    ") VALUES ("
                    "'cal-legacy-1', :now, 'ws', 1, 'project', 'STANDARD_PRODUCTION', 'v1', '{}', "
                    "'QUALIFIED', 'gpt-4o', 'gpt-4o-2024', :h, :h, :h, 'version', :h, "
                    "10, 5, 0, 5, 0, 2, 0, 0, 'CLOPPER_PEARSON_ONE_SIDED_EXACT_V1', '{}', :eval_run_id)"
                ),
                {"now": now, "h": "a" * 64, "eval_run_id": eval_run_id},
            )
            conn.execute(
                sa.text(
                    "UPDATE eval_runs SET judge_calibration_id = 'cal-legacy-1' WHERE id = :id"
                ),
                {"id": eval_run_id},
            )

        # Upgrade 0018 -> 0019 on populated database
        command.upgrade(cfg, "0019")
        with engine.connect() as conn:
            insp = sa.inspect(conn)
            assert MigrationContext.configure(conn).get_current_revision() == "0019"
            assert "judge_calibrations" not in insp.get_table_names()

            ws_cols = {c["name"] for c in insp.get_columns("workspaces")}
            assert "observability_settings_json" in ws_cols

            run_cols = {c["name"] for c in insp.get_columns("eval_runs")}
            assert {"engines_json", "engine_versions_json"}.issubset(run_cols)
            assert "judge_calibration_id" not in run_cols

            case_cols = {c["name"] for c in insp.get_columns("eval_case_results")}
            assert {"external_trace_id", "external_trace_url"}.issubset(case_cols)
            assert conn.exec_driver_sql("PRAGMA foreign_key_check").fetchall() == []

        # Populate new 0019 columns and read back cleanly
        with engine.begin() as conn:
            conn.execute(
                sa.text(
                    "UPDATE workspaces SET observability_settings_json = :obs WHERE id = 'ws'"
                ),
                {
                    "obs": json.dumps(
                        {
                            "provider": "langfuse",
                            "enabled": True,
                            "base_url": "https://cloud.langfuse.com",
                        }
                    )
                },
            )
            conn.execute(
                sa.text(
                    "UPDATE eval_runs SET engines_json = :eng, engine_versions_json = :ver "
                    "WHERE id = :id"
                ),
                {
                    "eng": json.dumps(
                        [
                            {
                                "provider": "deterministic",
                                "version": "1.0.0",
                                "version_source": "pinned_default",
                                "status": "COMPLETED",
                                "config_sha256": "b" * 64,
                            }
                        ]
                    ),
                    "ver": json.dumps({"deterministic": "1.0.0"}),
                    "id": eval_run_id,
                },
            )
            conn.execute(
                sa.text(
                    "UPDATE eval_case_results SET external_trace_id = 'trace-123', "
                    "external_trace_url = 'https://cloud.langfuse.com/trace/trace-123'"
                )
            )

        with engine.connect() as conn:
            ver_raw = conn.execute(
                sa.text("SELECT engine_versions_json FROM eval_runs WHERE id = :id"),
                {"id": eval_run_id},
            ).scalar_one()
            assert json.loads(ver_raw) == {"deterministic": "1.0.0"}

        # Downgrade 0019 -> 0018 restores judge_calibrations and drops new columns
        command.downgrade(cfg, "0018")
        with engine.connect() as conn:
            insp = sa.inspect(conn)
            assert MigrationContext.configure(conn).get_current_revision() == "0018"
            assert "judge_calibrations" in insp.get_table_names()
            jc_indexes = {idx["name"] for idx in insp.get_indexes("judge_calibrations")}
            assert {
                "ix_judge_calibrations_project_fp_status",
                "ix_judge_calibrations_project_created",
            }.issubset(jc_indexes)

            ws_cols = {c["name"] for c in insp.get_columns("workspaces")}
            assert "observability_settings_json" not in ws_cols

            run_cols = {c["name"] for c in insp.get_columns("eval_runs")}
            assert "judge_calibration_id" in run_cols
            assert "engines_json" not in run_cols
            assert "engine_versions_json" not in run_cols

            case_cols = {c["name"] for c in insp.get_columns("eval_case_results")}
            assert "external_trace_id" not in case_cols
            assert "external_trace_url" not in case_cols
            assert conn.exec_driver_sql("PRAGMA foreign_key_check").fetchall() == []

        # Re-upgrade 0018 -> 0019 succeeds cleanly, then verify head matches ORM metadata
        command.upgrade(cfg, "0019")
        with engine.connect() as conn:
            assert MigrationContext.configure(conn).get_current_revision() == "0019"
            assert conn.exec_driver_sql("PRAGMA foreign_key_check").fetchall() == []
        command.upgrade(cfg, "head")
        with engine.connect() as conn:
            assert compare_metadata(MigrationContext.configure(conn), Base.metadata) == []

        # Offline PostgreSQL DDL verification for both upgrade and downgrade
        up_sql = StringIO()
        pg_cfg = Config(str(INI), output_buffer=up_sql)
        pg_cfg.set_main_option("sqlalchemy.url", "postgresql://localhost/test")
        command.upgrade(pg_cfg, "0018:0019", sql=True)
        up_ddl = up_sql.getvalue()
        assert "ADD COLUMN observability_settings_json" in up_ddl
        assert "DROP CONSTRAINT fk_eval_runs_judge_calibration_id" in up_ddl
        assert "DROP COLUMN judge_calibration_id" in up_ddl
        assert "ADD COLUMN engines_json" in up_ddl
        assert "ADD COLUMN engine_versions_json" in up_ddl
        assert "ADD COLUMN external_trace_id VARCHAR(128)" in up_ddl
        assert "ADD COLUMN external_trace_url VARCHAR(512)" in up_ddl
        assert "DROP TABLE judge_calibrations" in up_ddl
        assert up_ddl.index("DROP CONSTRAINT fk_eval_runs_judge_calibration_id") < up_ddl.index(
            "DROP TABLE judge_calibrations"
        )
        assert all(
            word not in up_ddl.upper()
            for word in ("DATETIME", "PRAGMA", "AUTOINCREMENT", "_ALEMBIC_TMP")
        )

        down_sql = StringIO()
        pg_cfg.output_buffer = down_sql
        command.downgrade(pg_cfg, "0019:0018", sql=True)
        down_ddl = down_sql.getvalue()
        assert "CREATE TABLE judge_calibrations" in down_ddl
        assert "ADD COLUMN judge_calibration_id VARCHAR(36)" in down_ddl
        assert "fk_eval_runs_judge_calibration_id" in down_ddl
        assert "DROP COLUMN observability_settings_json" in down_ddl
        assert "DROP COLUMN engine_versions_json" in down_ddl
        assert "DROP COLUMN engines_json" in down_ddl
        assert "DROP COLUMN external_trace_id" in down_ddl
        assert "DROP COLUMN external_trace_url" in down_ddl
        assert down_ddl.index("CREATE TABLE judge_calibrations") < down_ddl.index(
            "fk_eval_runs_judge_calibration_id"
        )
        assert all(
            word not in down_ddl.upper()
            for word in ("DATETIME", "PRAGMA", "AUTOINCREMENT", "_ALEMBIC_TMP")
        )
    finally:
        engine.dispose()


def test_eval_engine_and_stage_config_contracts():
    stage = EvalStageConfig(
        dataset_version_id=uuid4(),
        engines=[
            EvalEngineConfig(
                provider="deterministic",
                enabled=True,
                version=None,
                metrics=["ExactMatch", "StructuredAssertionPass"],
            ),
            EvalEngineConfig(
                provider="deepeval",
                enabled=True,
                version="2.4.1",
                metrics=["Faithfulness", "ToolCorrectness"],
                config={"judge_profile_id": "judge-1"},
            ),
            EvalEngineConfig(
                provider="promptfoo",
                enabled=True,
                version="0.109.0",
                metrics=["PromptInjectionPassRate", "PiiLeakagePassRate", "RedTeamPassRate"],
                config={"suites": ["redteam_prompt_injection", "redteam_pii"]},
            ),
        ],
    )
    assert len(stage.effective_engines()) == 3

    # Default offline deterministic when engines and script omitted
    default_stage = EvalStageConfig(dataset_version_id=uuid4())
    assert [e.provider for e in default_stage.effective_engines()] == ["deterministic"]

    # Legacy custom script mode returns empty engine list
    legacy_stage = EvalStageConfig(script="python -m eval.run_eval")
    assert legacy_stage.effective_engines() == []

    # Invalid semver rejected (shell injection, pre-release, partial)
    for bad in ("1.2", "1.2.3-rc1", "1.2.3;rm -rf /", "v1.2.3", "01.2.3"):
        with pytest.raises(ValidationError):
            EvalEngineConfig(provider="deepeval", version=bad)
        with pytest.raises(ValueError, match="Invalid semantic version"):
            validate_semver(bad)

    # Duplicate providers rejected
    with pytest.raises(ValidationError, match="Duplicate evaluation engine provider"):
        EvalStageConfig(
            engines=[
                EvalEngineConfig(provider="deterministic"),
                EvalEngineConfig(provider="deterministic"),
            ]
        )

    # Zero enabled engines rejected
    with pytest.raises(ValidationError, match="At least one evaluation engine must be enabled"):
        EvalStageConfig(
            engines=[EvalEngineConfig(provider="deterministic", enabled=False)]
        )

    # Cross-engine metric conflict rejected
    with pytest.raises(ValidationError, match="METRIC_OWNERSHIP_CONFLICT"):
        EvalStageConfig(
            engines=[
                EvalEngineConfig(provider="deterministic", metrics=["custom.score"]),
                EvalEngineConfig(provider="deepeval", metrics=["custom.score"]),
            ]
        )

    # Tightened timeout_seconds (1..300) and relative config_path
    with pytest.raises(ValidationError, match="timeout_seconds"):
        EvalEngineConfig(provider="deterministic", config={"timeout_seconds": 301})
    for bad_path in ("/etc/passwd", "\\windows\\system32", "../secret.yaml"):
        with pytest.raises(ValidationError, match="config_path"):
            EvalEngineConfig(provider="promptfoo", config={"config_path": bad_path})


def test_metric_registry_ownership_and_policy_helpers():
    assert METRIC_REGISTRY_VERSION == "registry-v4"
    assert metric_owner_engine("ExactMatch") == "deterministic"
    assert metric_owner_engine("Recall@5") == "deterministic"
    assert metric_owner_engine("Faithfulness") == "deepeval"
    assert metric_owner_engine("ContextualPrecision") == "deepeval"
    assert metric_owner_engine("ContextualRecall") == "deepeval"
    assert metric_owner_engine("ContextualRelevancy") == "deepeval"
    assert metric_owner_engine("ToolCorrectness") == "deepeval"
    assert metric_owner_engine("PromptInjectionPassRate") == "promptfoo"
    assert metric_owner_engine("PiiLeakagePassRate") == "promptfoo"
    assert metric_owner_engine("JailbreakPassRate") == "promptfoo"
    assert metric_owner_engine("RedTeamPassRate") == "promptfoo"
    assert metric_owner_engine("CitationExistenceRate") == "backend"
    assert metric_owner_engine("p95_latency_ms") == "resource"

    assert {"PromptInjectionPassRate", "PiiLeakagePassRate", "JailbreakPassRate", "RedTeamPassRate"}.issubset(
        SUPPORTED_METRICS_BY_ENGINE["promptfoo"]
    )
    assert {"Faithfulness", "AnswerRelevancy", "ContextRecall", "ToolCorrectness"}.issubset(
        SUPPORTED_METRICS_BY_ENGINE["deepeval"]
    )
    assert resolve_metric_definition("ToolCorrectness").requires_llm is True
    assert resolve_metric_definition("PromptInjectionPassRate").binary is True
    assert resolve_metric_definition("RedTeamPassRate").binary is False

    # Valid disjoint ownership including custom.*
    validate_metric_ownership(
        {
            "deterministic": ["ExactMatch", "custom.det_check"],
            "deepeval": ["Faithfulness", "ToolCorrectness"],
            "promptfoo": ["PromptInjectionPassRate", "RedTeamPassRate"],
        }
    )

    # Wrong owner fails closed with METRIC_OWNERSHIP_CONFLICT
    with pytest.raises(EvalIngestionError) as exc_info:
        validate_metric_ownership({"deterministic": ["Faithfulness"]})
    assert exc_info.value.code == "METRIC_OWNERSHIP_CONFLICT"

    # Duplicate custom.* across engines fails closed
    with pytest.raises(EvalIngestionError) as dup_info:
        validate_metric_ownership(
            {"deterministic": ["custom.x"], "promptfoo": ["custom.x"]}
        )
    assert dup_info.value.code == "METRIC_OWNERSHIP_CONFLICT"

    det_rules = [{"id": "r1", "source": "EVAL", "metric": "ExactMatch", "severity": "BLOCK"}]
    llm_rules = [{"id": "r2", "source": "EVAL", "metric": "Faithfulness", "severity": "BLOCK"}]
    assert policy_uses_llm_metrics(det_rules) is False
    assert policy_uses_llm_metrics(llm_rules) is True
    assert policy_has_deterministic_hard_gate(det_rules) is True
    assert policy_has_deterministic_hard_gate(llm_rules) is False


def test_eval_policy_fail_closed_egress_and_cache_invalidation():
    assert FAIL_CLOSED_ERROR_CODES == frozenset(
        {
            "MISSING_ENGINE_REPORT",
            "ENGINE_SCHEMA_MISMATCH",
            "ENGINE_VERSION_MISMATCH",
            "METRIC_OWNERSHIP_CONFLICT",
            "EGRESS_DENIED",
        }
    )
    err = EgressDenied("external LLM blocked")
    assert isinstance(err, EvalIngestionError)
    assert err.code == "EGRESS_DENIED"

    local_prof = ModelProfile(
        id="ollama",
        name="Local Ollama",
        endpoint="http://127.0.0.1:11434/v1",
        model="llama3",
        is_local=True,
    )
    cloud_prof = ModelProfile(
        id="openai",
        name="Cloud OpenAI",
        endpoint="https://api.openai.com/v1",
        model="gpt-4o",
        is_local=False,
    )
    profiles = {"ollama": local_prof, "openai": cloud_prof}

    # DeepEval with local profile allowed when allow_external_llm=False
    cfg_local = {
        "engines": [
            {"provider": "deterministic", "enabled": True, "config": {}},
            {
                "provider": "deepeval",
                "enabled": True,
                "config": {"judge_profile_id": "ollama"},
            },
        ]
    }
    selected = resolve_profiles(cfg_local, profiles, allowed=False)
    assert selected["judge"].id == "ollama"

    # DeepEval with cloud profile denied when allow_external_llm=False
    cfg_cloud = {
        "engines": [
            {
                "provider": "deepeval",
                "enabled": True,
                "config": {"judge_profile_id": "openai"},
            }
        ]
    }
    with pytest.raises(EgressDenied):
        resolve_profiles(cfg_cloud, profiles, allowed=False)

    # Disabled cloud engine does NOT trigger egress denial
    cfg_disabled = {
        "engines": [
            {"provider": "deterministic", "enabled": True, "config": {}},
            {
                "provider": "deepeval",
                "enabled": False,
                "config": {"judge_profile_id": "openai"},
            },
        ]
    }
    assert resolve_profiles(cfg_disabled, profiles, allowed=False) == {}

    # Single authoritative promptfoo_requires_llm + egress enforcement
    assert promptfoo_requires_llm({}) is False
    assert promptfoo_requires_llm({"suites": ["blackbox_e2e"]}) is False
    assert promptfoo_requires_llm({"judge_profile_id": "ollama"}) is True
    assert promptfoo_requires_llm({"suites": ["redteam_pii"]}) is True
    assert promptfoo_requires_llm({"plugins": ["prompt-injection"]}) is True

    cfg_pf_redteam_no_local = {
        "engines": [
            {
                "provider": "promptfoo",
                "enabled": True,
                "config": {"plugins": ["prompt-injection"]},
            }
        ]
    }
    with pytest.raises(EgressDenied):
        resolve_profiles(cfg_pf_redteam_no_local, profiles, allowed=False)

    cfg_pf_redteam_local = {
        "engines": [
            {
                "provider": "promptfoo",
                "enabled": True,
                "config": {"suites": ["redteam_pii"], "judge_profile_id": "ollama"},
            }
        ]
    }
    assert resolve_profiles(cfg_pf_redteam_local, profiles, allowed=False)["judge"].id == "ollama"

    # Engine plan hash and cache key invalidate on version override changes
    e1 = normalize_stage_engines({"engines": [{"provider": "deepeval", "version": "2.4.0"}]})
    e2 = normalize_stage_engines({"engines": [{"provider": "deepeval", "version": "2.4.1"}]})
    h1 = canonical_engine_plan_hash(e1)
    h2 = canonical_engine_plan_hash(e2)
    assert h1 != h2
    k1 = compute_cache_key("ws", "p", "dv", "c", "sha", "cfg", 1, True, "INTERNAL", {}, {}, engines_plan_sha256=h1)
    k2 = compute_cache_key("ws", "p", "dv", "c", "sha", "cfg", 1, True, "INTERNAL", {}, {}, engines_plan_sha256=h2)
    assert k1 != k2

    # Statistics primitives preserved
    assert quantize_six(Decimal("0.1234567")) == Decimal("0.123457")
    assert nearest_rank_percentile([Decimal("10"), Decimal("20"), Decimal("30")], 50) == "20.000000"


def test_observability_and_eval_view_schemas():
    default_obs = ObservabilitySettings()
    assert default_obs.provider == "none" and default_obs.enabled is False

    with pytest.raises(ValidationError, match="Cannot enable observability"):
        ObservabilitySettings(provider="none", enabled=True)

    with pytest.raises(ValidationError, match="requires base_url and credential_id"):
        ObservabilitySettings(provider="langfuse", enabled=True, base_url="https://cloud.langfuse.com")

    valid_obs = ObservabilitySettings(
        provider="langfuse",
        enabled=True,
        base_url="https://cloud.langfuse.com",
        credential_id=uuid4(),
        project_slug="demo-agent",
        emit_eval_scores=True,
        enable_trace_import=True,
    )
    assert valid_obs.project_slug == "demo-agent"

    req = ImportLangfuseTracesRequest(limit=10, tag="prod", max_score=Decimal("0.5"))
    assert req.limit == 10
    with pytest.raises(ValidationError):
        ImportLangfuseTracesRequest(limit=51)

    # PolicyInput rejects retired calibration override fields (extra="forbid")
    with pytest.raises(ValidationError):
        PolicyInput(
            expected_revision=1,
            enabled=True,
            block_warning=False,
            calibration_preset_overrides={"min_confidence": "0.9"},  # type: ignore[call-arg]
            rules=[],
        )

    # EvalCaseResultView projects engine_results_json from evidence_json["engine_results"]
    now = datetime.now(timezone.utc)
    case_view = EvalCaseResultView(
        id=str(uuid4()),
        created_at=now,
        workspace_id="ws",
        eval_run_id="run-1",
        case_id="case-1",
        input_hash="a" * 64,
        status="PASS",
        actual_output_artifact_id=None,
        metric_scores_json={"ExactMatch": Decimal("1"), "Faithfulness": Decimal("0.95")},
        actual_tools_json=None,
        latency_ms=Decimal("12.5"),
        tokens=100,
        cost_usd=Decimal("0.001"),
        failure_reason=None,
        evidence_json={
            "engine_results": {
                "deterministic": {"status": "PASS", "metrics": {"ExactMatch": "1.000000"}},
                "deepeval": {"status": "PASS", "metrics": {"Faithfulness": "0.950000"}},
            }
        },
        review_status="UNREVIEWED",
        external_trace_id="trace-abc",
        external_trace_url="https://cloud.langfuse.com/trace/trace-abc",
    )
    assert case_view.engine_results_json is not None
    assert set(case_view.engine_results_json.keys()) == {"deterministic", "deepeval"}
    assert case_view.engine_results_json["deepeval"].metrics["Faithfulness"] == Decimal("0.950000")

    run_view = EvalRunView(
        id=str(uuid4()),
        created_at=now,
        workspace_id="ws",
        project_id="proj",
        pipeline_run_id="pr-1",
        commit_sha="a" * 40,
        dataset_version_id="dv-1",
        prompt_version=None,
        evaluator_type="deterministic+deepeval",
        evaluator_version="1.0.0",
        eval_config_hash="b" * 64,
        model_config_json=None,
        env_fingerprint_json=None,
        trial_index=1,
        total_trials=1,
        metrics_json={"ExactMatch": Decimal("1")},
        p50_latency_ms=None,
        p95_latency_ms=None,
        prompt_tokens=None,
        completion_tokens=None,
        estimated_cost_usd=None,
        status="COMPLETED",
        failure_reason=None,
        report_sha256=None,
        engines_json=[
            {
                "provider": "deterministic",
                "version": "1.0.0",
                "version_source": "pinned_default",
                "status": "COMPLETED",
                "config_sha256": "c" * 64,
            }
        ],
        engine_versions_json={"deterministic": "1.0.0"},
    )
    assert run_view.engine_versions_json == {"deterministic": "1.0.0"}
    assert run_view.engines_json and run_view.engines_json[0].provider == "deterministic"
