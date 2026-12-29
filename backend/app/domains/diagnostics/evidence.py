from collections import deque
from dataclasses import dataclass
from datetime import datetime
import json
from pathlib import Path

from sqlalchemy import and_, func, select
from sqlalchemy.orm import Session

from app.adapters.protocols import (
    DiagnosticSuggestions,
    GitProvider,
    JsonObject,
    PageRequest,
    RepoRef,
)
from app.core.context import AccessContext
from app.core.errors import ServiceError
from app.core.redaction import Redactor
from app.domains.pipelines.journal import Journal, strip_jenkins_console_notes
from app.domains.pipelines.runs import scoped
from app.models import (
    EvalCase,
    EvalCaseResult,
    EvalRun,
    PipelineRun,
    QualityGateDecision,
    QualityGatePolicy,
    StageExecution,
)

EXCERPT_BYTES = 16 * 1024
JOURNAL_SCAN_BYTES = 2 * 1024 * 1024
STOPPED = {"ABORTED", "CANCELED", "TIMED_OUT", "TIMEOUT"}
FAILED = {"FAILED", "ERROR"}
CI_FAILURE_STAGES = {
    "checkout",
    "dependency_setup",
    "lint",
    "unit_tests",
    "integration_tests",
    "build_image",
}
EVAL_RULE_SOURCES = {"EVAL", "BASELINE_DELTA"}
FIXES = {
    "UNIT_TEST_FAILURE": "Reproduce the failing tests using the run's commit and JUnit report.",
    "EVAL_CAPABILITY_REGRESSION": "Replay the failed evaluation cases and compare them with a compatible baseline.",
    "CRITICAL_CASE_FAILURE": "Prioritize the failed critical cases and replay them with the same evaluator configuration.",
    "EVALUATOR_OR_MODEL_ERROR": "Inspect the evaluation report, evaluator logs, and configured model availability.",
    "CHECKOUT_OR_BUILD_FAILURE": "Inspect the failed checkout or build stage and verify repository access and dependencies.",
    "TIMEOUT_OR_CANCELED": "Check the cancellation reason, execution timeout, and worker availability before rerunning.",
    "UNKNOWN": "Inspect the run's stage timings and console log for more failure evidence.",
}


def excerpt(value: str, redactor: Redactor, limit: int) -> str:
    return (
        redactor.redact(value)
        .encode("utf-8", errors="replace")[:limit]
        .decode("utf-8", errors="ignore")
    )


def console_tail(
    root: Path, ctx: AccessContext, run_id: str, redactor: Redactor
) -> str:
    journal = Journal(root, ctx, run_id)
    chunks: deque[str] = deque()
    chars = 0
    # Keep overlap for a known credential split across log chunks or the tail boundary.
    retain = EXCERPT_BYTES + max(
        (len(secret) for secret in redactor.secrets), default=0
    )
    try:
        with journal.path.open("rb") as stream:
            start = max(0, stream.seek(0, 2) - JOURNAL_SCAN_BYTES)
            stream.seek(start)
            if start:
                stream.readline(JOURNAL_SCAN_BYTES)
            for line in stream.read(JOURNAL_SCAN_BYTES).splitlines(keepends=True):
                if not line.endswith(b"\n"):
                    break
                event = json.loads(line)
                if event.get("event") != "log_chunk":
                    continue
                chunk = event["data"]["text"]
                chunks.append(chunk)
                chars += len(chunk)
                while chunks and chars - len(chunks[0]) >= retain:
                    chars -= len(chunks.popleft())
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return ""
    cleaned = redactor.redact(strip_jenkins_console_notes("".join(chunks))).encode(
        "utf-8", errors="replace"
    )
    return cleaned[-EXCERPT_BYTES:].decode("utf-8", errors="ignore")


def commit_subject(
    ctx: AccessContext,
    git: GitProvider,
    repo: RepoRef,
    branch: str,
    sha: str,
    redactor: Redactor,
) -> str | None:
    try:
        page = git.commits(ctx, repo, branch, PageRequest(page=1, page_size=50))
    except (ServiceError, OSError, ValueError):
        return None
    for commit in page.items:
        if commit.sha == sha:
            return excerpt(commit.subject, redactor, EXCERPT_BYTES)
    return None


def _time(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _metrics(value: JsonObject, redactor: Redactor) -> JsonObject:
    return {
        excerpt(key, redactor, 160): excerpt(score, redactor, 80)
        if isinstance(score, str)
        else score
        for key, score in sorted(value.items())[:32]
        if score is None or type(score) in (str, int, float)
    }


@dataclass(frozen=True)
class Evidence:
    facts: JsonObject
    category: str
    suggestions: DiagnosticSuggestions


def resolve_diagnostic_route(facts: JsonObject, *, use_model: bool) -> tuple[str, str]:
    if not use_model:
        return "OFFLINE", "OFFLINE_REQUESTED"
    if facts.get("status", facts.get("run_status")) == "GATE_BLOCKED":
        return "DEEP", "GATE_BLOCKED"

    stages = facts.get("failed_stages")
    failed_keys = (
        {
            stage.get("stage_key")
            for stage in stages
            if isinstance(stage, dict) and stage.get("status") in FAILED
        }
        if isinstance(stages, list)
        else set()
    )
    gate = facts.get("gate_decision")
    cases = facts.get("failed_eval_cases")
    if (
        "eval" in failed_keys
        or (isinstance(gate, dict) and gate.get("has_failed_eval_rule") is True)
        or (
            isinstance(cases, list)
            and any(
                isinstance(case, dict)
                and case.get("is_critical") is True
                and case.get("status") == "FAIL"
                for case in cases
            )
        )
    ):
        return "DEEP", "EVAL_REGRESSION"
    if failed_keys & CI_FAILURE_STAGES:
        return "FAST", "CI_FAILURE"
    return "FAST", "GENERAL_FAILURE"


def selected_eval_runs(
    db: Session,
    ctx: AccessContext,
    run: PipelineRun,
    eval_id: str | None,
    decision: QualityGateDecision | None = None,
):
    """Single source of truth for selecting evaluations used by diagnostics & egress checks (F21)."""
    evals = scoped(ctx, EvalRun).where(EvalRun.pipeline_run_id == run.id)
    if eval_id:
        return evals.where(EvalRun.id == eval_id)
    if decision is None:
        decision = db.scalar(
            scoped(ctx, QualityGateDecision).where(
                QualityGateDecision.pipeline_run_id == run.id
            )
        )
    if decision is not None:
        if decision.eval_run_id:
            return evals.where(EvalRun.id == decision.eval_run_id)
        # A gate decision with no bound evaluation has zero contributing evaluation rows.
        return evals.where(EvalRun.id.is_(None))
    has_scheduled = (
        db.scalar(evals.where(EvalRun.origin != "MANUAL_IMPORT").limit(1)) is not None
    )
    if has_scheduled:
        return evals.where(EvalRun.origin != "MANUAL_IMPORT")
    return evals


def _decision_rule_sources(
    db: Session,
    ctx: AccessContext,
    decision: QualityGateDecision,
) -> tuple[dict[str, str], bool]:
    policy = db.scalar(
        scoped(ctx, QualityGatePolicy).where(
            QualityGatePolicy.id == decision.policy_id
        )
    )
    sources = (
        {rule["id"]: rule["source"] for rule in policy.rules_json} if policy else {}
    )
    has_failed_eval_rule = False
    for result in decision.rule_results_json:
        if result.get("outcome") not in {"FAIL", "ERROR", "WARNING"}:
            continue
        source = sources.get(result.get("id"))
        if source in EVAL_RULE_SOURCES and (
            result.get("outcome") == "FAIL"
            or (
                result.get("outcome") == "ERROR"
                and (result.get("reason") or decision.error_classification)
                != "MISSING_REPORT"
            )
        ):
            has_failed_eval_rule = True
            break
    return sources, has_failed_eval_rule


def peek_diagnostic_tier(
    db: Session,
    ctx: AccessContext,
    run: PipelineRun,
    eval_id: str | None,
) -> str:
    """Determine FAST vs DEEP routing tier from DB facts without decrypting workspace secrets."""
    if run.status == "GATE_BLOCKED":
        return "DEEP"
    eval_stage_failed = (
        db.scalar(
            scoped(ctx, StageExecution)
            .where(
                StageExecution.pipeline_run_id == run.id,
                StageExecution.stage_key == "eval",
                StageExecution.status.in_(FAILED),
            )
            .limit(1)
        )
        is not None
    )
    if eval_stage_failed:
        return "DEEP"
    decision = db.scalar(
        scoped(ctx, QualityGateDecision).where(
            QualityGateDecision.pipeline_run_id == run.id
        )
    )
    if decision is not None:
        _, has_failed_eval_rule = _decision_rule_sources(db, ctx, decision)
        if has_failed_eval_rule:
            return "DEEP"
    evals = selected_eval_runs(db, ctx, run, eval_id, decision)
    effective_status = func.coalesce(EvalCaseResult.derived_status, EvalCaseResult.status)
    critical_failed = (
        db.scalar(
            select(EvalCaseResult.id)
            .join(
                EvalCase,
                and_(
                    EvalCase.workspace_id == EvalCaseResult.workspace_id,
                    EvalCase.id == EvalCaseResult.case_id,
                ),
            )
            .where(
                EvalCaseResult.workspace_id == ctx.workspace_id,
                EvalCaseResult.eval_run_id.in_(evals.with_only_columns(EvalRun.id)),
                EvalCase.is_critical.is_(True),
                effective_status == "FAIL",
            )
            .limit(1)
        )
        is not None
    )
    return "DEEP" if critical_failed else "FAST"


def collect_records(
    db: Session,
    ctx: AccessContext,
    run: PipelineRun,
    eval_id: str | None,
    redactor: Redactor,
) -> Evidence:
    stage_rows = db.scalars(
        scoped(ctx, StageExecution)
        .where(
            StageExecution.pipeline_run_id == run.id,
            StageExecution.status.in_(FAILED | STOPPED),
        )
        .order_by(StageExecution.ordinal, StageExecution.id)
        .limit(64)
    ).all()
    decision = db.scalar(
        scoped(ctx, QualityGateDecision).where(
            QualityGateDecision.pipeline_run_id == run.id
        )
    )
    evals = selected_eval_runs(db, ctx, run, eval_id, decision)
    eval_error = db.scalar(evals.where(EvalRun.status == "ERROR").limit(1)) is not None
    effective_status = func.coalesce(EvalCaseResult.derived_status, EvalCaseResult.status)
    cases = db.execute(
        select(EvalCaseResult, EvalCase)
        .join(
            EvalCase,
            and_(
                EvalCase.workspace_id == EvalCaseResult.workspace_id,
                EvalCase.id == EvalCaseResult.case_id,
            ),
        )
        .where(
            EvalCaseResult.workspace_id == ctx.workspace_id,
            EvalCaseResult.eval_run_id.in_(evals.with_only_columns(EvalRun.id)),
            effective_status.in_(("FAIL", "ERROR")),
        )
        .order_by(
            EvalCase.is_critical.desc(),
            effective_status.desc(),
            EvalCase.case_key,
            EvalCaseResult.id,
        )
        .limit(20)
    ).all()
    counts: JsonObject = {
        key: value
        for key in ("passed", "failed", "errors")
        if type(value := (run.test_summary_json or {}).get(key)) is int and value >= 0
    }
    rule_sources: set[str] = set()
    gate = None
    if decision:
        sources, has_failed_eval_rule = _decision_rule_sources(db, ctx, decision)
        failures: list[JsonObject] = []
        for result in decision.rule_results_json:
            if result.get("outcome") not in {"FAIL", "ERROR", "WARNING"}:
                continue
            source = sources.get(result.get("id"))
            if source:
                rule_sources.add(source)
            if len(failures) < 40:
                failures.append(
                    {
                        key: excerpt(value, redactor, 256)
                        if isinstance(value, str)
                        else value
                        for key in ("id", "observed", "threshold", "outcome", "reason")
                        if (value := result.get(key)) is None
                        or type(value) in (str, int, float)
                    }
                )
        gate = {
            "id": decision.id,
            "verdict": decision.verdict,
            "error_classification": redactor.redact(decision.error_classification)
            if decision.error_classification
            else None,
            "has_failed_eval_rule": has_failed_eval_rule,
            "rule_results_json": failures,
        }

    failed_keys = {stage.stage_key for stage in stage_rows if stage.status in FAILED}
    if run.status in STOPPED or any(row.status in STOPPED for row in stage_rows):
        category = "TIMEOUT_OR_CANCELED"
    elif (
        counts.get("failed", 0)
        or counts.get("errors", 0)
        or "TEST" in rule_sources
        or failed_keys & {"unit_tests", "integration_tests"}
    ):
        category = "UNIT_TEST_FAILURE"
    elif (
        eval_error
        or "eval" in failed_keys
        or any((result.derived_status or result.status) == "ERROR" for result, _ in cases)
        or (decision and decision.verdict == "ERROR")
    ):
        category = "EVALUATOR_OR_MODEL_ERROR"
    elif any(
        case.is_critical and (result.derived_status or result.status) == "FAIL"
        for result, case in cases
    ):
        category = "CRITICAL_CASE_FAILURE"
    elif (
        any((result.derived_status or result.status) == "FAIL" for result, _ in cases)
        or rule_sources & EVAL_RULE_SOURCES
    ):
        category = "EVAL_CAPABILITY_REGRESSION"
    elif failed_keys & {"checkout", "build_image"}:
        category = "CHECKOUT_OR_BUILD_FAILURE"
    else:
        category = "UNKNOWN"

    facts: JsonObject = {
        "pipeline_run_id": run.id,
        "status": run.status,
        "commit_sha": redactor.redact(run.commit_sha) if run.commit_sha else None,
        "failed_stages": [
            {
                "stage_key": row.stage_key
                if row.stage_key in CI_FAILURE_STAGES or row.stage_key == "eval"
                else redactor.redact(row.stage_key),
                "status": row.status,
                "started_at": _time(row.started_at),
                "finished_at": _time(row.finished_at),
            }
            for row in stage_rows
        ],
        "test_summary_json": counts or None,
        "gate_decision": gate,
        "failed_eval_cases": [
            {
                "case_result_id": result.id,
                "eval_run_id": result.eval_run_id,
                "case_key": redactor.redact(case.case_key),
                "category": redactor.redact(case.category),
                "is_critical": case.is_critical,
                "status": result.derived_status or result.status,
                "reported_status": result.status,
                "failure_reason": excerpt(result.failure_reason, redactor, 512)
                if result.failure_reason
                else None,
                "metric_scores_json": _metrics(result.metric_scores_json, redactor),
            }
            for result, case in cases
        ],
    }
    suggested: tuple[JsonObject, ...] = tuple(
        {
            "eval_run_id": result.eval_run_id,
            "case_result_id": result.id,
            "case_key": redactor.redact(case.case_key),
        }
        for result, case in cases
    )
    return Evidence(
        facts, category, DiagnosticSuggestions((), (FIXES[category],), suggested)
    )
