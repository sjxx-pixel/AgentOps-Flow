"""Unified evaluation report ingestion (manual, scheduled self-reported, and Wire v2 attested)."""

from __future__ import annotations

from dataclasses import asdict, dataclass, is_dataclass
from decimal import Decimal, ROUND_HALF_EVEN
import hashlib
from io import BytesIO
import json
from typing import Any
from urllib.parse import urlsplit

from fastapi.encoders import jsonable_encoder

from app.adapters.eval import (
    DEFAULT_EVAL_PROVIDER_REGISTRY,
    EgressDenied,
    EvalIngestionError,
    EvalReportIngestor,
    decode as decode_envelope,
)
from app.adapters.protocols import EngineExecutionPlan, EvalBinding
from app.core.attestation import AttestationError
from app.core.db import scoped
from app.core.errors import ServiceError
from app.core.eval_policy import UnknownModelProfile, evaluation_options, resolve_profiles
from app.domains.audit import append
from app.domains.projects import require_operator
from app.models import Artifact, EvalCallRecord, EvalCaseResult, EvalRun
from app.models.base import utcnow

from .datasets import case_rows, conflict, digest, invalid
from .dispatch import bound_version, profiles_for, resolve_knowledge_binding
from .egress import effective_external_llm
from .executions import (
    ACTIVE_PIPELINE_STATES,
    assert_execution_active,
    authoritative_stage_config,
    load_execution,
    verify_and_consume_execution,
)
from .run_cache import (
    _attach_cache_evidence_if_eligible,
    _knowledge_stage_for_pipeline,
    load_run,
    materialize_cached_run,
)
from .run_evidence import _valid_hex64, load_authoritative_source_maps
from .run_trials import aggregate

_RUN_REDACT_KEYS = (
    "prompt_version",
    "evaluator_type",
    "evaluator_version",
    "failure_reason",
    "model_config_json",
    "env_fingerprint_json",
    "integrity_reasons_json",
    "metrics_json",
    "trial_stats_json",
    "engines_json",
    "engine_versions_json",
)
_CASE_REDACT_KEYS = (
    "actual_tools_json",
    "failure_reason",
    "evidence_json",
    "metric_scores_json",
    "trial_stats_json",
)


def clean(value, redactor):
    if isinstance(value, str):
        return redactor.redact(value)
    if isinstance(value, list):
        return [clean(item, redactor) for item in value]
    if isinstance(value, dict):
        return {redactor.redact(k): clean(v, redactor) for k, v in value.items()}
    return value


def _safe_trace_url(ctx, trace_id: str | None, observability) -> str | None:
    if not trace_id or observability is None:
        return None
    fn = getattr(observability, "trace_url_for", None)
    if not callable(fn):
        return None
    try:
        url = fn(ctx, trace_id)
    except Exception:
        return None
    if not isinstance(url, str) or not url or len(url) > 512:
        return None
    parsed = urlsplit(url)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        return None
    return url


def _verify_profiles(
    stage, reported, profiles, allowed, pinned, *, require_explicit: bool = False
):
    expected = stage.get("model_config_json") or {}
    live = expected.get("mode") == "live"
    if live and reported.get("mode") != "live":
        raise ValueError("Scheduled live evaluation reported offline mode")
    selected = resolve_profiles(expected, profiles, allowed)
    reported_selected = (
        resolve_profiles(reported, profiles, allowed) if require_explicit else None
    )
    if not live:
        if require_explicit and (
            reported.get("mode") == "live"
            or bool(selected)
            or bool(reported_selected)
            or any(r in reported for r in ("target", "judge"))
        ):
            raise ValueError("Deterministic evaluation cannot bind live model configuration")
        return
    if require_explicit:
        if not selected:
            raise ValueError("Live evaluation requires at least one resolved model profile")
        if reported_selected != selected:
            raise ValueError("Scheduled live model role set mismatch")
        reported_roles = {r for r in ("target", "judge") if r in reported}
        if reported_roles != set(selected.keys()):
            raise ValueError("Scheduled live model role set mismatch")
    for role, profile in selected.items():
        identity = reported.get(role)
        if require_explicit:
            if (
                not isinstance(identity, dict)
                or identity.get("model") != profile.model
                or identity.get("profile_id") != profile.id
            ):
                raise ValueError("Scheduled live model identity missing or mismatched")
        identity = identity if isinstance(identity, dict) else None
        if (
            identity is None
            or (pinned and pinned.get("profile_ids", {}).get(role, profile.id) != profile.id)
            or (
                pinned
                and "model_sha256" in pinned
                and pinned["model_sha256"].get(role) != digest(profile.model)
            )
            or identity.get("model", profile.model) != profile.model
            or identity.get("profile_id", profile.id) != profile.id
            or reported.get(f"{role}_profile_id", profile.id) != profile.id
        ):
            raise ValueError("Scheduled model identity mismatch")


def _clear_provenance(data: dict[str, Any], default_origin: str, reasons: list[str]) -> None:
    """Reset all platform/attested provenance fields consistently on any rejection or conflict."""
    data["origin"] = default_origin
    data["trust_level"] = "UNVERIFIED"
    data["integrity_status"] = "FAILED"
    data["integrity_reasons_json"] = reasons
    data["wire_version"] = 1
    data["execution_id"] = None
    data["authoritative_config_sha256"] = None
    data["evidence_manifest_sha256"] = None
    data["verified_at"] = None
    data["sut_artifact_sha256"] = None


def _verify_pinned_fingerprints(report, stage: dict[str, Any], pinned: dict | None) -> None:
    """Enforce explicit blueprint/plan-pinned SUT digest during ingestion."""
    env_fp = (
        report.run.env_fingerprint_json
        if isinstance(report.run.env_fingerprint_json, dict)
        else {}
    )
    expected_sut = stage.get("sut_artifact_sha256") or (pinned or {}).get("sut_artifact_sha256")
    reported_sut = _valid_hex64(env_fp.get("sut_artifact_sha256"))
    if expected_sut and reported_sut != expected_sut:
        raise ValueError("Pinned SUT artifact digest mismatch")


def _resolve_expected_engine_plans(
    stage: dict[str, Any],
    pinned: dict[str, Any] | None,
    *,
    allow_external_llm: bool,
    profiles: dict[str, Any],
) -> tuple[EngineExecutionPlan, ...]:
    """Build expected EngineExecutionPlan tuples when explicit composed engines were configured."""
    has_local_llm = any(getattr(p, "is_local", False) for p in profiles.values())
    if stage.get("engines") is not None:
        return DEFAULT_EVAL_PROVIDER_REGISTRY.plan_stage(
            stage,
            allow_external_llm=allow_external_llm,
            has_local_llm=has_local_llm,
        )
    if pinned and pinned.get("engines_explicit") and isinstance(pinned.get("engines_plan"), list):
        plans: list[EngineExecutionPlan] = []
        for item in pinned["engines_plan"]:
            if not isinstance(item, dict):
                continue
            plans.append(
                EngineExecutionPlan(
                    provider=item["provider"],
                    requested_version=item.get("requested_version"),
                    resolved_version=item["resolved_version"],
                    version_source=item["version_source"],
                    metrics=tuple(item.get("metrics") or ()),
                    requires_llm=bool(item.get("requires_llm", False)),
                    config=dict(item.get("config") or {}),
                    config_sha256=item["config_sha256"],
                )
            )
        return tuple(plans)
    return ()


def _validate_scheduled_bindings(
    report,
    stage: dict[str, Any],
    version,
    pipeline,
    profiles,
    allow_external_llm: bool,
    pinned: dict | None,
    *,
    total_trials: int,
    expected_trial_index: int,
    require_explicit: bool,
) -> None:
    """Shared binding verification for both scheduled archive imports and direct attested submissions."""
    if (
        report.run.total_trials != total_trials
        or report.run.trial_index != expected_trial_index
        or stage.get("dataset_version_id", version.id) != version.id
    ):
        raise ValueError("Scheduled sampling or dataset mismatch")
    if stage and any(
        getattr(report.run, k) != stage[k]
        for k in ("evaluator_type", "eval_config_hash")
        if k in stage
    ):
        raise ValueError("Pinned evaluator mismatch")
    _verify_pinned_fingerprints(report, stage, pinned)
    _verify_profiles(
        stage,
        report.run.model_config_json or {},
        profiles,
        allow_external_llm,
        pinned,
        require_explicit=require_explicit,
    )
    if require_explicit:
        if not report.run.commit_sha or report.run.commit_sha != pipeline.commit_sha:
            raise ValueError("Commit mismatch")
    elif report.run.commit_sha and report.run.commit_sha != pipeline.commit_sha:
        raise ValueError("Commit mismatch")


def _encode_and_verify_artifacts(db, ctx, pipeline, report) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    data = jsonable_encoder(asdict(report.run), custom_encoder={Decimal: str})
    results = sorted(
        (jsonable_encoder(asdict(c), custom_encoder={Decimal: str}) for c in report.cases),
        key=lambda c: c["case_key"],
    )
    artifact_ids = {
        c["actual_output_artifact_id"] for c in results if c["actual_output_artifact_id"]
    }
    if artifact_ids:
        owned = db.scalars(
            scoped(ctx, Artifact).where(
                Artifact.project_id == pipeline.project_id,
                Artifact.pipeline_run_id == pipeline.id,
                Artifact.id.in_(artifact_ids),
            )
        )
        if {a.id for a in owned} != artifact_ids:
            raise ValueError("Invalid output artifact")
    return data, results


def _redact_run_payload(data: dict[str, Any], redactor) -> None:
    """Redact ALL externally supplied textual metadata and metric keys BEFORE persistence."""
    for key in _RUN_REDACT_KEYS:
        if key in data:
            data[key] = clean(data.get(key), redactor)


def _persist_case_results(
    db,
    ctx,
    eval_run_id: str,
    results: list[dict[str, Any]],
    members: dict[str, Any],
    redactor,
    *,
    raw_evidence_artifacts: dict[str, str] | None = None,
    observability=None,
) -> tuple[list[EvalCaseResult], dict[str, EvalCaseResult]]:
    case_results = []
    by_case_key: dict[str, EvalCaseResult] = {}
    for result in results:
        case_key = result.pop("case_key")
        result.pop("engine_results", None)
        member = members[case_key]
        for key in _CASE_REDACT_KEYS:
            if key in result:
                result[key] = clean(result[key], redactor)
        ext_trace_id = result.get("external_trace_id")
        if ext_trace_id:
            result["external_trace_url"] = _safe_trace_url(ctx, ext_trace_id, observability)
        else:
            result.setdefault("external_trace_url", None)
        raw_artifact_id = (raw_evidence_artifacts or {}).get(case_key)
        row = EvalCaseResult(
            workspace_id=ctx.workspace_id,
            eval_run_id=eval_run_id,
            case_id=member.id,
            review_status="UNREVIEWED",
            raw_evidence_artifact_id=raw_artifact_id,
            **result,
        )
        case_results.append(row)
        by_case_key[case_key] = row
    db.add_all(case_results)
    db.flush()
    return case_results, by_case_key


def _norm_dec6(val: Any) -> Decimal | None:
    if val is None or isinstance(val, bool):
        return None
    return Decimal(str(val)).quantize(Decimal("0.000001"), rounding=ROUND_HALF_EVEN)


def _persist_call_records(
    db,
    ctx,
    eval_run_id: str,
    call_records,
    case_results_by_key: dict[str, EvalCaseResult],
    redactor,
) -> list[EvalCallRecord]:
    rows: list[EvalCallRecord] = []
    for idx, rec in enumerate(call_records or ()):
        item = asdict(rec) if not isinstance(rec, dict) else dict(rec)
        case_key = item.pop("case_key", None)
        case_row = case_results_by_key.get(case_key) if case_key else None
        rows.append(
            EvalCallRecord(
                workspace_id=ctx.workspace_id,
                eval_run_id=eval_run_id,
                case_result_id=case_row.id if case_row else None,
                trial_index=item.get("trial_index", 1),
                call_role=item["call_role"],
                sequence_no=item.get("sequence_no", idx),
                model_profile_id=clean(item.get("model_profile_id"), redactor),
                model_name=clean(item.get("model_name"), redactor),
                resolved_model_revision=clean(item.get("resolved_model_revision"), redactor),
                protocol=clean(item.get("protocol"), redactor),
                status=item.get("status", "OK"),
                latency_ms=_norm_dec6(item.get("latency_ms")),
                prompt_tokens=item.get("prompt_tokens"),
                completion_tokens=item.get("completion_tokens"),
                cost_usd=_norm_dec6(item.get("cost_usd")),
                request_sha256=item.get("request_sha256"),
                response_sha256=item.get("response_sha256"),
                error_code=clean(item.get("error_code"), redactor),
            )
        )
    if rows:
        db.add_all(rows)
        db.flush()
    return rows


def store_observation_artifacts_outside_tx(
    ctx,
    observations,
    artifact_store,
    redactor,
) -> dict[str, tuple[Any, str]]:
    """Write immutable per-case raw observation blobs to ArtifactStore outside any DB write transaction."""
    if not artifact_store or not observations:
        return {}
    grouped: dict[str, list[dict[str, Any]]] = {}
    for obs in observations:
        if isinstance(obs, dict):
            raw_doc = dict(obs)
        elif is_dataclass(obs) and not isinstance(obs, type):
            raw_doc = asdict(obs)
        else:
            raise ValueError("Invalid observation record")
        doc = jsonable_encoder(raw_doc, custom_encoder={Decimal: str})
        key = raw_doc.get("case_key")
        if isinstance(key, str):
            grouped.setdefault(key, []).append(clean(doc, redactor))
    stored: dict[str, tuple[Any, str]] = {}
    for case_key, items in grouped.items():
        raw_bytes = json.dumps(items, sort_keys=True, ensure_ascii=False).encode("utf-8")
        sha = hashlib.sha256(raw_bytes).hexdigest()
        ref = artifact_store.put(ctx, BytesIO(raw_bytes), sha)
        stored[case_key] = (ref, f"eval-evidence-{sha[:16]}.json")
    return stored


def pre_store_wire_v2_observations(
    ctx,
    raw_report: bytes,
    artifact_store,
    redactor,
) -> dict[str, tuple[Any, str]] | None:
    """Decode Wire v2 attested observation blobs and store redacted artifacts outside DB tx."""
    if not raw_report or redactor is None or artifact_store is None:
        return None
    try:
        decoded_env = decode_envelope(raw_report)
        env_run = decoded_env.get("run")
        if (
            decoded_env.get("schema_version") == 2
            and decoded_env.get("observations")
            and isinstance(env_run, dict)
            and env_run.get("status") in ("COMPLETED", "ERROR")
            and isinstance(decoded_env.get("attestation"), dict)
        ):
            return store_observation_artifacts_outside_tx(
                ctx, decoded_env["observations"], artifact_store, redactor
            )
    except (ValueError, TypeError, UnicodeDecodeError, RecursionError):
        return None
    return None


def _persist_observation_artifact_rows(
    db,
    ctx,
    pipeline,
    stored_artifacts: dict[str, tuple[Any, str]],
) -> dict[str, str]:
    """Create Artifact ORM rows from pre-written ArtifactRefs inside the short DB commit tx."""
    if not stored_artifacts:
        return {}
    mapping: dict[str, str] = {}
    rows: list[tuple[str, Artifact]] = []
    for case_key, (ref, name) in stored_artifacts.items():
        art = Artifact(
            workspace_id=ctx.workspace_id,
            project_id=pipeline.project_id,
            pipeline_run_id=pipeline.id,
            name=name,
            media_type="application/json",
            storage_key=ref.storage_key,
            content_sha256=ref.sha256,
            size_bytes=ref.size_bytes,
        )
        db.add(art)
        rows.append((case_key, art))
    db.flush()
    for case_key, art in rows:
        mapping[case_key] = art.id
    return mapping


@dataclass
class _IngestionState:
    pipeline: Any
    version: Any
    owner: Any
    members: dict[str, Any]
    profiles: dict[str, Any]
    stage: dict[str, Any]
    knowledge_stage: dict[str, Any]
    pinned: dict[str, Any] | None
    stored_obs_artifacts: dict[str, tuple[Any, str]]
    can_rollback_for_io: bool = False
    data: dict[str, Any] | None = None
    results: list[dict[str, Any]] | None = None
    sha: str | None = None
    wire_version: int = 1
    call_records: tuple[Any, ...] = ()
    attested: bool = False
    execution_id: str | None = None
    manifest_sha256: str | None = None
    kb: dict[str, Any] | None = None


def _assert_no_existing_platform_run(db, ctx, pipeline_id: str, version_id: str) -> None:
    existing_platform = db.scalar(
        scoped(ctx, EvalRun).where(
            EvalRun.pipeline_run_id == pipeline_id,
            EvalRun.dataset_version_id == version_id,
            EvalRun.origin == "PLATFORM_RUNNER",
        )
    )
    if existing_platform is not None:
        raise AttestationError("EXECUTION_ALREADY_CONSUMED")


def _parse_and_validate_ingestion(
    db,
    ctx,
    state: _IngestionState,
    raw: bytes,
    binding: EvalBinding,
    *,
    scheduled: bool,
    direct_attested: bool,
    total_trials: int,
    expected_trial_index: int,
    expected_execution_id: str | None = None,
):
    """Parse report wire payload, validate engine/source bindings, and run pure aggregation."""
    if not state.version.case_count or state.version.case_count <= 0:
        raise ValueError("Dataset version has no cases")
    kb = state.kb
    if kb is None:
        kb = resolve_knowledge_binding(
            db, ctx, state.pipeline.project_id, state.knowledge_stage, state.pipeline.parameters_json
        )
        state.kb = kb
    effective_allow = effective_external_llm(state.owner, kb, state.version)
    expected_plans = _resolve_expected_engine_plans(
        state.stage,
        state.pinned,
        allow_external_llm=effective_allow,
        profiles=state.profiles,
    )
    ingestor = EvalReportIngestor(
        {k: digest(c.input_json) for k, c in state.members.items()},
        effective_allow,
        state.profiles,
    )
    report = ingestor.import_report(ctx, BytesIO(raw), binding, expected_plans=expected_plans)
    wire_version = report.schema_version
    if (
        direct_attested or (scheduled and state.stage.get("execution_mode") == "PLATFORM_ATTESTED")
    ) and wire_version != 2:
        raise AttestationError("WIRE_V2_REQUIRED")

    attested = (scheduled or direct_attested) and wire_version == 2
    if attested:
        auth_exec_id = (state.pinned or {}).get("authoritative_execution_id")
        reported_exec_id = (
            expected_execution_id
            if expected_execution_id is not None
            else (report.attestation.execution_id if report.attestation else None)
        )
        if auth_exec_id and reported_exec_id and reported_exec_id != auth_exec_id:
            raise AttestationError("EXECUTION_ID_MISMATCH")
        _assert_no_existing_platform_run(db, ctx, state.pipeline.id, state.version.id)

    if scheduled or direct_attested:
        _validate_scheduled_bindings(
            report,
            state.stage,
            state.version,
            state.pipeline,
            state.profiles,
            effective_allow,
            state.pinned,
            total_trials=total_trials,
            expected_trial_index=expected_trial_index,
            require_explicit=(wire_version == 2),
        )
    else:
        if state.stage and any(
            getattr(report.run, k) != state.stage[k]
            for k in ("evaluator_type", "eval_config_hash")
            if k in state.stage
        ):
            raise ValueError("Pinned evaluator mismatch")
        if state.stage:
            _verify_pinned_fingerprints(report, state.stage, None)
        if wire_version == 2:
            if not report.run.commit_sha or report.run.commit_sha != state.pipeline.commit_sha:
                raise ValueError("Commit mismatch")
        elif report.run.commit_sha and report.run.commit_sha != state.pipeline.commit_sha:
            raise ValueError("Commit mismatch")

    if attested and report.run.status not in ("COMPLETED", "ERROR"):
        raise AttestationError("REPORT_STATUS_NOT_COMPLETED")

    data, results = _encode_and_verify_artifacts(db, ctx, state.pipeline, report)
    sha = digest({"schema_version": wire_version, "run": data, "cases": results})
    call_records = report.call_records if attested else ()
    observations = report.observations if attested else ()
    ref_sources, _ = load_authoritative_source_maps(
        db, ctx, kb, project_id=state.pipeline.project_id, members=state.members
    )
    aggregate(
        data,
        results,
        state.members,
        state.version,
        strict_protected=(wire_version == 2),
        attested_authoritative=attested,
        call_records=call_records,
        observations=observations,
        knowledge_binding=kb,
        ref_sources=ref_sources,
    )
    state.data, state.results, state.sha = data, results, sha
    state.wire_version, state.attested, state.call_records = wire_version, attested, call_records
    return report


def _store_observations_outside_tx_if_needed(
    db,
    ctx,
    state: _IngestionState,
    report,
    *,
    artifact_store,
    redactor,
    execution_id: str | None = None,
) -> None:
    """Persist Wire v2 raw observation blobs outside any DB write transaction and reload rows."""
    if (
        not state.can_rollback_for_io
        or state.stored_obs_artifacts
        or artifact_store is None
        or not report.observations
        or db.dirty
        or db.new
        or db.deleted
    ):
        return
    db.rollback()
    state.stored_obs_artifacts = store_observation_artifacts_outside_tx(
        ctx, report.observations, artifact_store, redactor
    )
    if execution_id is not None:
        execution = load_execution(db, ctx, execution_id)
        state.pipeline = load_run(db, ctx, execution.pipeline_run_id)
        if state.pipeline.status not in ACTIVE_PIPELINE_STATES:
            raise conflict("Pipeline run is not active for attested evaluation submission")
        state.version, state.owner = bound_version(
            db, ctx, state.pipeline.project_id, execution.dataset_version_id
        )
        state.members = {row.case_key: row for row in case_rows(db, ctx, state.version.id)}
        assert_execution_active(db, ctx, execution)
        _assert_no_existing_platform_run(db, ctx, state.pipeline.id, state.version.id)
        return
    state.pipeline = load_run(db, ctx, state.pipeline.id)
    state.version, state.owner = bound_version(
        db, ctx, state.pipeline.project_id, state.version.id
    )
    state.members = {row.case_key: row for row in case_rows(db, ctx, state.version.id)}
    if state.pipeline.status not in ACTIVE_PIPELINE_STATES:
        raise AttestationError("PIPELINE_NOT_ACTIVE")
    _assert_no_existing_platform_run(db, ctx, state.pipeline.id, state.version.id)


def _apply_provenance_and_consume(
    db,
    ctx,
    state: _IngestionState,
    report,
    *,
    scheduled: bool,
    default_origin: str,
    verifier_keys,
    expected_authoritative_config_sha256: str | None,
) -> None:
    """Verify/consume single-use EvalExecution on attested runs and populate provenance fields."""
    assert state.data is not None
    if state.attested:
        exec_row, manifest_sha = verify_and_consume_execution(
            db,
            ctx,
            report,
            verifier_keys=verifier_keys,
            expected_pipeline_run_id=state.pipeline.id,
            expected_dataset_version_id=state.version.id,
            expected_authoritative_config_sha256=expected_authoritative_config_sha256,
        )
        state.data.update(
            origin="PLATFORM_RUNNER",
            trust_level="ATTESTED",
            integrity_status="VERIFIED",
            integrity_reasons_json=None,
            wire_version=2,
            execution_id=exec_row.id,
            authoritative_config_sha256=exec_row.authoritative_config_sha256,
            evidence_manifest_sha256=manifest_sha,
            verified_at=utcnow(),
        )
        state.execution_id, state.manifest_sha256 = exec_row.id, manifest_sha
        return

    trust_level = "SELF_REPORTED" if scheduled else "UNVERIFIED"
    integrity_status = "VERIFIED"
    integrity_reasons: list[str] | None = None
    if state.data.get("status") != "COMPLETED":
        trust_level, integrity_status = "UNVERIFIED", "FAILED"
        integrity_reasons = ["REPORT_STATUS_NOT_COMPLETED"]
    state.data.update(
        origin=default_origin,
        trust_level=trust_level,
        integrity_status=integrity_status,
        integrity_reasons_json=integrity_reasons,
        wire_version=state.wire_version,
        execution_id=None,
        authoritative_config_sha256=None,
        evidence_manifest_sha256=None,
        verified_at=None,
    )


def _ingest_valid_report(
    db,
    ctx,
    state: _IngestionState,
    raw: bytes,
    binding: EvalBinding,
    *,
    redactor,
    scheduled: bool,
    direct_attested: bool,
    default_origin: str,
    total_trials: int,
    expected_trial_index: int,
    verifier_keys,
    artifact_store,
    expected_execution_id: str | None = None,
    expected_authoritative_config_sha256: str | None = None,
) -> None:
    """Unified ingestion core: parse/validate/aggregate -> out-of-tx artifacts -> verify/consume."""
    report = _parse_and_validate_ingestion(
        db,
        ctx,
        state,
        raw,
        binding,
        scheduled=scheduled,
        direct_attested=direct_attested,
        total_trials=total_trials,
        expected_trial_index=expected_trial_index,
        expected_execution_id=expected_execution_id,
    )
    if state.attested:
        _store_observations_outside_tx_if_needed(
            db,
            ctx,
            state,
            report,
            artifact_store=artifact_store,
            redactor=redactor,
            execution_id=expected_execution_id,
        )
    _apply_provenance_and_consume(
        db,
        ctx,
        state,
        report,
        scheduled=scheduled,
        default_origin=default_origin,
        verifier_keys=verifier_keys,
        expected_authoritative_config_sha256=(
            expected_authoritative_config_sha256
            if direct_attested
            else state.pipeline.execution_spec_sha256
        ),
    )
    if scheduled or direct_attested:
        assert state.data is not None
        state.data["commit_sha"] = state.pipeline.commit_sha


def _persist_ingested_run(
    db,
    ctx,
    state: _IngestionState,
    redactor,
    *,
    allow_cache_attachment: bool,
    observability=None,
) -> EvalRun:
    """Persist EvalRun, observation artifacts, case results, call records, and attestation audit."""
    assert state.data is not None
    kb: dict[str, Any] = dict(state.kb) if state.kb else {}
    row = EvalRun(
        workspace_id=ctx.workspace_id,
        project_id=state.pipeline.project_id,
        report_sha256=state.sha,
        reference_knowledge_snapshot_id=kb.get("reference_knowledge_snapshot_id"),
        runtime_knowledge_snapshot_id=kb.get("runtime_knowledge_snapshot_id"),
        retrieval_config_sha256=kb.get("retrieval_config_sha256"),
        **state.data,
    )
    db.add(row)
    db.flush()
    raw_art_map = (
        _persist_observation_artifact_rows(db, ctx, state.pipeline, state.stored_obs_artifacts)
        if row.status in ("COMPLETED", "ERROR") and row.integrity_status == "VERIFIED"
        else {}
    )
    case_results, by_case_key = _persist_case_results(
        db,
        ctx,
        row.id,
        state.results or [],
        state.members,
        redactor,
        raw_evidence_artifacts=raw_art_map,
        observability=observability,
    )
    persisted_calls = _persist_call_records(
        db, ctx, row.id, state.call_records, by_case_key, redactor
    )
    if allow_cache_attachment:
        _attach_cache_evidence_if_eligible(db, ctx, state, row, case_results, persisted_calls)
    db.flush()
    if (
        state.attested
        and row.origin == "PLATFORM_RUNNER"
        and row.trust_level == "ATTESTED"
        and state.execution_id is not None
    ):
        append(
            db,
            ctx,
            "eval_run.attest",
            "eval_run",
            row.id,
            details={
                "execution_id": state.execution_id,
                "manifest_sha256": state.manifest_sha256,
                "trust_level": row.trust_level,
            },
        )
    return row


def _build_failed_ingestion_payload(
    *,
    exc: Exception,
    raw: bytes,
    binding: EvalBinding,
    pipeline,
    version,
    total_trials: int,
    default_origin: str,
    evaluator_failed: bool,
    failure_override: str | None,
    redactor,
) -> dict[str, Any]:
    """Construct fail-closed ERROR EvalRun payload while preserving canonical Fail-Closed codes."""
    att_failed = isinstance(exc, AttestationError)
    if failure_override:
        reason = failure_override
    elif isinstance(exc, EvalIngestionError):
        reason = exc.code
    elif att_failed:
        reason = "ATTESTATION_FAILED"
    elif not raw.strip() and not evaluator_failed:
        reason = "MISSING_REPORT"
    else:
        reason = "EVALUATOR_FAILURE"

    detail = clean(str(exc), redactor).strip()[:256]
    if att_failed or isinstance(exc, EvalIngestionError) or (
        reason == "EVALUATOR_FAILURE" and not evaluator_failed and not failure_override
    ):
        integrity_reasons = [reason, detail] if detail and detail != reason else [reason]
    else:
        integrity_reasons = [reason]

    data: dict[str, Any] = dict(
        pipeline_run_id=pipeline.id,
        dataset_version_id=version.id,
        trial_index=min(binding.trial_index, total_trials),
        total_trials=total_trials,
        evaluator_type="unified-json-import",
        evaluator_version="1",
        eval_config_hash=digest({"format": "unified-json", "version": 1}),
        status="ERROR",
        failure_reason=reason,
    )
    _clear_provenance(data, default_origin, integrity_reasons)
    return data


def _resolve_existing_import_run(
    db, ctx, state: _IngestionState, *, scheduled: bool, default_origin: str
) -> EvalRun | None:
    """Handle idempotent re-imports and scheduled archive conflicts on the report binding key."""
    assert state.data is not None
    data = state.data

    def _lookup():
        return db.scalar(
            scoped(ctx, EvalRun).where(
                *(
                    getattr(EvalRun, k) == data[k]
                    for k in (
                        "pipeline_run_id",
                        "dataset_version_id",
                        "origin",
                        "trial_index",
                        "evaluator_type",
                        "eval_config_hash",
                    )
                )
            )
        )

    existing = _lookup()
    if existing is None:
        return None
    if existing.report_sha256 == state.sha and existing.failure_reason == data.get("failure_reason"):
        return existing
    if not scheduled or not existing.report_sha256:
        raise conflict("Evaluation binding already imported")
    data.update(
        evaluator_type="scheduled-archive-conflict",
        status="ERROR",
        failure_reason="CONFLICTING_REPORT",
        metrics_json={},
    )
    _clear_provenance(data, default_origin, ["CONFLICTING_REPORT"])
    conflict_row = _lookup()
    if conflict_row is not None:
        return conflict_row
    state.sha, state.results, state.stored_obs_artifacts = None, [], {}
    state.call_records, state.attested = (), False
    state.execution_id, state.manifest_sha256 = None, None
    return None


def import_report(
    db,
    ctx,
    raw,
    binding: EvalBinding,
    redactor,
    *,
    scheduled=False,
    stage=None,
    evaluator_failed=False,
    eval_plan=None,
    failure_override: str | None = None,
    verifier_keys=None,
    artifact_store=None,
    pre_stored_artifacts=None,
    observability=None,
):
    """Ingest a manual, scheduled self-reported, or scheduled Wire v2 attested evaluation report."""
    require_operator(ctx)
    can_rollback_for_io = not (
        db.dirty or db.new or db.deleted or db.in_nested_transaction()
    )
    pipeline = load_run(db, ctx, binding.pipeline_run_id)
    version, owner = bound_version(db, ctx, pipeline.project_id, binding.dataset_version_id)
    explicit_stage = stage or {}
    knowledge_stage = _knowledge_stage_for_pipeline(db, ctx, pipeline, stage)
    total = evaluation_options(explicit_stage)["total_trials"]
    default_origin = "REPOSITORY_RUNNER" if scheduled else "MANUAL_IMPORT"
    state = _IngestionState(
        pipeline=pipeline,
        version=version,
        owner=owner,
        members={row.case_key: row for row in case_rows(db, ctx, version.id)},
        profiles=profiles_for(db, ctx),
        stage=explicit_stage,
        knowledge_stage=knowledge_stage,
        pinned=pipeline.eval_plan_json if eval_plan is None else eval_plan,
        stored_obs_artifacts=dict(pre_stored_artifacts) if pre_stored_artifacts else {},
        can_rollback_for_io=can_rollback_for_io,
    )
    try:
        state.kb = resolve_knowledge_binding(
            db, ctx, state.pipeline.project_id, state.knowledge_stage, state.pipeline.parameters_json
        )
        if scheduled and state.pipeline.status not in ACTIVE_PIPELINE_STATES:
            raise AttestationError("PIPELINE_NOT_ACTIVE")
        if failure_override:
            raise ValueError(failure_override)
        if evaluator_failed:
            raise ValueError("Evaluator failed")
        _ingest_valid_report(
            db,
            ctx,
            state,
            raw,
            binding,
            redactor=redactor,
            scheduled=scheduled,
            direct_attested=False,
            default_origin=default_origin,
            total_trials=total,
            expected_trial_index=explicit_stage.get("trial_index", 1),
            verifier_keys=verifier_keys,
            artifact_store=artifact_store,
        )
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError, ServiceError) as exc:
        if isinstance(exc, ServiceError) and not scheduled:
            raise
        if not scheduled and not isinstance(exc, EgressDenied):
            if isinstance(exc, UnknownModelProfile):
                raise invalid("Unknown model profile") from None
            if isinstance(exc, EvalIngestionError):
                raise invalid(str(exc)) from None
            raise invalid("Invalid evaluation report") from None
        effective_override = (
            exc.code if isinstance(exc, ServiceError) and not failure_override else failure_override
        )
        state.data = _build_failed_ingestion_payload(
            exc=exc,
            raw=raw,
            binding=binding,
            pipeline=state.pipeline,
            version=state.version,
            total_trials=total,
            default_origin=default_origin,
            evaluator_failed=evaluator_failed,
            failure_override=effective_override,
            redactor=redactor,
        )
        state.sha, state.results, state.stored_obs_artifacts = None, [], {}
        state.call_records, state.attested = (), False
        state.execution_id, state.manifest_sha256 = None, None
        if isinstance(exc, ServiceError):
            state.kb = None

    assert state.data is not None
    _redact_run_payload(state.data, redactor)
    existing = _resolve_existing_import_run(
        db, ctx, state, scheduled=scheduled, default_origin=default_origin
    )
    if existing is not None:
        return existing
    return _persist_ingested_run(
        db,
        ctx,
        state,
        redactor,
        allow_cache_attachment=scheduled,
        observability=observability,
    )


def import_attested_report(
    db,
    ctx,
    execution_id: str,
    raw: bytes,
    redactor,
    *,
    verifier_keys,
    artifact_store=None,
    pre_stored_artifacts=None,
    observability=None,
) -> EvalRun:
    """Strictly verify and ingest a signed Wire Protocol v2 report bound to a single-use EvalExecution."""
    require_operator(ctx)
    can_rollback_for_io = not (
        db.dirty or db.new or db.deleted or db.in_nested_transaction()
    )
    execution = load_execution(db, ctx, execution_id)
    pipeline = load_run(db, ctx, execution.pipeline_run_id)
    if pipeline.status not in ACTIVE_PIPELINE_STATES:
        raise conflict("Pipeline run is not active for attested evaluation submission")
    version, owner = bound_version(db, ctx, pipeline.project_id, execution.dataset_version_id)
    stage, expected_auth_cfg_sha = authoritative_stage_config(
        db, ctx, pipeline, version, requested_mode="PLATFORM_ATTESTED"
    )
    state = _IngestionState(
        pipeline=pipeline,
        version=version,
        owner=owner,
        members={row.case_key: row for row in case_rows(db, ctx, version.id)},
        profiles=profiles_for(db, ctx),
        stage=stage,
        knowledge_stage=dict(stage),
        pinned=pipeline.eval_plan_json,
        stored_obs_artifacts=dict(pre_stored_artifacts) if pre_stored_artifacts else {},
        can_rollback_for_io=can_rollback_for_io,
    )
    try:
        assert_execution_active(db, ctx, execution)
        envelope = decode_envelope(raw)
        if envelope["schema_version"] != 2:
            raise AttestationError("WIRE_V2_REQUIRED")
        if not isinstance(envelope.get("attestation"), dict) or not isinstance(
            envelope.get("run"), dict
        ):
            raise ValueError("Invalid Wire v2 envelope")
        if str(envelope["attestation"].get("execution_id", "")) != execution.id:
            raise AttestationError("EXECUTION_ID_MISMATCH")
        trial_index = envelope["run"].get("trial_index")
        if type(trial_index) is not int or trial_index < 1:
            raise ValueError("Invalid trial index")
        binding = EvalBinding(pipeline.id, version.id, trial_index)
        _ingest_valid_report(
            db,
            ctx,
            state,
            raw,
            binding,
            redactor=redactor,
            scheduled=True,
            direct_attested=True,
            default_origin="PLATFORM_RUNNER",
            total_trials=stage["total_trials"],
            expected_trial_index=stage.get("trial_index", 1),
            verifier_keys=verifier_keys,
            artifact_store=artifact_store,
            expected_execution_id=execution.id,
            expected_authoritative_config_sha256=expected_auth_cfg_sha,
        )
    except EgressDenied:
        raise invalid("EGRESS_DENIED") from None
    except EvalIngestionError as exc:
        raise invalid(str(exc)) from None
    except AttestationError as exc:
        code = str(exc)
        if code == "EXECUTION_EXPIRED":
            db.commit()
        if code in ("EXECUTION_ALREADY_CONSUMED", "EXECUTION_REVOKED", "EXECUTION_EXPIRED"):
            raise conflict(code) from None
        raise invalid(f"Attestation rejected: {code}") from None
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        raise invalid("Invalid attested evaluation report") from None

    assert state.data is not None
    _redact_run_payload(state.data, redactor)
    return _persist_ingested_run(
        db,
        ctx,
        state,
        redactor,
        allow_cache_attachment=True,
        observability=observability,
    )


def resolve_run_eval_for_gate(
    db,
    ctx,
    *,
    pipeline_run_id: str,
    eval_plan: dict | None,
    stage: dict | None,
    eval_disabled_for_run: bool,
    cache_hit: bool,
    raw_report: bytes,
    evaluator_failed: bool,
    failure_override: str | None,
    redactor,
    verifier_keys=None,
    artifact_store=None,
    pre_stored_artifacts=None,
    observability=None,
) -> EvalRun | None:
    """Resolve a PipelineRun's authoritative EvalRun (cache, verified attested match, or report ingestion)."""
    if eval_disabled_for_run:
        return None
    if cache_hit:
        return materialize_cached_run(db, ctx, pipeline_run_id, eval_plan)
    if stage is None or not stage.get("dataset_version_id"):
        return None
    auth_exec_id = (eval_plan or {}).get("authoritative_execution_id")
    attested_q = scoped(ctx, EvalRun).where(
        EvalRun.pipeline_run_id == pipeline_run_id,
        EvalRun.dataset_version_id == stage["dataset_version_id"],
        EvalRun.origin == "PLATFORM_RUNNER",
        EvalRun.trust_level == "ATTESTED",
        EvalRun.integrity_status == "VERIFIED",
        EvalRun.execution_id.is_not(None),
    )
    if auth_exec_id:
        attested_q = attested_q.where(EvalRun.execution_id == auth_exec_id)
    attested_matches = list(db.scalars(attested_q).all())
    if len(attested_matches) == 1:
        return attested_matches[0]
    binding = EvalBinding(
        pipeline_run_id,
        stage["dataset_version_id"],
        stage.get("trial_index", 1),
    )
    if len(attested_matches) > 1:
        return import_report(
            db,
            ctx,
            b"",
            binding,
            redactor,
            scheduled=True,
            stage=stage,
            evaluator_failed=True,
            eval_plan=eval_plan,
            failure_override="AMBIGUOUS_ATTESTED_EVALUATION",
            verifier_keys=verifier_keys,
            observability=observability,
        )
    return import_report(
        db,
        ctx,
        raw_report,
        binding,
        redactor,
        scheduled=True,
        stage=stage,
        evaluator_failed=evaluator_failed,
        eval_plan=eval_plan,
        failure_override=failure_override,
        verifier_keys=verifier_keys,
        artifact_store=artifact_store,
        pre_stored_artifacts=pre_stored_artifacts,
        observability=observability,
    )
