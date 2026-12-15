import base64
import re
from sqlalchemy import select

from app.core.eval_policy import (
    compute_cache_key,
    encoded_config,
    eval_stage,
    evaluation_options,
    resolve_profiles,
    validate_attested_stage_policy,
)
from app.core.db import scoped
from app.models import EvalDataset, EvalDatasetVersion, EvalRun, PipelineRun, Workspace
from app.schemas.governance import ModelSettings

from app.core.attestation import project_input_only_case_dict
from .datasets import canonical, case_rows, case_doc, digest, invalid, one
from .metric_registry import (
    METRIC_REGISTRY_VERSION,
    RESOURCE_METRICS,
    policy_requires_judge_calibration,
)

# Linux limits a single environment string to 128 KiB on the Developer worker.
MAX_INLINE_BYTES = 96 * 1024 - 128
FULL_SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")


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


def cache_key(ctx, version, owner, plan, profiles):
    public = {
        "stage_sha256": plan["stage_sha256"],
        "execution_sha256": plan["execution_sha256"],
        "metric_registry_version": METRIC_REGISTRY_VERSION,
    }
    if plan.get("sut_artifact_sha256"):
        public["sut_artifact_sha256"] = plan["sut_artifact_sha256"]
    if plan.get("judge_fingerprint_sha256"):
        public["judge_fingerprint_sha256"] = plan["judge_fingerprint_sha256"]
    prices = {}
    for role, identifier in plan["profile_ids"].items():
        profile = profiles[identifier]
        if not owner.allow_external_llm and not profile.is_local:
            raise ValueError("EGRESS_DENIED")
        public[role] = profile.model_dump(
            mode="json",
            exclude={
                "name",
                "credential_id",
                "input_cost_per_1m_usd",
                "output_cost_per_1m_usd",
            },
        )
        prices[role] = profile.model_dump(
            mode="json", include={"input_cost_per_1m_usd", "output_cost_per_1m_usd"}
        )
    return compute_cache_key(
        ctx.workspace_id,
        owner.project_id,
        version.id,
        version.content_sha256,
        plan["commit_sha"],
        plan["eval_config_hash"],
        plan["total_trials"],
        owner.allow_external_llm,
        owner.sensitivity_level,
        public,
        prices,
    )


def execution_digest(config, parameters_json):
    setup = next(
        (s["parameters"].get("script", "") for s in config["stages"]
         if s["key"] == "dependency_setup" and s["enabled"]),
        None,
    )
    params = {k: v for k, v in (parameters_json or {}).items() if not k.upper().startswith("AOF_")}
    return digest({"parameters": params, "dependency_setup": setup})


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
    judge_fingerprint_sha256: str | None = None,
):
    options = evaluation_options(stage)
    models = stage.get("model_config_json") or {}
    selected = resolve_profiles(models, profiles, owner.allow_external_llm)
    validate_attested_stage_policy(stage, enabled=True, selected_profiles=selected)
    resolved_sut = sut_artifact_sha256 or (
        stage.get("sut_artifact_sha256")
        if isinstance(stage.get("sut_artifact_sha256"), str)
        else None
    ) or (
        (parameters_json or {}).get("sut_artifact_sha256")
        if isinstance(parameters_json, dict)
        and isinstance((parameters_json or {}).get("sut_artifact_sha256"), str)
        else None
    )
    resolved_judge_fp = judge_fingerprint_sha256 or (
        stage.get("judge_fingerprint_sha256")
        if isinstance(stage.get("judge_fingerprint_sha256"), str)
        else None
    ) or (
        models.get("judge_fingerprint_sha256")
        if isinstance(models, dict)
        and isinstance(models.get("judge_fingerprint_sha256"), str)
        else None
    )
    is_attested = stage.get("execution_mode") == "PLATFORM_ATTESTED"
    needs_attested_sut = is_attested and not resolved_sut
    needs_attested_judge_fp = (
        is_attested and models.get("mode") == "live" and "judge" in selected and not resolved_judge_fp
    )
    cache_identity_incomplete = needs_attested_sut or needs_attested_judge_fp
    # Never put scripts, endpoints or credential data into PipelineRun.eval_plan_json.
    identity = {
        k: v
        for k, v in stage.items()
        if k not in (*options, "timeout_minutes", "dataset_version_id")
    }
    identity["aggregation_policy"] = options["aggregation_policy"]
    plan = dict(
        **options,
        dataset_version_id=version.id,
        commit_sha=commit_sha,
        stage_sha256=digest(identity),
        execution_sha256=execution_digest(config, parameters_json),
        model_sha256={role: digest(profile.model) for role, profile in selected.items()},
        eval_config_hash=stage.get("eval_config_hash"),
        profile_ids={role: profile.id for role, profile in selected.items()},
        sut_artifact_sha256=resolved_sut,
        judge_fingerprint_sha256=resolved_judge_fp,
        cache_identity_incomplete=cache_identity_incomplete,
        cache_decision="DISABLED",
        cache_key_sha256=None,
        cache_source_eval_run_id=None,
        cache_source_evidence_sha256=None,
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
            PipelineRun.trigger_type != "REMEDIATION",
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
    if plan["eval_config_hash"]:
        query = query.where(EvalRun.eval_config_hash == plan["eval_config_hash"])
    if plan.get("sut_artifact_sha256"):
        query = query.where(EvalRun.sut_artifact_sha256 == plan["sut_artifact_sha256"])
    else:
        query = query.where(EvalRun.sut_artifact_sha256.is_(None))
    if plan.get("judge_fingerprint_sha256"):
        query = query.where(
            EvalRun.judge_fingerprint_sha256 == plan["judge_fingerprint_sha256"]
        )
    else:
        query = query.where(EvalRun.judge_fingerprint_sha256.is_(None))
    return query.order_by(EvalRun.created_at.desc(), EvalRun.id.desc())


def needs_measurements(rules):
    return any(
        (r.get("metric") if isinstance(r, dict) else r.metric) in RESOURCE_METRICS
        for r in rules or ()
    )


def plan_evaluation(db, ctx, project_id, commit_sha, config, policy_rules, parameters_json=None) -> dict:
    try:
        stage = eval_stage(config)
        if not stage:
            return {}
        validate_attested_stage_policy(stage, enabled=True)
        if not stage.get("dataset_version_id"):
            return {}
        version, owner = bound_version(db, ctx, project_id, stage["dataset_version_id"])
        plan = evaluation_plan(
            ctx, version, owner, commit_sha, stage, profiles_for(db, ctx), config, parameters_json
        )
    except ValueError as exc:
        raise invalid(str(exc)) from None
    if not plan["allow_cache"]:
        return plan
    needs_judge_fp = (
        policy_requires_judge_calibration(policy_rules)
        and not plan.get("judge_fingerprint_sha256")
    )
    if (
        plan.get("cache_identity_incomplete")
        or needs_judge_fp
        or not plan["cache_key_sha256"]
        or needs_measurements(policy_rules)
    ):
        plan["cache_decision"] = "BYPASS"
        return plan
    source = db.scalar(source_query(ctx, project_id, plan).limit(1))
    if source is None:
        plan["cache_decision"] = "MISS"
    else:
        plan.update(
            cache_decision="HIT",
            cache_source_eval_run_id=source.id,
            cache_source_evidence_sha256=source.verified_evidence_sha256,
        )
    return plan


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
        hit = (eval_plan or {}).get("cache_decision") == "HIT"
        result = dict(
            AOF_TRIAL_INDEX=str(stage.get("trial_index", 1)),
            AOF_DATASET_VERSION_ID=version.id,
            AOF_ALLOW_EXTERNAL_LLM=str(owner.allow_external_llm).lower(),
            AOF_EVAL_CONCURRENCY=str(stage["eval_concurrency"]),
            AOF_EVAL_TRIALS=str(stage["total_trials"]),
            AOF_EVAL_CACHE_ENABLED=str(stage["allow_cache"]).lower(),
            AOF_EVAL_CACHE_HIT=str(hit).lower(),
            AOF_EVAL_AGGREGATION_POLICY=stage["aggregation_policy"],
        )
        profiles = profiles_for(db, ctx)
        if hit:
            current = evaluation_plan(
                ctx, version, owner, eval_plan["commit_sha"], stage, profiles, config, parameters_json
            )
            if (
                not stage["allow_cache"]
                or not current["cache_key_sha256"]
                or (current["cache_key_sha256"] != eval_plan["cache_key_sha256"])
            ):
                raise invalid("Invalid evaluation cache binding")
            return result
        models = stage.get("model_config_json") or {}
        selected = resolve_profiles(models, profiles, owner.allow_external_llm)
        validate_attested_stage_policy(stage, enabled=True, selected_profiles=selected)
        encoded = encoded_config(models, selected)
    except ValueError as exc:
        raise invalid(str(exc)) from None
    if len(encoded) > 128 * 1024 - 128:
        raise invalid("Model configuration exceeds the Jenkins inline parameter limit")
    if issued_execution is not None:
        # Artifact-backed delivery (A19) and/or PLATFORM_ATTESTED input-only isolation:
        # never inline expected answers into Jenkins build parameters when an execution
        # artifact token is issued.
        result["AOF_DATASET_DELIVERY_MODE"] = "ARTIFACT"
        result["AOF_WORKSPACE_ID"] = ctx.workspace_id
        result["AOF_EXECUTION_ID"] = issued_execution.execution.id
        result["AOF_EXECUTION_FETCH_TOKEN"] = issued_execution.input_fetch_token
        result["AOF_DATASET_INPUT_SHA256"] = issued_execution.execution.dataset_input_sha256
        result["AOF_DATASET_JSONL_B64"] = ""
    elif preflight and stage.get("execution_mode") == "PLATFORM_ATTESTED":
        # Preflight validates dataset/model bindings without rejecting >96 KiB datasets
        # that will be delivered via artifact-backed input-only execution on dispatch (A19).
        result["AOF_DATASET_DELIVERY_MODE"] = "PREFLIGHT"
    elif stage.get("execution_mode") == "PLATFORM_ATTESTED":
        raise invalid("PLATFORM_ATTESTED execution requires artifact-backed execution issuance")
    else:
        enforce_input_only = input_only or bool((eval_plan or {}).get("remediation_proposal_id"))
        payload = bytearray()
        for case in case_rows(db, ctx, version.id):
            doc = (
                project_input_only_case_dict(case_doc(case))
                if enforce_input_only
                else case_doc(case)
            )
            payload.extend(canonical(doc) + b"\n")
            if len(payload) > MAX_INLINE_BYTES:
                raise invalid("Dataset exceeds the Jenkins inline parameter limit")
        result["AOF_DATASET_DELIVERY_MODE"] = "INLINE"
        if enforce_input_only:
            result["AOF_DATASET_INPUT_ONLY"] = "true"
        result["AOF_DATASET_JSONL_B64"] = base64.b64encode(payload).decode("ascii")
    if encoded:
        result["AOF_EVAL_LLM_CONFIG_B64"] = encoded
    return result
