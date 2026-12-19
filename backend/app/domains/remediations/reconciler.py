"""Reconcile one workspace. External calls always run outside a Session."""

import logging
from datetime import timedelta

from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError
from starlette.datastructures import State

from app.adapters.protocols import (
    DiagnosticInput,
    EgressPolicy,
    PatchProposalInput,
    PreparedCandidate,
    RemediationGitProvider,
    RemediationLLMProvider,
    RepoRef,
)
from app.core.context import AccessContext
from app.core.errors import ServiceError
from app.core.eval_policy import eval_stage
from app.domains.audit import append
from app.domains.diagnostics import (
    assert_run_egress_allowed,
    resolve_profile_model_config,
)
from app.domains.evaluations.dispatch import FULL_SHA
from app.domains.quality_gates.policy import evaluate_run_gate as evaluate_gate
from app.domains.pipelines.journal import redactor_for
from app.domains.pipelines.runs import create_run_intent, load_run, scoped
from app.domains.pipelines.state_machine import FINISHED
from app.domains.projects import load_project, require_git_binding
from app.models import (
    EvalRun,
    GateWaiver,
    PipelineBlueprint,
    PipelineRun,
    QualityGateDecision,
    QualityGatePolicy,
    RemediationProposal,
)
from app.models.base import utcnow

from .patch_guard import validate_unified_diff
from .proposals import (
    checked_diff,
    config_hash,
    load_proposal,
    report_for,
    verification_inputs,
)
from .state_machine import transition

logger = logging.getLogger(__name__)


def _finish(
    db: Session,
    ctx: AccessContext,
    row: RemediationProposal,
    status: str,
    code: str | None = None,
) -> None:
    transition(row, status)
    row.failure_code = code
    append(db, ctx, f"remediation.{status.lower()}", "remediation_proposal", row.id)


def _fail(
    state: State, ctx: AccessContext, identifier: str, phase: str, code: str
) -> None:
    with state.sessions.begin() as db:
        row = load_proposal(db, ctx, identifier)
        if row.status != phase or row.verification_run_id:
            return
        if row.cancel_requested_at:
            _finish(db, ctx, row, "CANCELLED")
        else:
            _finish(db, ctx, row, "FAILED", code)


def _generate(state: State, ctx: AccessContext, identifier: str) -> None:
    with state.sessions.begin() as db:
        row = load_proposal(db, ctx, identifier)
        if row.status != "DRAFT":
            return
        if row.generation_started_at:
            # A lost worker may have sent a paid request. Never send it again.
            if row.generation_started_at < utcnow() - timedelta(minutes=15):
                _finish(db, ctx, row, "FAILED", "MODEL_OUTCOME_UNKNOWN")
            return
        row.generation_started_at = utcnow()
        append(db, ctx, "remediation.generate", "remediation_proposal", row.id)
        project = load_project(db, ctx, row.project_id)
        _, url, _ = require_git_binding(project)
        repo = RepoRef(url, project.credential_id)
        base, paths = row.base_commit_sha, tuple(row.source_paths_json)

    git: RemediationGitProvider = state.remediation_git
    try:
        files = git.read_source_files(ctx, repo, base, paths)
        if tuple(f.path for f in files) != paths:
            raise ServiceError(409, "SOURCE_CHANGED", "Source file mismatch")
        # Recheck after Git I/O, immediately before resolving model credentials.
        with state.sessions() as db:
            row = load_proposal(db, ctx, identifier)
            if row.status != "DRAFT":
                return
            report = report_for(db, ctx, row.diagnostic_report_id)
            assert_run_egress_allowed(db, ctx, row.source_run_id, report.eval_run_id)
            profile, config = resolve_profile_model_config(
                db, ctx, row.model_profile_id, secrets=state.secrets
            )
            if config_hash(config) != row.model_config_sha256:
                raise ServiceError(409, "SOURCE_CHANGED", "Model configuration changed")
            diagnostic = DiagnosticInput(
                report.facts_json,
                tuple(report.hypotheses_json + report.recommended_fixes_json),
            )
        redactor = redactor_for(state, ctx)
        model: RemediationLLMProvider = state.llm.configured(config, redactor)
    except ServiceError as exc:
        _fail(state, ctx, identifier, "DRAFT", exc.code)
        return
    except (OSError, ValueError):
        _fail(state, ctx, identifier, "DRAFT", "GENERATION_INPUT_UNAVAILABLE")
        return
    try:
        output = model.propose_patch(
            ctx,
            PatchProposalInput(profile, base, diagnostic, files),
            EgressPolicy("model", True),
        )
    except Exception as exc:
        logger.warning(
            "Remediation patch generation failed: proposal_id=%s correlation_id=%s error_type=%s code=%s",
            identifier,
            ctx.correlation_id,
            type(exc).__name__,
            exc.code if isinstance(exc, ServiceError) else None,
        )
        _fail(state, ctx, identifier, "DRAFT", "MODEL_OUTCOME_UNKNOWN")
        return
    try:
        patch = validate_unified_diff(
            output.patch_unified_diff,
            allowed_source_paths=set(paths),
            redactor=redactor,
        )
    except ServiceError:
        _fail(state, ctx, identifier, "DRAFT", "PATCH_REJECTED")
        return
    with state.sessions.begin() as db:
        row = load_proposal(db, ctx, identifier)
        if row.status == "DRAFT":
            row.patch_unified_diff = patch.normalized_diff
            row.patch_sha256 = patch.patch_sha256
            row.touched_files_json = list(patch.touched_files)
            row.summary = redactor.redact(output.summary)[:2000]
            _finish(db, ctx, row, "PROPOSED")


def _link_run(
    db: Session,
    ctx: AccessContext,
    row: RemediationProposal,
    candidate: PreparedCandidate,
    repo: RepoRef,
) -> None:
    project = load_project(db, ctx, row.project_id, lock=True)
    provider, url, _ = require_git_binding(project)
    if (
        project.status == "ARCHIVED"
        or RepoRef(url, project.credential_id) != repo
        or candidate.branch_name != row.proposal_branch
        or not FULL_SHA.fullmatch(candidate.commit_sha)
        or candidate.commit_sha == row.base_commit_sha
        or (
            row.candidate_commit_sha
            and row.candidate_commit_sha != candidate.commit_sha
        )
        or set(candidate.touched_files) != set(row.touched_files_json or ())
        or (provider == "local") != bool(candidate.repo_path)
    ):
        raise ServiceError(409, "SOURCE_CHANGED", "Unexpected verification candidate")
    blueprint, policy = verification_inputs(db, ctx, row)
    source_run = load_run(db, ctx, row.source_run_id)
    row.replay_policy_id = source_run.policy_id
    run = create_run_intent(
        db,
        ctx,
        project,
        blueprint,
        operation="remediation.verification_run",
        trigger_type="REMEDIATION",
        branch=candidate.branch_name,
        commit_sha=candidate.commit_sha,
        parameters={},
        eval_plan={
            "remediation_proposal_id": row.id,
            "remediation_repo_url": candidate.repo_path,
            "source_baseline_eval_run_id": source_run.baseline_eval_run_id,
            "allow_cache": False,
        },
        policy=policy,
    )
    row.verification_run_id = run.id
    row.candidate_commit_sha = candidate.commit_sha


def _prepare(state: State, ctx: AccessContext, identifier: str) -> None:
    with state.sessions.begin() as db:
        row = load_proposal(db, ctx, identifier)
        if row.status != "VERIFYING" or row.verification_run_id:
            return
        if row.cancel_requested_at:
            _finish(db, ctx, row, "CANCELLED")
            return
        verification_inputs(db, ctx, row)
        project = load_project(db, ctx, row.project_id)
        provider, url, _ = require_git_binding(project)
        repo = RepoRef(url, project.credential_id)
        local = provider == "local"
        token, commit = row.preparation_token, row.candidate_commit_sha
        base, branch = row.base_commit_sha, row.proposal_branch
        diff = checked_diff(row, redactor_for(state, ctx))
    git: RemediationGitProvider = state.remediation_git
    if local and token:
        candidate = git.prepare_local_candidate(
            ctx,
            repo,
            base_commit_sha=base,
            branch_name=branch,
            patch_unified_diff=diff,
            preparation_token=token,
        )
    elif not local and commit:
        candidate = git.verify_remote_candidate(
            ctx,
            repo,
            base_commit_sha=base,
            branch_name=branch,
            patch_unified_diff=diff,
            commit_sha=commit,
        )
    else:
        raise ServiceError(409, "SOURCE_CHANGED", "Missing candidate binding")
    with state.sessions.begin() as db:
        row = load_proposal(db, ctx, identifier)
        if row.status != "VERIFYING" or row.verification_run_id:
            return
        if row.cancel_requested_at:
            _finish(db, ctx, row, "CANCELLED")
        else:
            _link_run(db, ctx, row, candidate, repo)


def _evaluate_dual_mode(
    db: Session,
    ctx: AccessContext,
    row: RemediationProposal,
    run: PipelineRun,
    decision: QualityGateDecision,
    evaluation: EvalRun,
) -> tuple[str, str | None]:
    """Execute REGRESSION_REPLAY (with historical source Baseline) & CURRENT_POLICY_VERIFICATION (F18, F19)."""
    mode = getattr(row, "verification_mode", "DUAL_MODE") or "DUAL_MODE"
    source_run = load_run(db, ctx, row.source_run_id)
    plan = run.eval_plan_json or {}
    source_baseline_id = (
        plan["source_baseline_eval_run_id"]
        if "source_baseline_eval_run_id" in plan
        else source_run.baseline_eval_run_id
    )
    replay_policy_id = row.replay_policy_id or source_run.policy_id
    replay_policy = db.scalar(
        scoped(ctx, QualityGatePolicy).where(
            QualityGatePolicy.id == replay_policy_id,
            QualityGatePolicy.project_id == row.project_id,
        )
    )
    verdict = decision.verdict
    replay_executed = False
    replay_verdict = "NOT_EXECUTED"
    replay_classification: str | None = None

    if mode in ("REGRESSION_REPLAY", "DUAL_MODE"):
        if replay_policy is None:
            row.replay_summary_json = {
                "mode": mode,
                "direct_parent_verified": True,
                "regression_replay": {
                    "executed": False,
                    "policy_id": replay_policy_id,
                    "baseline_eval_run_id": source_baseline_id,
                    "verdict": "ERROR",
                    "classification": "MISSING_REPLAY_POLICY",
                },
                "current_policy_verification": {
                    "executed": True,
                    "verdict": verdict,
                    "policy_id": decision.policy_id,
                    "baseline_eval_run_id": decision.baseline_eval_run_id,
                },
            }
            return "FAILED", "MISSING_REPLAY_POLICY"
        replay_executed = True
        if (
            replay_policy.id == decision.policy_id
            and source_baseline_id == decision.baseline_eval_run_id
        ):
            replay_verdict = verdict
            replay_classification = decision.error_classification
        else:
            replay_decision, _ = evaluate_gate(
                db,
                ctx,
                run,
                replay_policy,
                False,
                evaluation,
                missing_report=False,
                baseline_eval_run_id_override=source_baseline_id,
            )
            replay_verdict = replay_decision.verdict
            replay_classification = replay_decision.error_classification

    row.replay_summary_json = {
        "mode": mode,
        "direct_parent_verified": True,
        "regression_replay": {
            "executed": replay_executed,
            "policy_id": replay_policy.id if replay_policy else None,
            "baseline_eval_run_id": source_baseline_id,
            "verdict": replay_verdict,
            "classification": replay_classification,
        },
        "current_policy_verification": {
            "executed": True,
            "policy_id": decision.policy_id,
            "baseline_eval_run_id": decision.baseline_eval_run_id,
            "verdict": verdict,
            "classification": decision.error_classification,
        },
    }
    if mode in ("REGRESSION_REPLAY", "DUAL_MODE"):
        if replay_verdict == "ERROR":
            return "FAILED", "REGRESSION_REPLAY_ERROR"
        if replay_verdict != "PASS":
            return "VERIFIED_BLOCKED", f"REGRESSION_REPLAY_{replay_verdict}"
    return "VERIFIED_PASS", None


def _outcome(
    db: Session, ctx: AccessContext, row: RemediationProposal, run: PipelineRun
) -> tuple[str, str | None]:
    if row.cancel_requested_at is not None:
        return "CANCELLED", None
    plan = run.eval_plan_json or {}
    if (
        run.trigger_type != "REMEDIATION"
        or run.project_id != row.project_id
        or run.commit_sha != row.candidate_commit_sha
        or run.branch != row.proposal_branch
        or plan.get("remediation_proposal_id") != row.id
        or plan.get("allow_cache") is not False
    ):
        return "FAILED", "SOURCE_CHANGED"
    if run.status in {"ABORTED", "SYNC_ERROR"}:
        return "FAILED", run.status
    decision = db.scalar(
        scoped(ctx, QualityGateDecision).where(
            QualityGateDecision.pipeline_run_id == run.id
        )
    )
    verdict = decision.verdict if decision else None
    if verdict == "ERROR":
        return "FAILED", "GATE_ERROR"
    if verdict in {"FAIL", "WARNING"}:
        return "VERIFIED_BLOCKED", f"GATE_{verdict}"
    if run.status in {"GATE_BLOCKED", "WAIVED"}:
        return "VERIFIED_BLOCKED", run.status
    summary = run.test_summary_json if isinstance(run.test_summary_json, dict) else {}
    counts = ("passed", "failed", "errors")
    valid = all(type(summary.get(k)) is int for k in counts)
    if valid and (summary["failed"] or summary["errors"]):
        return "VERIFIED_BLOCKED", "TESTS_FAILED"
    if run.status != "SUCCEEDED":
        return "FAILED", "RUN_FAILED"
    if not valid or summary["passed"] <= 0:
        return "VERIFIED_BLOCKED", "TESTS_UNPROVEN"
    if not decision or verdict != "PASS" or decision.policy_id != run.policy_id:
        return "VERIFIED_BLOCKED", "GATE_UNPROVEN"
    if db.scalar(scoped(ctx, GateWaiver).where(GateWaiver.decision_id == decision.id)):
        return "VERIFIED_BLOCKED", "GATE_WAIVED"
    blueprint = db.scalar(
        scoped(ctx, PipelineBlueprint).where(
            PipelineBlueprint.id == run.blueprint_id,
            PipelineBlueprint.project_id == run.project_id,
        )
    )
    stage = eval_stage(blueprint.stage_config_json) if blueprint else None
    if not stage or not stage.get("dataset_version_id"):
        return "FAILED", "EVAL_BINDING_MISSING"
    evaluation = db.scalar(
        scoped(ctx, EvalRun).where(
            EvalRun.pipeline_run_id == run.id,
            EvalRun.project_id == run.project_id,
            EvalRun.id == decision.eval_run_id,
            EvalRun.commit_sha == run.commit_sha,
            EvalRun.dataset_version_id == stage["dataset_version_id"],
        )
    )
    if not evaluation or evaluation.status != "COMPLETED":
        return "FAILED", "EVAL_ERROR"
    if evaluation.cache_source_eval_run_id is not None:
        return "VERIFIED_BLOCKED", "CACHED_EVALUATION"
    return _evaluate_dual_mode(db, ctx, row, run, decision, evaluation)


def _observe(state: State, ctx: AccessContext, identifier: str) -> None:
    with state.sessions.begin() as db:
        row = load_proposal(db, ctx, identifier)
        if row.status != "VERIFYING" or not row.verification_run_id:
            return
        run = load_run(db, ctx, row.verification_run_id)
        if run.status in FINISHED:
            _finish(db, ctx, row, *_outcome(db, ctx, row, run))


def reconcile_remediations(state: State, ctx: AccessContext) -> None:
    with state.sessions() as db:
        work = db.execute(
            scoped(ctx, RemediationProposal)
            .where(RemediationProposal.status.in_(("DRAFT", "VERIFYING")))
            .with_only_columns(
                RemediationProposal.id,
                RemediationProposal.status,
                RemediationProposal.verification_run_id,
            )
        ).all()
    for identifier, phase, run_id in work:
        try:
            if phase == "DRAFT":
                _generate(state, ctx, identifier)
            elif run_id:
                _observe(state, ctx, identifier)
            else:
                try:
                    _prepare(state, ctx, identifier)
                except ServiceError as exc:
                    _fail(state, ctx, identifier, phase, exc.code)
                except OSError:
                    _fail(state, ctx, identifier, phase, "PREPARATION_FAILED")
        except StaleDataError:
            # Another worker claimed the generation or linked a run, or a human cancelled.
            continue
        except Exception:
            logger.error("Remediation reconciliation interrupted for %s", identifier)
