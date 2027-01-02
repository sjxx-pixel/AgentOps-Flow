"""Evaluation planning, cache key computation, and worker parameter dispatch."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import base64
import json
import re
from typing import Any
from uuid import UUID

from sqlalchemy import select

from app.adapters.eval import DEFAULT_EVAL_PROVIDER_REGISTRY
from app.adapters.protocols import EngineExecutionPlan
from app.core.attestation import project_input_only_case_dict
from app.core.db import scoped
from app.core.errors import ServiceError
from app.core.eval_policy import (
    canonical_engine_plan_hash,
    compute_cache_key,
    encoded_config,
    eval_stage as eval_stage,
    evaluation_options,
    normalize_stage_engines,
    resolve_profiles,
    validate_attested_stage_policy,
)
from app.domains.knowledge.authority import (
    validate_eval_knowledge_binding,
    verify_snapshot_integrity,
)
from app.models import (
    EvalDataset,
    EvalDatasetVersion,
    EvalRun,
    PipelineRun,
    Workspace,
)
from app.schemas.governance import ModelSettings

from .datasets import canonical, case_doc, case_rows, conflict, digest, invalid, one
from .egress import effective_external_llm as effective_external_llm
from .metric_registry import METRIC_REGISTRY_VERSION, RESOURCE_METRICS

# Linux limits a single environment string to 128 KiB on the Developer worker.
MAX_INLINE_BYTES = 96 * 1024 - 128
FULL_SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
HEX64 = re.compile(r"^[0-9a-f]{64}$")


def bound_version(db, ctx, project_id, identifier):
    version = one(
        db,
        scoped(ctx, EvalDatasetVersion)
        .where(EvalDatasetVersion.id == identifier)
        .execution_options(populate_existing=True),
    )
    owner = one(
        db,
        scoped(ctx, EvalDataset)
        .where(EvalDataset.id == version.dataset_id)
        .execution_options(populate_existing=True),
    )
    if owner.project_id != project_id:
        raise invalid("Dataset belongs to another project")
    return version, owner


def profiles_for(db, ctx):
    raw = db.scalar(
        select(Workspace.model_settings_json).where(Workspace.id == ctx.workspace_id)
    )
    return ModelSettings.model_validate(raw or {}).by_id


def _canonical_uuid(raw: object, field_name: str) -> str:
    try:
        text = str(raw)
        if str(UUID(text)) != text:
            raise ValueError
        return text
    except ValueError:
        raise ServiceError(422, "VALIDATION_ERROR", f"Invalid {field_name}") from None


def _resolve_stage_profiles(
    stage: dict[str, Any],
    normalized_engines: list[dict[str, Any]],
    profiles: dict[str, Any],
    allow_external_llm: bool,
):
    models = stage.get("model_config_json") or {}
    source: dict[str, Any] = dict(models) if isinstance(models, dict) else {}
    if stage.get("engines") is not None:
        source["engines"] = normalized_engines
    return resolve_profiles(source, profiles, allow_external_llm)


def _serialize_engine_plan(plan: EngineExecutionPlan) -> dict[str, Any]:
    """Serialize EngineExecutionPlan into JSON-native primitives (lists, not tuples)."""
    return {
        "provider": str(plan.provider),
        "requested_version": plan.requested_version,
        "resolved_version": plan.resolved_version,
        "version_source": str(plan.version_source),
        "metrics": list(plan.metrics),
        "requires_llm": bool(plan.requires_llm),
        "config": dict(plan.config),
        "config_sha256": plan.config_sha256,
    }


def _plan_uses_local_llm(
    plan: EngineExecutionPlan,
    selected: Mapping[str, Any],
    profiles: Mapping[str, Any],
    *,
    has_local_llm: bool,
) -> bool:
    if not plan.requires_llm:
        return False
    pid = plan.config.get("judge_profile_id")
    if isinstance(pid, str) and pid in profiles:
        return bool(getattr(profiles[pid], "is_local", False))
    judge_prof = selected.get("judge")
    if judge_prof is not None:
        return bool(getattr(judge_prof, "is_local", False))
    return has_local_llm


def encode_engines_plan_b64(
    engine_plans: Sequence[EngineExecutionPlan],
    *,
    selected: Mapping[str, Any] = {},
    profiles: Mapping[str, Any] = {},
    has_local_llm: bool = False,
) -> str:
    """Encode compiled EngineExecutionPlans into worker-ready AOF_EVAL_ENGINES_PLAN_B64 JSON."""
    if not engine_plans:
        return ""
    payload: list[dict[str, Any]] = []
    for plan in engine_plans:
        cfg = dict(plan.config)
        if plan.requires_llm:
            cfg["is_local_llm"] = _plan_uses_local_llm(
                plan, selected, profiles, has_local_llm=has_local_llm
            )
        payload.append(
            {
                "provider": str(plan.provider),
                "enabled": True,
                "version": plan.requested_version,
                "resolved_version": plan.resolved_version,
                "version_source": str(plan.version_source),
                "metrics": list(plan.metrics),
                "requires_llm": bool(plan.requires_llm),
                "config": cfg,
                "config_sha256": plan.config_sha256,
            }
        )
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )
    return base64.b64encode(raw).decode("ascii")


def encode_repo_engines_plan_b64(stage: dict[str, Any]) -> str:
    """Compile and encode AOF_EVAL_ENGINES_PLAN_B64 for repository-dataset runs."""
    if not normalize_stage_engines(stage):
        return ""
    plans = DEFAULT_EVAL_PROVIDER_REGISTRY.plan_stage(
        stage, allow_external_llm=True, has_local_llm=True
    )
    return encode_engines_plan_b64(plans)


def resolve_knowledge_binding(
    db, ctx, project_id, stage, parameters_json=None
) -> dict:
    """Resolve, integrity-verify, and validate optional KnowledgeSnapshot refs for Cache Key v2 & T1-T5 guards."""
    params = parameters_json if isinstance(parameters_json, dict) else {}
    ref_id = stage.get("reference_knowledge_snapshot_id") or params.get(
        "reference_knowledge_snapshot_id"
    )
    rt_id = stage.get("runtime_knowledge_snapshot_id") or params.get(
        "runtime_knowledge_snapshot_id"
    )
    explicit_ret_sha = stage.get("retrieval_config_sha256") or params.get(
        "retrieval_config_sha256"
    )
    if not ref_id and not rt_id and not explicit_ret_sha:
        return {}

    if explicit_ret_sha is not None and (
        not isinstance(explicit_ret_sha, str) or not HEX64.fullmatch(explicit_ret_sha)
    ):
        raise ServiceError(
            422, "VALIDATION_ERROR", "Invalid retrieval_config_sha256 (expected 64-char hex)"
        )

    ref_snap = None
    rt_snap = None
    if ref_id:
        ref_snap = verify_snapshot_integrity(
            db, ctx, _canonical_uuid(ref_id, "reference_knowledge_snapshot_id")
        )
    if rt_id:
        rt_snap = verify_snapshot_integrity(
            db, ctx, _canonical_uuid(rt_id, "runtime_knowledge_snapshot_id")
        )
    validate_eval_knowledge_binding(
        reference_snapshot=ref_snap,
        runtime_snapshot=rt_snap,
        project_id=project_id,
    )
    ret_sha = (
        explicit_ret_sha
        if explicit_ret_sha
        else (
            rt_snap.retrieval_config_sha256
            if rt_snap is not None
            else (ref_snap.retrieval_config_sha256 if ref_snap is not None else None)
        )
    )
    allow_external = (ref_snap.allow_external_llm if ref_snap is not None else True) and (
        rt_snap.allow_external_llm if rt_snap is not None else True
    )
    return {
        "reference_knowledge_snapshot_id": ref_snap.id if ref_snap else None,
        "reference_knowledge_sha256": ref_snap.content_sha256 if ref_snap else None,
        "reference_knowledge_authority_tier": ref_snap.authority_tier if ref_snap else None,
        "runtime_knowledge_snapshot_id": rt_snap.id if rt_snap else None,
        "runtime_knowledge_sha256": rt_snap.content_sha256 if rt_snap else None,
        "runtime_knowledge_authority_tier": rt_snap.authority_tier if rt_snap else None,
        "retrieval_config_sha256": ret_sha,
        "knowledge_allow_external_llm": allow_external,
    }


def cache_key(ctx, version, owner, plan, profiles):
    public = {
        "stage_sha256": plan["stage_sha256"],
        "execution_sha256": plan["execution_sha256"],
        "metric_registry_version": METRIC_REGISTRY_VERSION,
    }
    for key in (
        "sut_artifact_sha256",
        "reference_knowledge_sha256",
        "reference_knowledge_authority_tier",
        "runtime_knowledge_sha256",
        "runtime_knowledge_authority_tier",
        "retrieval_config_sha256",
    ):
        if plan.get(key):
            public[key] = plan[key]
    if plan.get("source_kind") == "SNAPSHOT" or plan.get("source_snapshot_id"):
        public["source_kind"] = "SNAPSHOT"
    approval_manifest = getattr(version, "approval_manifest_json", None)
    if isinstance(approval_manifest, dict) and approval_manifest.get("case_verification_specs"):
        public["verification_specs_sha256"] = digest(approval_manifest["case_verification_specs"])
    effective_allow_external = effective_external_llm(owner, plan, version)
    price_fields = {
        "billing_currency",
        "input_cost_per_1m",
        "output_cost_per_1m",
        "tiered_pricing_enabled",
        "off_peak_input_cost_per_1m",
        "off_peak_output_cost_per_1m",
        "peak_hours_window",
        "input_cost_per_1m_usd",
        "output_cost_per_1m_usd",
    }
    prices = {}
    for role, identifier in plan["profile_ids"].items():
        profile = profiles[identifier]
        if not effective_allow_external and not profile.is_local:
            raise ValueError("EGRESS_DENIED")
        public[role] = profile.model_dump(
            mode="json",
            exclude={"name", "credential_id", *price_fields},
        )
        prices[role] = profile.model_dump(mode="json", include=price_fields)
    return compute_cache_key(
        ctx.workspace_id,
        owner.project_id,
        version.id,
        version.content_sha256,
        plan["commit_sha"],
        plan["eval_config_hash"],
        plan["total_trials"],
        effective_allow_external,
        owner.sensitivity_level,
        public,
        prices,
        engines_plan_sha256=plan.get("engines_plan_sha256"),
    )


def execution_digest(config, parameters_json):
    setup = next(
        (
            s["parameters"].get("script", "")
            for s in config["stages"]
            if s["key"] == "dependency_setup" and s["enabled"]
        ),
        None,
    )
    params = {k: v for k, v in (parameters_json or {}).items() if not k.upper().startswith("AOF_")}
    return digest({"parameters": params, "dependency_setup": setup})


def _resolve_sut_sha(
    sut_artifact_sha256: str | None, stage: dict[str, Any], parameters_json: dict[str, Any] | None
) -> str | None:
    if sut_artifact_sha256:
        return sut_artifact_sha256
    if isinstance(stage.get("sut_artifact_sha256"), str):
        return stage["sut_artifact_sha256"]
    if isinstance(parameters_json, dict) and isinstance(
        parameters_json.get("sut_artifact_sha256"), str
    ):
        return parameters_json["sut_artifact_sha256"]
    return None


def evaluation_plan(
    ctx,
    version,
    owner,
    commit_sha,
    stage,
    profiles,
    config,
    parameters_json,
    *,
    sut_artifact_sha256: str | None = None,
    knowledge_binding: dict | None = None,
    blueprint_revision: int | None = None,
    gate_policy_revision: int | None = None,
    gate_policy_rules: list | None = None,
    source_snapshot_id: str | None = None,
):
    options = evaluation_options(stage)
    kb = knowledge_binding or {}
    approval_manifest = (
        version.approval_manifest_json
        if isinstance(getattr(version, "approval_manifest_json", None), dict)
        else {}
    )
    effective_allow_external = effective_external_llm(owner, kb, version)
    normalized_engines = normalize_stage_engines(stage)
    selected = _resolve_stage_profiles(stage, normalized_engines, profiles, effective_allow_external)
    validate_attested_stage_policy(stage, enabled=True, selected_profiles=selected)

    has_local_llm = any(getattr(p, "is_local", False) for p in profiles.values())
    engine_plans = (
        DEFAULT_EVAL_PROVIDER_REGISTRY.plan_stage(
            stage,
            allow_external_llm=effective_allow_external,
            has_local_llm=has_local_llm,
        )
        if normalized_engines
        else ()
    )
    engines_explicit = stage.get("engines") is not None
    engines_plan_sha = (
        canonical_engine_plan_hash(normalized_engines) if normalized_engines else None
    )
    resolved_sut = _resolve_sut_sha(sut_artifact_sha256, stage, parameters_json)
    cache_identity_incomplete = (
        stage.get("execution_mode") == "PLATFORM_ATTESTED" and not resolved_sut
    )
    # Never put scripts, endpoints or credential data into PipelineRun.eval_plan_json.
    identity = {
        k: v
        for k, v in stage.items()
        if k not in (*options, "timeout_minutes", "dataset_version_id")
    }
    identity["aggregation_policy"] = options["aggregation_policy"]
    manifest_sha = approval_manifest.get("manifest_sha256")
    playbook_refs = approval_manifest.get("playbook_refs") or []
    required_snaps = [
        sid
        for sid in (approval_manifest.get("knowledge_snapshot_ids") or ())
        if isinstance(sid, str)
    ]
    plan = dict(
        **options,
        dataset_version_id=version.id,
        dataset_content_sha256=version.content_sha256,
        dataset_approval_manifest_sha256=manifest_sha if isinstance(manifest_sha, str) else None,
        playbook_refs=playbook_refs if isinstance(playbook_refs, list) else [],
        required_knowledge_snapshot_ids=sorted(set(required_snaps)),
        blueprint_revision=blueprint_revision,
        gate_policy_revision=gate_policy_revision,
        gate_policy_rules_sha256=digest(gate_policy_rules) if gate_policy_rules is not None else None,
        commit_sha=commit_sha,
        stage_sha256=digest(identity),
        execution_sha256=execution_digest(config, parameters_json),
        model_sha256={role: digest(profile.model) for role, profile in selected.items()},
        eval_config_hash=stage.get("eval_config_hash"),
        profile_ids={role: profile.id for role, profile in selected.items()},
        sut_artifact_sha256=resolved_sut,
        engines_explicit=engines_explicit,
        engines_plan=[_serialize_engine_plan(p) for p in engine_plans],
        engines_plan_sha256=engines_plan_sha,
        requested_engine_versions={p.provider: p.resolved_version for p in engine_plans},
        **({k: v for k, v in kb.items()} if kb else {}),
        cache_identity_incomplete=cache_identity_incomplete,
        cache_decision="DISABLED",
        cache_key_sha256=None,
        cache_source_eval_run_id=None,
        cache_source_evidence_sha256=None,
    )
    if source_snapshot_id is not None:
        plan["source_kind"] = "SNAPSHOT"
        plan["source_snapshot_id"] = source_snapshot_id
    plan["evaluation_plan_sha256"] = digest(
        {
            k: v
            for k, v in plan.items()
            if k
            not in (
                "cache_decision",
                "cache_key_sha256",
                "cache_source_eval_run_id",
                "cache_source_evidence_sha256",
            )
        }
    )
    if (
        plan["allow_cache"]
        and not cache_identity_incomplete
        and FULL_SHA.fullmatch(commit_sha or "")
    ):
        plan["cache_key_sha256"] = cache_key(ctx, version, owner, plan, profiles)
    return plan


def source_query(ctx, project_id, plan):
    query = (
        scoped(ctx, EvalRun)
        .join(PipelineRun, PipelineRun.id == EvalRun.pipeline_run_id)
        .where(
            PipelineRun.workspace_id == ctx.workspace_id,
            PipelineRun.project_id == project_id,
            PipelineRun.trigger_type.notin_(("REMEDIATION", "LOCAL_SDK")),
            PipelineRun.commit_sha == plan["commit_sha"],
            EvalRun.project_id == project_id,
            EvalRun.dataset_version_id == plan["dataset_version_id"],
            EvalRun.commit_sha == plan["commit_sha"],
            EvalRun.total_trials == plan["total_trials"],
            EvalRun.cache_key_sha256 == plan["cache_key_sha256"],
            EvalRun.cache_key_sha256.is_not(None),
            EvalRun.status == "COMPLETED",
            EvalRun.origin.in_(("REPOSITORY_RUNNER", "PLATFORM_RUNNER")),
            EvalRun.trust_level.in_(("SELF_REPORTED", "OBSERVED", "ATTESTED")),
            EvalRun.integrity_status == "VERIFIED",
            EvalRun.cache_source_eval_run_id.is_(None),
            EvalRun.verified_evidence_sha256.is_not(None),
            EvalRun.report_sha256.is_not(None),
        )
    )
    if plan.get("source_kind") == "SNAPSHOT" or plan.get("source_snapshot_id"):
        query = query.where(PipelineRun.source_snapshot_id.is_not(None))
    else:
        query = query.where(PipelineRun.source_snapshot_id.is_(None))
    if plan["eval_config_hash"]:
        query = query.where(EvalRun.eval_config_hash == plan["eval_config_hash"])
    for field in (
        "sut_artifact_sha256",
        "reference_knowledge_snapshot_id",
        "runtime_knowledge_snapshot_id",
        "retrieval_config_sha256",
    ):
        col = getattr(EvalRun, field)
        query = query.where(col == plan[field]) if plan.get(field) else query.where(col.is_(None))
    return query.order_by(EvalRun.created_at.desc(), EvalRun.id.desc())


def needs_measurements(rules):
    return any(
        (r.get("metric") if isinstance(r, dict) else r.metric) in RESOURCE_METRICS
        for r in rules or ()
    )


def _reconcile_version_knowledge_snapshots(
    db, ctx, project_id: str, version, kb: dict | None
) -> dict:
    """Reconcile a published dataset version's referenced knowledge snapshots with run bindings."""
    manifest = (
        version.approval_manifest_json
        if isinstance(getattr(version, "approval_manifest_json", None), dict)
        else {}
    )
    req_snaps = sorted(
        {
            sid
            for sid in (manifest.get("knowledge_snapshot_ids") or ())
            if isinstance(sid, str)
        }
    )
    resolved_kb = dict(kb or {})
    if not req_snaps:
        return resolved_kb
    req_auth_snaps: list[str] = []
    for sid in req_snaps:
        snap = verify_snapshot_integrity(db, ctx, sid)
        if snap.project_id is not None and snap.project_id != project_id:
            raise ServiceError(
                422,
                "KNOWLEDGE_SCOPE_MISMATCH",
                f"Required KnowledgeSnapshot {sid} belongs to another project",
            )
        if not snap.allow_external_llm:
            resolved_kb["knowledge_allow_external_llm"] = False
        if snap.authority_tier in ("T1", "T2"):
            req_auth_snaps.append(sid)
    if len(req_auth_snaps) > 1:
        raise ServiceError(
            422,
            "MULTI_REFERENCE_SNAPSHOT_UNSUPPORTED",
            "This dataset version references multiple authoritative T1/T2 knowledge snapshots "
            f"({', '.join(req_auth_snaps)}); current evaluation execution supports binding one "
            "authoritative reference snapshot per run. Split cases by snapshot or publish single-snapshot versions.",
        )
    if len(req_auth_snaps) == 1:
        bound_ref = resolved_kb.get("reference_knowledge_snapshot_id")
        if not bound_ref:
            raise ServiceError(
                422,
                "KNOWLEDGE_BINDING_REQUIRED",
                f"Dataset version requires binding authoritative reference_knowledge_snapshot_id '{req_auth_snaps[0]}'",
            )
        if bound_ref != req_auth_snaps[0]:
            raise conflict(
                "Bound reference_knowledge_snapshot_id does not match the approved dataset version's authoritative knowledge snapshot"
            )
    return resolved_kb


def plan_evaluation(
    db,
    ctx,
    project_id,
    commit_sha,
    config,
    policy_rules,
    parameters_json=None,
    *,
    blueprint_revision: int | None = None,
    gate_policy_revision: int | None = None,
    source_snapshot_id: str | None = None,
) -> dict:
    try:
        stage = eval_stage(config)
        if not stage:
            return {}
        validate_attested_stage_policy(stage, enabled=True)
        if not stage.get("dataset_version_id"):
            return {}
        version, owner = bound_version(db, ctx, project_id, stage["dataset_version_id"])
        kb = resolve_knowledge_binding(db, ctx, project_id, stage, parameters_json)
        kb = _reconcile_version_knowledge_snapshots(db, ctx, project_id, version, kb)
        plan = evaluation_plan(
            ctx,
            version,
            owner,
            commit_sha,
            stage,
            profiles_for(db, ctx),
            config,
            parameters_json,
            knowledge_binding=kb,
            blueprint_revision=blueprint_revision,
            gate_policy_revision=gate_policy_revision,
            gate_policy_rules=list(policy_rules) if policy_rules is not None else None,
            source_snapshot_id=source_snapshot_id,
        )
    except ServiceError:
        raise
    except ValueError as exc:
        raise invalid(str(exc)) from None
    if not plan["allow_cache"]:
        return plan
    if (
        plan.get("cache_identity_incomplete")
        or not plan["cache_key_sha256"]
        or needs_measurements(policy_rules)
    ):
        plan["cache_decision"] = "BYPASS"
        return plan
    source = db.scalar(source_query(ctx, project_id, plan).limit(1))
    if source is not None and plan.get("engines_explicit"):
        expected_versions = plan.get("requested_engine_versions") or {}
        if (source.engine_versions_json or {}) != expected_versions:
            source = None
    if source is None:
        plan["cache_decision"] = "MISS"
    else:
        plan.update(
            cache_decision="HIT",
            cache_source_eval_run_id=source.id,
            cache_source_evidence_sha256=source.verified_evidence_sha256,
        )
    return plan


def _inline_dataset_payload(db, ctx, version_id: str, *, enforce_input_only: bool) -> str:
    payload = bytearray()
    for case in case_rows(db, ctx, version_id):
        doc = project_input_only_case_dict(case_doc(case)) if enforce_input_only else case_doc(case)
        payload.extend(canonical(doc) + b"\n")
        if len(payload) > MAX_INLINE_BYTES:
            raise invalid("Dataset exceeds the Jenkins inline parameter limit")
    return base64.b64encode(payload).decode("ascii")


def _attach_engines_plan_param(
    result: dict[str, str],
    stage: dict[str, Any],
    normalized_engines: list[dict[str, Any]],
    *,
    effective_allow_external: bool,
    has_local_llm: bool,
    profiles: Mapping[str, Any],
    selected: Mapping[str, Any] = {},
) -> None:
    if not normalized_engines:
        return
    engine_plans = DEFAULT_EVAL_PROVIDER_REGISTRY.plan_stage(
        stage,
        allow_external_llm=effective_allow_external,
        has_local_llm=has_local_llm,
    )
    engines_b64 = encode_engines_plan_b64(
        engine_plans,
        selected=selected,
        profiles=profiles,
        has_local_llm=has_local_llm,
    )
    if engines_b64:
        result["AOF_EVAL_ENGINES_PLAN_B64"] = engines_b64


def parameters(
    db,
    ctx,
    project_id,
    config,
    eval_plan=None,
    parameters_json=None,
    *,
    issued_execution=None,
    preflight: bool = False,
    input_only: bool = False,
):
    try:
        stage = eval_stage(config)
        if not stage:
            return {}
        validate_attested_stage_policy(stage, enabled=True)
        if not stage.get("dataset_version_id"):
            return {}
        version, owner = bound_version(db, ctx, project_id, stage["dataset_version_id"])
        kb = resolve_knowledge_binding(db, ctx, project_id, stage, parameters_json)
        kb = _reconcile_version_knowledge_snapshots(db, ctx, project_id, version, kb)
        hit = (eval_plan or {}).get("cache_decision") == "HIT"
        effective_allow_external = effective_external_llm(owner, kb, version)
        normalized_engines = normalize_stage_engines(stage)
        result = dict(
            AOF_TRIAL_INDEX=str(stage.get("trial_index", 1)),
            AOF_DATASET_VERSION_ID=version.id,
            AOF_ALLOW_EXTERNAL_LLM=str(effective_allow_external).lower(),
            AOF_EVAL_CONCURRENCY=str(stage["eval_concurrency"]),
            AOF_EVAL_TRIALS=str(stage["total_trials"]),
            AOF_EVAL_CACHE_ENABLED=str(stage["allow_cache"]).lower(),
            AOF_EVAL_CACHE_HIT=str(hit).lower(),
            AOF_EVAL_AGGREGATION_POLICY=stage["aggregation_policy"],
        )
        profiles = profiles_for(db, ctx)
        has_local_llm = any(getattr(p, "is_local", False) for p in profiles.values())
        if hit:
            current = evaluation_plan(
                ctx,
                version,
                owner,
                eval_plan["commit_sha"],
                stage,
                profiles,
                config,
                parameters_json,
                knowledge_binding=kb,
                source_snapshot_id=eval_plan.get("source_snapshot_id"),
            )
            if (
                not stage["allow_cache"]
                or not current["cache_key_sha256"]
                or (current["cache_key_sha256"] != eval_plan["cache_key_sha256"])
            ):
                raise invalid("Invalid evaluation cache binding")
            _attach_engines_plan_param(
                result,
                stage,
                normalized_engines,
                effective_allow_external=effective_allow_external,
                has_local_llm=has_local_llm,
                profiles=profiles,
            )
            return result
        models = stage.get("model_config_json") or {}
        selected = _resolve_stage_profiles(stage, normalized_engines, profiles, effective_allow_external)
        validate_attested_stage_policy(stage, enabled=True, selected_profiles=selected)
        _attach_engines_plan_param(
            result,
            stage,
            normalized_engines,
            effective_allow_external=effective_allow_external,
            has_local_llm=has_local_llm,
            profiles=profiles,
            selected=selected,
        )
        encoded = encoded_config(models, selected)
    except ValueError as exc:
        raise invalid(str(exc)) from None
    if len(encoded) > 128 * 1024 - 128:
        raise invalid("Model configuration exceeds the Jenkins inline parameter limit")
    if issued_execution is not None:
        result["AOF_DATASET_DELIVERY_MODE"] = "ARTIFACT"
        result["AOF_WORKSPACE_ID"] = ctx.workspace_id
        result["AOF_EXECUTION_ID"] = issued_execution.execution.id
        result["AOF_EXECUTION_FETCH_TOKEN"] = issued_execution.input_fetch_token
        result["AOF_DATASET_INPUT_SHA256"] = issued_execution.execution.dataset_input_sha256
        result["AOF_DATASET_JSONL_B64"] = ""
    elif preflight and stage.get("execution_mode") == "PLATFORM_ATTESTED":
        result["AOF_DATASET_DELIVERY_MODE"] = "PREFLIGHT"
    elif stage.get("execution_mode") == "PLATFORM_ATTESTED":
        raise invalid("PLATFORM_ATTESTED execution requires artifact-backed execution issuance")
    else:
        enforce_input_only = input_only or bool((eval_plan or {}).get("remediation_proposal_id"))
        result["AOF_DATASET_DELIVERY_MODE"] = "INLINE"
        if enforce_input_only:
            result["AOF_DATASET_INPUT_ONLY"] = "true"
        result["AOF_DATASET_JSONL_B64"] = _inline_dataset_payload(
            db, ctx, version.id, enforce_input_only=enforce_input_only
        )
    if encoded:
        result["AOF_EVAL_LLM_CONFIG_B64"] = encoded
    return result
