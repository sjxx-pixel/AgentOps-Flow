"""Evaluation evidence digest projection, cache eligibility verification, and cached run materialization."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from app.core.db import scoped
from app.core.errors import ServiceError
from app.core.eval_policy import resolve_profiles
from app.domains.projects import require_operator
from app.models import (
    EvalCallRecord,
    EvalCaseResult,
    EvalRun,
    PipelineBlueprint,
    PipelineRun,
    QualityGatePolicy,
)

from .datasets import digest, one
from .dispatch import (
    FULL_SHA,
    bound_version,
    cache_key,
    eval_stage,
    evaluation_plan,
    execution_digest,
    needs_measurements,
    profiles_for,
    resolve_knowledge_binding,
    source_query,
)
from .egress import effective_external_llm
from .run_evidence import _six


def load_run(db, ctx, identifier: str) -> PipelineRun:
    return one(db, scoped(ctx, PipelineRun).where(PipelineRun.id == identifier))


# Only these immutable, redacted fields can be reused. Review state, artifacts,
# and resource consumption belong to the original Pipeline Run.
RUN_FIELDS = (
    "prompt_version",
    "evaluator_type",
    "evaluator_version",
    "eval_config_hash",
    "model_config_json",
    "env_fingerprint_json",
    "trial_index",
    "total_trials",
    "metrics_json",
    "trial_stats_json",
    "status",
    "failure_reason",
    "metric_registry_version",
    "sut_artifact_sha256",
    "engines_json",
    "engine_versions_json",
)
KNOWLEDGE_RUN_FIELDS = (
    "reference_knowledge_snapshot_id",
    "runtime_knowledge_snapshot_id",
    "retrieval_config_sha256",
)
CASE_FIELDS = (
    "case_id",
    "input_hash",
    "status",
    "derived_status",
    "metric_scores_json",
    "actual_tools_json",
    "failure_reason",
    "evidence_json",
    "trial_stats_json",
    "external_trace_id",
    "external_trace_url",
)
_EVIDENCE_CASE_FIELDS = (*CASE_FIELDS, "raw_evidence_artifact_id")
_CALL_RECORD_DIGEST_FIELDS = (
    "case_result_id",
    "trial_index",
    "call_role",
    "sequence_no",
    "model_profile_id",
    "model_name",
    "resolved_model_revision",
    "protocol",
    "status",
    "latency_ms",
    "prompt_tokens",
    "completion_tokens",
    "cost_usd",
    "request_sha256",
    "response_sha256",
    "error_code",
)


def _project(row, fields):
    return {
        field: (_six(val) if isinstance((val := getattr(row, field)), Decimal) else val)
        for field in fields
    }


project_fields = _project


def evidence_digest(row, cases, call_records=()):
    knowledge = _project(row, KNOWLEDGE_RUN_FIELDS)
    has_knowledge = any(value is not None for value in knowledge.values())
    payload = dict(
        version=3 if has_knowledge else 2,
        eval_run_id=row.id,
        pipeline_run_id=row.pipeline_run_id,
        report_sha256=row.report_sha256,
        cache_key=row.cache_key_sha256,
        origin=row.origin,
        trust_level=row.trust_level,
        integrity_status=row.integrity_status,
        wire_version=getattr(row, "wire_version", 1),
        execution_id=getattr(row, "execution_id", None),
        authoritative_config_sha256=getattr(row, "authoritative_config_sha256", None),
        evidence_manifest_sha256=getattr(row, "evidence_manifest_sha256", None),
        run=_project(row, RUN_FIELDS),
        cases=[
            _project(c, _EVIDENCE_CASE_FIELDS)
            for c in sorted(cases, key=lambda c: c.case_id)
        ],
        call_records=[
            _project(r, _CALL_RECORD_DIGEST_FIELDS)
            for r in sorted(
                call_records or (),
                key=lambda r: (r.trial_index, r.sequence_no, r.id),
            )
        ],
    )
    if has_knowledge:
        payload["knowledge"] = knowledge
    return digest(payload)


_KNOWLEDGE_STAGE_KEYS = (
    "reference_knowledge_snapshot_id",
    "runtime_knowledge_snapshot_id",
    "retrieval_config_sha256",
)


def _knowledge_stage_for_pipeline(
    db, ctx, pipeline: PipelineRun, explicit_stage: dict | None
) -> dict[str, Any]:
    """Resolve knowledge binding fields from explicit stage or the pipeline's Blueprint."""
    if explicit_stage:
        return dict(explicit_stage)
    blueprint = db.scalar(
        scoped(ctx, PipelineBlueprint).where(
            PipelineBlueprint.id == pipeline.blueprint_id,
            PipelineBlueprint.project_id == pipeline.project_id,
        )
    )
    bp_stage = eval_stage(blueprint.stage_config_json) if blueprint is not None else None
    if not isinstance(bp_stage, dict):
        return {}
    return {k: bp_stage[k] for k in _KNOWLEDGE_STAGE_KEYS if bp_stage.get(k) is not None}


def _attach_cache_evidence_if_eligible(
    db,
    ctx,
    state: Any,
    row: EvalRun,
    case_results: list[EvalCaseResult],
    persisted_calls: list[EvalCallRecord],
) -> None:
    """Attach verified cache key and evidence digest uniformly for eligible scheduled/attested runs."""
    pinned = state.pinned
    if not (
        row.status == "COMPLETED"
        and row.integrity_status == "VERIFIED"
        and state.pipeline.trigger_type not in {"REMEDIATION", "LOCAL_SDK"}
        and row.origin != "LOCAL_SDK"
        and pinned
        and pinned.get("cache_decision") == "MISS"
        and pinned.get("allow_cache") is True
        and pinned.get("cache_key_sha256")
        and (state.pipeline.eval_plan_json is None or state.pipeline.eval_plan_json == pinned)
    ):
        return
    blueprint = one(
        db,
        scoped(ctx, PipelineBlueprint).where(
            PipelineBlueprint.id == state.pipeline.blueprint_id,
            PipelineBlueprint.project_id == state.pipeline.project_id,
        ),
    )
    kb = resolve_knowledge_binding(
        db, ctx, state.pipeline.project_id, state.stage, state.pipeline.parameters_json
    )
    plan = evaluation_plan(
        ctx,
        state.version,
        state.owner,
        state.pipeline.commit_sha,
        state.stage,
        state.profiles,
        blueprint.stage_config_json,
        state.pipeline.parameters_json,
        sut_artifact_sha256=row.sut_artifact_sha256,
        knowledge_binding=kb,
        source_snapshot_id=getattr(state.pipeline, "source_snapshot_id", None),
    )
    if pinned["cache_key_sha256"] == plan["cache_key_sha256"]:
        row.cache_key_sha256 = plan["cache_key_sha256"]
        row.verified_evidence_sha256 = evidence_digest(row, case_results, persisted_calls)


def _knowledge_binding_matches_plan(kb: dict[str, Any], plan: dict[str, Any]) -> bool:
    for k_field in (
        "reference_knowledge_snapshot_id",
        "reference_knowledge_sha256",
        "reference_knowledge_authority_tier",
        "runtime_knowledge_snapshot_id",
        "runtime_knowledge_sha256",
        "runtime_knowledge_authority_tier",
        "retrieval_config_sha256",
    ):
        if kb.get(k_field) != plan.get(k_field):
            return False
    return bool(kb.get("knowledge_allow_external_llm", True)) == bool(
        plan.get("knowledge_allow_external_llm", True)
    )


def _verified_source(db, ctx, pipeline, version, owner, plan):
    if (
        plan.get("cache_decision") != "HIT"
        or plan.get("allow_cache") is not True
        or pipeline.trigger_type in {"REMEDIATION", "LOCAL_SDK"}
        or not FULL_SHA.fullmatch(pipeline.commit_sha or "")
        or pipeline.commit_sha != plan.get("commit_sha")
        or (
            (getattr(pipeline, "source_snapshot_id", None) is not None)
            != (plan.get("source_kind") == "SNAPSHOT" or bool(plan.get("source_snapshot_id")))
        )
        or (pipeline.eval_plan_json and pipeline.eval_plan_json != plan)
    ):
        return None
    blueprint = one(
        db,
        scoped(ctx, PipelineBlueprint).where(
            PipelineBlueprint.id == pipeline.blueprint_id,
            PipelineBlueprint.project_id == pipeline.project_id,
        ),
    )
    if execution_digest(blueprint.stage_config_json, pipeline.parameters_json) != plan.get(
        "execution_sha256"
    ):
        return None
    policy = one(
        db,
        scoped(ctx, QualityGatePolicy).where(
            QualityGatePolicy.id == pipeline.policy_id,
            QualityGatePolicy.project_id == pipeline.project_id,
        ),
    )
    if policy.enabled and needs_measurements(policy.rules_json):
        return None
    profiles = profiles_for(db, ctx)
    stage = eval_stage(blueprint.stage_config_json) or {}
    try:
        kb = resolve_knowledge_binding(
            db, ctx, pipeline.project_id, stage, pipeline.parameters_json
        )
        if not _knowledge_binding_matches_plan(kb, plan):
            return None
        if cache_key(ctx, version, owner, plan, profiles) != plan.get("cache_key_sha256"):
            return None
        source = db.scalar(
            source_query(ctx, pipeline.project_id, plan)
            .where(
                EvalRun.id == plan.get("cache_source_eval_run_id"),
                EvalRun.pipeline_run_id != pipeline.id,
                EvalRun.verified_evidence_sha256 == plan.get("cache_source_evidence_sha256"),
            )
            .execution_options(populate_existing=True)
        )
        if source is None:
            return None
        if plan.get("engines_explicit") and (
            (source.engine_versions_json or {}) != (plan.get("requested_engine_versions") or {})
        ):
            return None
        resolve_profiles(
            source.model_config_json or {},
            profiles,
            effective_external_llm(owner, kb, version),
        )
    except (KeyError, ValueError, ServiceError):
        return None
    results = list(
        db.scalars(
            scoped(ctx, EvalCaseResult)
            .where(EvalCaseResult.eval_run_id == source.id)
            .execution_options(populate_existing=True)
        )
    )
    calls = list(
        db.scalars(
            scoped(ctx, EvalCallRecord)
            .where(EvalCallRecord.eval_run_id == source.id)
            .execution_options(populate_existing=True)
        )
    )
    if (
        len(results) != version.case_count
        or evidence_digest(source, results, calls) != source.verified_evidence_sha256
    ):
        return None
    return source, results


def materialize_cached_run(db, ctx, pipeline_run_id, eval_plan) -> EvalRun:
    require_operator(ctx)
    pipeline = load_run(db, ctx, pipeline_run_id)
    version, owner = bound_version(db, ctx, pipeline.project_id, eval_plan["dataset_version_id"])
    verified = _verified_source(db, ctx, pipeline, version, owner, eval_plan)
    binding = dict(
        workspace_id=ctx.workspace_id,
        project_id=pipeline.project_id,
        pipeline_run_id=pipeline.id,
        dataset_version_id=version.id,
        commit_sha=pipeline.commit_sha,
    )
    query = scoped(ctx, EvalRun).where(
        EvalRun.pipeline_run_id == pipeline.id,
        EvalRun.dataset_version_id == version.id,
        EvalRun.origin == "CACHE",
    )
    if verified is not None:
        source, results = verified
        previous = db.scalar(
            query.where(
                EvalRun.evaluator_type == source.evaluator_type,
                EvalRun.eval_config_hash == source.eval_config_hash,
                EvalRun.trial_index == source.trial_index,
            )
        )
        if previous is None:
            row = EvalRun(
                **binding,
                **_project(source, RUN_FIELDS + KNOWLEDGE_RUN_FIELDS),
                cache_source_eval_run_id=source.id,
                origin="CACHE",
                trust_level=source.trust_level,
                integrity_status="VERIFIED",
                integrity_reasons_json=None,
            )
            db.add(row)
            db.flush()
            db.add_all(
                [
                    EvalCaseResult(
                        workspace_id=ctx.workspace_id,
                        eval_run_id=row.id,
                        **_project(c, CASE_FIELDS),
                        review_status="UNREVIEWED",
                    )
                    for c in results
                ]
            )
            db.flush()
            return row
        if previous.cache_source_eval_run_id == source.id:
            return previous

    error_hash = digest({"cache": "invalid", "pipeline_run_id": pipeline.id})
    previous = db.scalar(
        query.where(
            EvalRun.evaluator_type == "cached-evaluation",
            EvalRun.eval_config_hash == error_hash,
            EvalRun.failure_reason == "CACHE_SOURCE_INVALID",
            EvalRun.status == "ERROR",
        )
    )
    if previous:
        return previous
    kb_refs: dict[str, Any] = {}
    try:
        kb_stage = _knowledge_stage_for_pipeline(db, ctx, pipeline, None)
        kb = resolve_knowledge_binding(
            db, ctx, pipeline.project_id, kb_stage, pipeline.parameters_json
        )
        kb_refs = {
            "reference_knowledge_snapshot_id": kb.get("reference_knowledge_snapshot_id"),
            "runtime_knowledge_snapshot_id": kb.get("runtime_knowledge_snapshot_id"),
            "retrieval_config_sha256": kb.get("retrieval_config_sha256"),
        }
    except ServiceError:
        kb_refs = {}
    row = EvalRun(
        **binding,
        **kb_refs,
        evaluator_type="cached-evaluation",
        evaluator_version="1",
        eval_config_hash=error_hash,
        trial_index=1,
        total_trials=eval_plan["total_trials"],
        status="ERROR",
        failure_reason="CACHE_SOURCE_INVALID",
        origin="CACHE",
        trust_level="UNVERIFIED",
        integrity_status="FAILED",
        integrity_reasons_json=["CACHE_SOURCE_INVALID"],
    )
    db.add(row)
    db.flush()
    return row
