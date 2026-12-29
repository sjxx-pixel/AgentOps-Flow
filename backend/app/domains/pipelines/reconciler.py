from copy import deepcopy
from contextlib import nullcontext
from dataclasses import dataclass
import hashlib
from io import BytesIO
import logging
import re
from typing import Any
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm.exc import StaleDataError

from app.adapters.ci import (
    CIUnavailable,
    DispatchRejected,
    JenkinsAdapter,
    RemediationExecutionSpec,
    ReportTooLarge,
    UnknownOutcome,
)
from app.adapters.protocols import ExecutionRef, ExecutionSpec, RepoRef
from app.core.errors import ServiceError
from app.core.eval_policy import (
    EvalIngestionError,
    validate_attested_stage_policy,
)
from app.core.security_guards import controller_identity
from app.domains.deployments import releases as delivery_releases
from app.domains.deployments.releases import resolve_effective_automation_policy
from app.domains.evaluations.dispatch import (
    encode_repo_engines_plan_b64,
    eval_stage,
    parameters,
    plan_evaluation,
)
from app.domains.evaluations.metric_registry import validate_metric_ownership
from app.domains.evaluations.executions import (
    persist_issued_execution,
    prepare_execution_inputs,
    store_execution_inputs,
)
from app.domains.evaluations.runs import (
    pre_store_wire_v2_observations,
    resolve_run_eval_for_gate,
)
from app.domains.pipelines.authority import (
    authority_input_for,
    validate_execution_authority,
)
from app.domains.projects import (
    issue_grant,
    load_project,
    require_git_binding,
    resolve_snapshot_artifact_ref,
    stack_profile,
)
from app.domains.quality_gates.policy import evaluate_run_gate
from app.domains.quality_gates.reviews import (
    ensure_pending_review,
    resolve_review_triggers_for_decision,
    settle_pending_review_timeout_for_run,
)
from app.models import (
    Artifact,
    PipelineBlueprint,
    PipelineRun,
    Project,
    QualityGatePolicy,
    Workspace,
)
from app.models.base import utcnow
from app.schemas.blueprints import EvalStageConfig
from app.schemas.deployments import ReleaseCreate
from app.schemas.runs import StageView
from .journal import Journal, redactor_for
from .junit_parser import parse_junit
from .runs import VERIFICATION_STAGES, advance as advance, load_run, scoped, stages
from .state_machine import FINISHED

logger = logging.getLogger(__name__)
MAX_MISSED_OBSERVATIONS = 30
_OBSERVED_STATUSES = frozenset(
    {"QUEUED", "RUNNING", "SUCCESS", "UNSTABLE", "FAILURE", "ABORTED", "NOT_BUILT"}
)
_MAX_FAILURE_REASON_LEN = 500
_SECRET_INLINE_RE = re.compile(
    r"(?i)(?:bearer\s+[A-Za-z0-9._~+/=-]{6,}|(?:token|password|passwd|secret|api[_-]?key)\s*[:=]\s*\S+)"
)


def _sanitize_failure_reason(
    state: Any, ctx: Any, raw: object, fallback: str
) -> str:
    text = str(raw or "").strip()
    if text:
        try:
            if (
                state is not None
                and getattr(state, "sessions", None) is not None
                and getattr(state, "secrets", None) is not None
                and getattr(state, "artifacts", None) is not None
            ):
                text = redactor_for(state, ctx).redact(text)
        except Exception:
            text = ""
    if text:
        text = _SECRET_INLINE_RE.sub("********", text)
        text = "".join(ch if ch.isprintable() else " " for ch in text)
        text = " ".join(text.split())
    if not text:
        return fallback
    return text[:_MAX_FAILURE_REASON_LEN]


@dataclass(frozen=True)
class _PreDispatchPrep:
    pre_ver: int | None = None
    existing_expected_ver: int | None = None
    prepared_exec: Any = None
    stored_exec_artifact: Any = None
    aborted: bool = False


@dataclass(frozen=True)
class _RunContext:
    status: str
    cancel: bool
    token: str
    ref: ExecutionRef
    evaluation: dict[str, Any] | None
    eval_disabled_for_run: bool
    cache_hit: bool
    spec: ExecutionSpec | None = None


@dataclass(frozen=True)
class _TerminalArtifacts:
    raw_report: bytes
    report_failure_override: str | None
    summary: dict[str, Any] | None
    junit_artifact: tuple[Any, bool] | None
    eval_redactor: Any
    review_redactor: Any
    pre_stored_obs: dict[str, tuple[Any, str]] | None


def import_tests(state, ctx, ref):
    try:
        with state.ci.report(ctx, ref, "junit") as stream:
            raw = stream.read(32 * 1024 * 1024 + 1)
        summary = parse_junit(raw)
        content = redactor_for(state, ctx).redact(raw.decode("utf-8-sig")).encode()
    except (FileNotFoundError, ValueError):
        return None, None
    digest = hashlib.sha256(content).hexdigest()
    artifact = state.artifacts.put(ctx, BytesIO(content), digest)
    return summary, (artifact, content.lstrip().startswith(b"{"))


def sync_events(state, ctx, identifier, journal):
    with state.sessions() as db:
        run = load_run(db, ctx, identifier)
        final = run.status
        observations = [
            StageView.model_validate(row).model_dump(mode="json")
            for row in stages(db, ctx, identifier)
        ]
    for item in observations:
        if item["status"] != journal.stages.get(item["stage_key"], "PENDING"):
            journal.append(
                "stage_update",
                {k: item[k] for k in ("stage_key", "status", "started_at", "finished_at")},
            )
    if final in FINISHED:
        journal.append("done", {"status": final})


def _upstream_stage_failed(stage_rows, observed_stages) -> bool:
    ordinals = {row.stage_key: row.ordinal for row in stage_rows}
    eval_ordinal = ordinals.get("eval")
    if eval_ordinal is None:
        return False
    return any(
        s["status"] in {"FAILED", "ERROR"}
        and ordinals.get(s["stage_key"], eval_ordinal) < eval_ordinal
        for s in observed_stages
    )


def _validate_eval_stage_engines(config: dict[str, Any]) -> None:
    raw_eval_stage = eval_stage(config)
    if raw_eval_stage is None:
        return
    try:
        eval_cfg = EvalStageConfig.model_validate(raw_eval_stage)
        ownership: dict[str, list[str]] = {
            str(e.provider): e.metrics for e in eval_cfg.effective_engines() if e.metrics
        }
        if ownership:
            validate_metric_ownership(ownership)
    except (ValidationError, EvalIngestionError, ValueError) as exc:
        raise ServiceError(422, "VALIDATION_ERROR", str(exc)) from None


def _repo_dataset_eval_params(stage: dict[str, Any] | None) -> dict[str, str]:
    if stage is None:
        return {}
    params = {
        "AOF_EVAL_CONCURRENCY": str(stage["eval_concurrency"]),
        "AOF_EVAL_TRIALS": str(stage["total_trials"]),
        "AOF_EVAL_CACHE_ENABLED": "false",
        "AOF_EVAL_CACHE_HIT": "false",
        "AOF_EVAL_AGGREGATION_POLICY": stage["aggregation_policy"],
    }
    encoded = encode_repo_engines_plan_b64(stage)
    if encoded:
        params["AOF_EVAL_ENGINES_PLAN_B64"] = encoded
    return params


def _snapshot_dispatch_params(db, ctx, run: PipelineRun) -> dict[str, str]:
    if not run.source_snapshot_id:
        return {}
    issued = issue_grant(
        db,
        ctx,
        project_id=run.project_id,
        snapshot_id=run.source_snapshot_id,
        target_kind="PIPELINE_RUN",
        target_id=run.id,
    )
    return {
        "AOF_SOURCE_MODE": "SNAPSHOT",
        "AOF_SOURCE_SNAPSHOT_ID": run.source_snapshot_id,
        "AOF_WORKSPACE_ID": ctx.workspace_id,
        "AOF_SNAPSHOT_FETCH_TOKEN": issued.token,
    }


def _dispatch_spec(
    db, ctx, run, blueprint, *, state=None, prepared_exec=None, stored_exec_artifact=None
) -> ExecutionSpec:
    policy = db.scalars(
        scoped(ctx, QualityGatePolicy).where(
            QualityGatePolicy.id == run.policy_id,
            QualityGatePolicy.project_id == run.project_id,
        )
    ).one()
    config = blueprint.stage_config_json
    verification = run.trigger_type == "REMEDIATION"
    snapshot_params = _snapshot_dispatch_params(db, ctx, run)
    if not verification and (run.eval_plan_json or {}).get("eval_enabled") is False:
        run.eval_plan_json = {"eval_enabled": False}
        stage = eval_stage(config)
        evaluation_params = (
            {
                "AOF_EVAL_CONCURRENCY": "1",
                "AOF_EVAL_TRIALS": "1",
                "AOF_EVAL_CACHE_ENABLED": "false",
                "AOF_EVAL_CACHE_HIT": "false",
                "AOF_EVAL_SKIP": "true",
                "AOF_EVAL_AGGREGATION_POLICY": "strict-v1",
            }
            if stage is not None and blueprint.existing_jenkinsfile_mode == "GENERATED"
            else {}
        )
        params = {
            **run.parameters_json,
            **snapshot_params,
            **evaluation_params,
            "AOF_PIPELINE_RUN_ID": run.id,
        }
        return ExecutionSpec(run.project_id, run.commit_sha, blueprint.revision, params)
    if verification:
        # Disable lookup and worker caching without changing the pinned Blueprint.
        config = deepcopy(config)
        config["stages"] = [s for s in config["stages"] if s["key"] in VERIFICATION_STAGES]
        for stage in config["stages"]:
            if stage["key"] == "eval":
                stage["parameters"]["allow_cache"] = False
    _validate_eval_stage_engines(config)
    plan = plan_evaluation(
        db,
        ctx,
        run.project_id,
        run.commit_sha,
        config,
        policy.rules_json,
        parameters_json=run.parameters_json,
        blueprint_revision=blueprint.revision,
        gate_policy_revision=policy.revision,
        source_snapshot_id=run.source_snapshot_id,
    )
    if verification:
        plan.update(allow_cache=False, cache_decision="DISABLED")
        previous = run.eval_plan_json or {}
        for key in ("remediation_repo_url", "remediation_proposal_id"):
            if key in previous:
                plan[key] = previous[key]
    issued_execution = None
    stage = eval_stage(config)
    if (
        state is not None
        and stage is not None
        and stage.get("dataset_version_id")
        and plan.get("cache_decision") != "HIT"
        and stage.get("execution_mode") == "PLATFORM_ATTESTED"
    ):
        try:
            validate_attested_stage_policy(
                stage,
                existing_jenkinsfile=blueprint.existing_jenkinsfile_mode == "EXISTING",
                enabled=True,
            )
        except ValueError as exc:
            raise ServiceError(422, "VALIDATION_ERROR", str(exc)) from None
        verifier_key_id = getattr(state, "active_verifier_key_id", None)
        if prepared_exec is None:
            raise ServiceError(
                422,
                "VALIDATION_ERROR",
                "PLATFORM_ATTESTED execution inputs must be prepared before dispatch transaction",
            )
        issued_execution = persist_issued_execution(
            db,
            ctx,
            prepared_exec,
            execution_mode="PLATFORM_ATTESTED",
            verifier_key_id=verifier_key_id,
            stored_artifact=stored_exec_artifact,
            secret_provider=getattr(state, "secrets", None),
            allow_pre_dispatch=True,
        )
        run.execution_spec_sha256 = issued_execution.execution.authoritative_config_sha256
        plan["authoritative_execution_id"] = issued_execution.execution.id
    run.eval_plan_json = plan
    evaluation_params = parameters(
        db,
        ctx,
        run.project_id,
        config,
        eval_plan=plan,
        parameters_json=run.parameters_json,
        issued_execution=issued_execution,
        input_only=verification,
    )
    if not evaluation_params and blueprint.existing_jenkinsfile_mode == "GENERATED":
        # Repository-supplied datasets have no cache binding. Numeric worker
        # options must still be populated instead of Jenkins' empty strings.
        evaluation_params = _repo_dataset_eval_params(eval_stage(config))
    params = {
        **run.parameters_json,
        **snapshot_params,
        **evaluation_params,
        "AOF_PIPELINE_RUN_ID": run.id,
    }
    if verification:
        project = load_project(db, ctx, run.project_id)
        provider, url, _ = require_git_binding(project)
        candidate = plan.get("remediation_repo_url")
        if (provider == "local") != bool(candidate):
            raise ServiceError(422, "SOURCE_CHANGED", "Invalid verification checkout")
        return RemediationExecutionSpec(
            run.project_id,
            run.commit_sha,
            blueprint.revision,
            params,
            repository_url=candidate or url,
            stages=tuple(config["stages"]),
            stack=stack_profile(project).effective.model_dump(),
        )
    return ExecutionSpec(run.project_id, run.commit_sha, blueprint.revision, params)


def _prepare_pre_dispatch(state, ctx, identifier) -> _PreDispatchPrep:
    """Inspect EXISTING authority and prepare PLATFORM_ATTESTED inputs outside DB write tx."""
    existing_check: tuple[
        RepoRef | None,
        Any,
        str | None,
        str,
        int,
        str | None,
        Any,
    ] | None = None
    prepared_exec = None
    stored_exec_artifact = None
    pre_ver = None
    with state.sessions() as db:
        pre_run = load_run(db, ctx, identifier)
        if pre_run.status == "CREATED" and pre_run.cancel_requested_at is None:
            pre_project = load_project(db, ctx, pre_run.project_id)
            pre_ver = pre_run.version_no
            pre_bp = db.scalars(
                scoped(ctx, PipelineBlueprint).where(
                    PipelineBlueprint.id == pre_run.blueprint_id
                )
            ).one()
            if pre_run.source_snapshot_id is not None:
                if pre_bp.existing_jenkinsfile_mode == "EXISTING":
                    try:
                        _, snap_art_ref = resolve_snapshot_artifact_ref(
                            db, ctx, pre_run.project_id, pre_run.source_snapshot_id
                        )
                    except ServiceError:
                        snap_art_ref = None
                    existing_check = (
                        None,
                        authority_input_for(pre_bp),
                        pre_run.commit_sha,
                        pre_run.trigger_type,
                        pre_run.version_no,
                        pre_run.source_snapshot_id,
                        snap_art_ref,
                    )
            else:
                provider, url, _ = require_git_binding(pre_project)
                if pre_bp.existing_jenkinsfile_mode == "EXISTING":
                    existing_check = (
                        RepoRef(url, pre_project.credential_id, provider=provider),
                        authority_input_for(pre_bp),
                        pre_run.commit_sha,
                        pre_run.trigger_type,
                        pre_run.version_no,
                        None,
                        None,
                    )
            if pre_bp.existing_jenkinsfile_mode != "EXISTING":
                pre_stage = eval_stage(pre_bp.stage_config_json)
                if (
                    pre_stage is not None
                    and (pre_run.eval_plan_json or {}).get("eval_enabled") is not False
                    and pre_stage.get("dataset_version_id")
                    and pre_stage.get("execution_mode") == "PLATFORM_ATTESTED"
                ):
                    try:
                        prepared_exec = prepare_execution_inputs(
                            db,
                            ctx,
                            pre_run.id,
                            pre_stage["dataset_version_id"],
                            execution_mode="PLATFORM_ATTESTED",
                            allow_pre_dispatch=True,
                        )
                    except ServiceError:
                        prepared_exec = None
    if prepared_exec is not None:
        stored_exec_artifact = store_execution_inputs(
            ctx, prepared_exec, getattr(state, "artifacts", None)
        )
    if existing_check is not None:
        (
            repo_ref,
            auth_input,
            commit_sha,
            trigger_type,
            expected_ver,
            snap_id,
            snap_art_ref,
        ) = existing_check
        try:
            validate_execution_authority(
                getattr(state, "git", None),
                ctx,
                repo_ref,
                auth_input,
                commit_sha or "",
                allow_existing=trigger_type != "REMEDIATION",
                source_snapshot_id=snap_id,
                snapshot_artifact_ref=snap_art_ref,
                artifact_store=getattr(state, "artifacts", None),
            )
        except ServiceError as exc:
            if exc.status >= 500:
                raise CIUnavailable("Transient Git inspection failure") from exc
            reason = _sanitize_failure_reason(
                state, ctx, str(exc), "Untrusted execution authority"
            )
            with state.sessions.begin() as db:
                row = load_run(db, ctx, identifier)
                if row.status == "CREATED" and row.version_no == expected_ver:
                    advance(
                        db,
                        ctx,
                        row,
                        "ABORTED",
                        "untrusted_execution_authority",
                        failure_reason=reason,
                    )
            return _PreDispatchPrep(aborted=True)
    return _PreDispatchPrep(
        pre_ver=pre_ver,
        existing_expected_ver=existing_check[4] if existing_check is not None else None,
        prepared_exec=prepared_exec,
        stored_exec_artifact=stored_exec_artifact,
    )


def _claim_created_run(
    db, ctx, state, run: PipelineRun, blueprint: PipelineBlueprint, prep: _PreDispatchPrep, cancel: bool
) -> ExecutionSpec | None:
    """Validate dispatch preconditions and atomically claim CREATED -> TRIGGERING."""
    if cancel:
        advance(db, ctx, run, "ABORTED", "canceled_before_dispatch")
        return None
    if prep.existing_expected_ver is not None and run.version_no != prep.existing_expected_ver:
        return None
    if blueprint.existing_jenkinsfile_mode == "EXISTING":
        bp_cfg = blueprint.stage_config_json or {}
        pinned_sha = bp_cfg.get("commit_sha")
        pinned_snap = bp_cfg.get("source_snapshot_id")
        if (
            run.trigger_type == "REMEDIATION"
            or run.commit_sha != pinned_sha
            or pinned_snap != run.source_snapshot_id
        ):
            advance(
                db,
                ctx,
                run,
                "ABORTED",
                "untrusted_execution_authority",
                failure_reason="Repository Jenkinsfile differs from the pinned revision",
            )
            return None
    if prep.pre_ver is not None and run.version_no != prep.pre_ver:
        return None
    try:
        spec = _dispatch_spec(
            db,
            ctx,
            run,
            blueprint,
            state=state,
            prepared_exec=prep.prepared_exec,
            stored_exec_artifact=prep.stored_exec_artifact,
        )
    except ServiceError as exc:
        if exc.status not in (403, 404, 409, 422):
            raise
        # Workspace profiles or source snapshots can become unavailable after acceptance.
        reason = _sanitize_failure_reason(
            state, ctx, str(exc), "Evaluation binding rejected before dispatch"
        )
        advance(
            db,
            ctx,
            run,
            "ABORTED",
            "evaluation_binding_rejected",
            failure_reason=reason,
        )
        return None
    ws_settings = (
        db.scalar(
            select(Workspace.jenkins_settings_json).where(
                Workspace.id == ctx.workspace_id
            )
        )
        or {}
    )
    jenkins_url = ws_settings.get("url")
    if isinstance(state.ci, JenkinsAdapter) and not jenkins_url:
        raise CIUnavailable("Jenkins controller unconfigured")
    if jenkins_url:
        run.controller_identity_sha256 = controller_identity(jenkins_url)
    advance(db, ctx, run, "TRIGGERING", "dispatch_claim")
    return spec


def _claim_or_load_run(state, ctx, identifier, prep: _PreDispatchPrep) -> _RunContext | None:
    """Short DB write tx: settle overdue GATE_EVALUATING review, claim CREATED, or load active context."""
    with state.sessions.begin() as db:
        run = load_run(db, ctx, identifier)
        status = run.status
        if status in FINISHED:
            return None
        if status == "GATE_EVALUATING":
            settle_pending_review_timeout_for_run(db, ctx, run, on_run_transition=advance)
            return None
        cancel = run.cancel_requested_at is not None
        token = run.client_run_token
        ref = ExecutionRef(
            run.project_id,
            token,
            run.external_queue_id,
            run.external_build_number,
            controller_identity_sha256=run.controller_identity_sha256,
        )
        blueprint = db.scalars(
            scoped(ctx, PipelineBlueprint).where(PipelineBlueprint.id == run.blueprint_id)
        ).one()
        evaluation = eval_stage(blueprint.stage_config_json)
        eval_disabled_for_run = (run.eval_plan_json or {}).get("eval_enabled") is False
        cache_hit = (not eval_disabled_for_run) and (
            (run.eval_plan_json or {}).get("cache_decision") == "HIT"
        )
        spec: ExecutionSpec | None = None
        if status == "CREATED":
            spec = _claim_created_run(db, ctx, state, run, blueprint, prep, cancel)
            if spec is None:
                return None
        return _RunContext(
            status=status,
            cancel=cancel,
            token=token,
            ref=ref,
            evaluation=evaluation,
            eval_disabled_for_run=eval_disabled_for_run,
            cache_hit=cache_hit,
            spec=spec,
        )


def _submit_and_correlate(state, ctx, identifier, run_ctx: _RunContext) -> None:
    """Submit claimed CREATED run or reconcile TRIGGERING token outside DB tx, then advance to QUEUED."""
    if run_ctx.status == "CREATED":
        try:
            ref = state.ci.dispatch(ctx, run_ctx.spec, run_ctx.token)
        except UnknownOutcome:
            return
        except (DispatchRejected, CIUnavailable) as exc:
            reason = _sanitize_failure_reason(
                state, ctx, str(exc), "Submission rejected before execution"
            )
            with state.sessions.begin() as db:
                advance(
                    db,
                    ctx,
                    load_run(db, ctx, identifier),
                    "FAILED",
                    "dispatch_rejected_before_acceptance",
                    failure_reason=reason,
                )
            return
    else:
        found = state.ci.find(ctx, run_ctx.token)
        if found.status != "FOUND" or not found.ref:
            raise CIUnavailable("Unresolved submission")
        ref = found.ref
    with state.sessions.begin() as db:
        run = load_run(db, ctx, identifier)
        run.external_queue_id = ref.queue_id
        run.external_build_number = ref.build_number
        if ref.controller_identity_sha256 and not run.controller_identity_sha256:
            run.controller_identity_sha256 = ref.controller_identity_sha256
        run.queued_at = utcnow()
        advance(db, ctx, run, "QUEUED", "correlated_acceptance")


def _observe_and_sync_running(
    state, ctx, identifier, journal, run_ctx: _RunContext
) -> tuple[ExecutionRef, Any] | None:
    """Observe CI state, sync stages and logs, and return terminal (ref, snapshot) when finished."""
    snapshot = state.ci.observe(ctx, run_ctx.ref)
    ref = getattr(snapshot, "ref", run_ctx.ref)
    observed = snapshot.status
    if observed not in _OBSERVED_STATUSES:
        raise CIUnavailable("Unexpected observation")
    if run_ctx.cancel and observed in {"QUEUED", "RUNNING"}:
        state.ci.cancel(ctx, ref)
    if observed == "QUEUED":
        return None
    terminal = observed != "RUNNING"
    with state.sessions.begin() as db:
        run = load_run(db, ctx, identifier)
        run.external_build_number = ref.build_number
        if run.status == "QUEUED" and (
            ref.build_number or observed not in {"ABORTED", "NOT_BUILT"}
        ):
            run.started_at = snapshot.started_at
            advance(db, ctx, run, "RUNNING", "executable_observed")
        stage_rows = stages(db, ctx, identifier)
        upstream_failed_sync = _upstream_stage_failed(stage_rows, snapshot.stages)
        rows = {row.stage_key: row for row in stage_rows}
        for stage in snapshot.stages:
            row = rows.get(stage["stage_key"])
            if row and row.status in {"RUNNING", "PENDING"} and stage["status"] != "PENDING":
                row.status = (
                    "SKIPPED"
                    if upstream_failed_sync
                    and row.stage_key == "eval"
                    and stage["status"] == "FAILED"
                    else stage["status"]
                )
                row.started_at = row.started_at or stage.get("started_at")
                row.finished_at = stage.get("finished_at")
    sync_events(state, ctx, identifier, journal)
    if ref.build_number is not None:
        for _ in range(16 if terminal else 1):
            page = state.ci.logs(ctx, ref, journal.raw_offset)
            exhausted = page.next_cursor == journal.raw_offset
            journal.logs(state, ctx, page, final=terminal and exhausted)
            if exhausted:
                break
        else:
            return None
    return (ref, snapshot) if terminal else None


def _fetch_terminal_artifacts(
    state, ctx, ref: ExecutionRef, snapshot, run_ctx: _RunContext
) -> _TerminalArtifacts:
    """Fetch eval report, JUnit XML/JSON, and pre-store Wire v2 observations outside DB write tx."""
    raw_report = b""
    report_failure_override: str | None = None
    observed = snapshot.status
    snapshot_eval_failed = (not run_ctx.eval_disabled_for_run) and any(
        s["stage_key"] == "eval" and s["status"] in {"FAILED", "ERROR"}
        for s in snapshot.stages
    )
    should_fetch_eval = (
        not run_ctx.cache_hit
        and not run_ctx.eval_disabled_for_run
        and run_ctx.evaluation is not None
        and bool(ref.build_number)
        and (
            observed == "SUCCESS"
            or (observed in {"FAILURE", "UNSTABLE"} and snapshot_eval_failed)
        )
    )
    if should_fetch_eval:
        try:
            with state.ci.report(ctx, ref, "eval_report.json") as source:
                raw_report = source.read(32 * 1024**2 + 1)
        except ReportTooLarge:
            report_failure_override = "REPORT_TOO_LARGE"
        except (FileNotFoundError, ValueError):
            pass
    summary, junit_artifact = (
        import_tests(state, ctx, ref) if ref.build_number else (None, None)
    )
    eval_redactor = (
        redactor_for(state, ctx)
        if should_fetch_eval
        and run_ctx.evaluation is not None
        and run_ctx.evaluation.get("dataset_version_id")
        else None
    )
    review_redactor = eval_redactor if eval_redactor is not None else redactor_for(state, ctx)
    pre_stored_obs = pre_store_wire_v2_observations(
        ctx, raw_report, getattr(state, "artifacts", None), eval_redactor
    )
    return _TerminalArtifacts(
        raw_report=raw_report,
        report_failure_override=report_failure_override,
        summary=summary,
        junit_artifact=junit_artifact,
        eval_redactor=eval_redactor,
        review_redactor=review_redactor,
        pre_stored_obs=pre_stored_obs,
    )


def _settle_terminal_run(
    state,
    ctx,
    identifier: str,
    snapshot,
    run_ctx: _RunContext,
    artifacts: _TerminalArtifacts,
) -> bool:
    """Persist terminal artifacts, resolve EvalRun, evaluate gate/reviews, and advance PipelineRun.

    Returns True when the run pauses in GATE_EVALUATING awaiting human review.
    """
    observed = snapshot.status
    with state.sessions.begin() as db:
        run = load_run(db, ctx, identifier)
        run.finished_at = snapshot.finished_at
        run.test_summary_json = artifacts.summary
        if artifacts.junit_artifact:
            stored, is_json = artifacts.junit_artifact
            db.add(
                Artifact(
                    workspace_id=ctx.workspace_id,
                    project_id=run.project_id,
                    pipeline_run_id=identifier,
                    name="junit.json" if is_json else "junit.xml",
                    media_type="application/json" if is_json else "application/xml",
                    storage_key=stored.storage_key,
                    content_sha256=stored.sha256,
                    size_bytes=stored.size_bytes,
                )
            )
        stage_rows = stages(db, ctx, identifier)
        failures = {s["stage_key"] for s in snapshot.stages if s["status"] in {"FAILED", "ERROR"}}
        upstream_failed = _upstream_stage_failed(stage_rows, snapshot.stages)
        eval_disabled = run_ctx.eval_disabled_for_run or run_ctx.evaluation is None
        evaluator_failed = (not eval_disabled) and (not upstream_failed) and ("eval" in failures)
        if observed in {"ABORTED", "NOT_BUILT"}:
            advance(db, ctx, run, "ABORTED", observed)
            return False
        if observed in {"FAILURE", "UNSTABLE"} and not evaluator_failed:
            advance(db, ctx, run, "FAILED", observed)
            return False
        target = resolve_run_eval_for_gate(
            db,
            ctx,
            pipeline_run_id=identifier,
            eval_plan=run.eval_plan_json,
            stage=run_ctx.evaluation,
            eval_disabled_for_run=run_ctx.eval_disabled_for_run,
            cache_hit=run_ctx.cache_hit,
            raw_report=artifacts.raw_report,
            evaluator_failed=evaluator_failed,
            failure_override=artifacts.report_failure_override,
            redactor=artifacts.eval_redactor,
            verifier_keys=getattr(state, "eval_verifier_keys", None),
            artifact_store=getattr(state, "artifacts", None),
            pre_stored_artifacts=artifacts.pre_stored_obs,
            observability=getattr(state, "observability", None),
        )
        advance(db, ctx, run, "GATE_EVALUATING", observed)
        policy = db.scalars(
            scoped(ctx, QualityGatePolicy).where(QualityGatePolicy.id == run.policy_id)
        ).one()
        decision, next_status = evaluate_run_gate(
            db,
            ctx,
            run,
            policy,
            evaluator_failed,
            target,
            missing_report=(not eval_disabled) and target is None,
            eval_disabled=eval_disabled,
        )
        trigger_reasons, pending_cases = resolve_review_triggers_for_decision(
            db,
            ctx,
            policy=policy,
            decision=decision,
            eval_run=target,
            eval_disabled=eval_disabled,
            redactor=artifacts.review_redactor,
        )
        if trigger_reasons:
            ensure_pending_review(
                db,
                ctx,
                run=run,
                policy=policy,
                eval_run=target,
                trigger_reasons=trigger_reasons,
                pending_cases=pending_cases,
                redactor=artifacts.review_redactor,
            )
            return True
        db.add(decision)
        advance(db, ctx, run, next_status, decision.verdict)
        return False


def _one(state, ctx, identifier, journal):
    artifact_store = getattr(state, "artifacts", None)
    pub_scope = getattr(artifact_store, "publishing_scope", None)
    with pub_scope(ctx) if callable(pub_scope) else nullcontext():
        prep = _prepare_pre_dispatch(state, ctx, identifier)
        if prep.aborted:
            return
        run_ctx = _claim_or_load_run(state, ctx, identifier, prep)
    if run_ctx is None:
        return
    if run_ctx.status in ("CREATED", "TRIGGERING"):
        _submit_and_correlate(state, ctx, identifier, run_ctx)
        return
    observed = _observe_and_sync_running(state, ctx, identifier, journal, run_ctx)
    if observed is None:
        return
    ref, snapshot = observed
    with pub_scope(ctx) if callable(pub_scope) else nullcontext():
        artifacts = _fetch_terminal_artifacts(state, ctx, ref, snapshot, run_ctx)
        paused_for_review = _settle_terminal_run(
            state, ctx, identifier, snapshot, run_ctx, artifacts
        )
    if not paused_for_review and snapshot.status not in {"ABORTED", "NOT_BUILT"}:
        _maybe_auto_deploy(state, ctx, identifier)


def finalize_terminal_run(state, ctx, run_id: str) -> None:
    """Complete journal finalization (SSE done) and webhook auto-deploy after terminal transition (F21)."""
    journal = Journal(state.artifacts.root, ctx, run_id)
    try:
        journal.refresh()
        if not journal.done:
            sync_events(state, ctx, run_id, journal)
    except Exception:
        logger.warning("Failed to finalize SSE journal for run %s", run_id)
    _maybe_auto_deploy(state, ctx, run_id)


def _maybe_auto_deploy(state, ctx, run_id: str) -> None:
    with state.sessions() as db:
        run = db.scalar(scoped(ctx, PipelineRun).where(PipelineRun.id == run_id))
        if (
            run is None
            or run.trigger_type != "WEBHOOK"
            or run.status != "SUCCEEDED"
            or not run.automation_policy_sha256
        ):
            return
        project = db.scalar(
            select(Project).where(
                Project.workspace_id == ctx.workspace_id,
                Project.id == run.project_id,
            )
        )
        if project is None or project.status == "ARCHIVED" or not project.auto_deploy_environment_id:
            return
        _, _, default_branch = require_git_binding(project)
        expected_branch = project.webhook_branch_filter or default_branch
        if run.branch != expected_branch:
            return
        current_digest, effective_bp, env = resolve_effective_automation_policy(
            db, ctx, project
        )
        if (
            not current_digest
            or current_digest != run.automation_policy_sha256
            or effective_bp is None
            or effective_bp.id != run.blueprint_id
            or env is None
            or env.deploy_mode != "REPO_COMPOSE"
        ):
            return
        try:
            delivery_releases.create(
                db,
                ctx,
                run.project_id,
                ReleaseCreate(environment_id=UUID(env.id), pipeline_run_id=UUID(run.id)),
                f"auto-deploy-{run.id}",
                state.build_manifests,
                git=getattr(state, "git", None),
                automation_policy_sha256=run.automation_policy_sha256,
            )
        except Exception:
            logger.info("Skipped auto-deploy for run %s on busy or ineligible target", run.id)


def reconcile_pipelines(state, ctx) -> bool:
    """Reconcile active PipelineRuns (and unfinished SSE journals) for one workspace."""
    interrupted = False
    with state.sessions() as db:
        query = scoped(ctx, PipelineRun).with_only_columns(PipelineRun.id)
        if not state.recover_journals:
            query = query.where(PipelineRun.status.not_in(FINISHED))
        ids = db.scalars(query.order_by(PipelineRun.created_at, PipelineRun.id)).all()
    for identifier in ids:
        journal = Journal(state.artifacts.root, ctx, identifier)
        try:
            journal.refresh()
            if journal.done:
                continue
            try:
                _one(state, ctx, identifier, journal)
                if journal.errors:
                    journal.append(errors=0)
            except CIUnavailable:
                journal.append(errors=journal.errors + 1)
                if journal.errors >= MAX_MISSED_OBSERVATIONS:
                    with state.sessions.begin() as db:
                        advance(
                            db,
                            ctx,
                            load_run(db, ctx, identifier),
                            "SYNC_ERROR",
                            "exhausted_reconciliation",
                            failure_reason="Exhausted CI reconciliation retries",
                        )
            sync_events(state, ctx, identifier, journal)
        except StaleDataError:
            continue
        except Exception:
            logger.error("Pipeline reconciliation interrupted for run %s", identifier)
            interrupted = True
            continue
    return interrupted
