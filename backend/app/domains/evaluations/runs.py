"""Public domain facade for evaluation runs, case review, and gate queries.

Delegates business responsibilities to cohesive internal modules:
- `run_evidence`: case/trial assertion, engine-result, and knowledge provenance derivation
- `run_trials`: multi-trial run aggregation, resource accounting, and short-circuit bounds
- `run_cache`: evidence digest projection, cache eligibility, and cached run materialization
- `run_ingestion`: unified manual, scheduled self-reported, and Wire v2 attested ingestion
"""

from __future__ import annotations

from sqlalchemy import func, or_

from app.core.db import scoped
from app.domains.audit import append
from app.domains.projects import require_operator
from app.models import EvalCase, EvalCaseResult, EvalRun
from app.schemas.evaluations import EvalCaseResultView, EvalRunView

from .datasets import one, page_rows
from .run_cache import (
    CASE_FIELDS as CASE_FIELDS,
    KNOWLEDGE_RUN_FIELDS as KNOWLEDGE_RUN_FIELDS,
    RUN_FIELDS as RUN_FIELDS,
    evidence_digest as evidence_digest,
    load_run as load_run,
    materialize_cached_run as materialize_cached_run,
    project_fields as project_fields,
)
from .run_evidence import (
    _derive_case_evidence as _derive_case_evidence,
    _load_knowledge_source_maps as _load_knowledge_source_maps,
    load_authoritative_source_maps as load_authoritative_source_maps,
)
from .run_ingestion import (
    _build_failed_ingestion_payload as _build_failed_ingestion_payload,
    clean as clean,
    import_attested_report as import_attested_report,
    import_report as import_report,
    pre_store_wire_v2_observations as pre_store_wire_v2_observations,
    resolve_run_eval_for_gate as resolve_run_eval_for_gate,
    store_observation_artifacts_outside_tx as store_observation_artifacts_outside_tx,
)
from .run_trials import (
    aggregate as aggregate,
    applicable_results as applicable_results,
    compute_deterministic_short_circuit_bounds as compute_deterministic_short_circuit_bounds,
    results_query as results_query,
)

__all__ = [
    "CASE_FIELDS",
    "KNOWLEDGE_RUN_FIELDS",
    "RUN_FIELDS",
    "aggregate",
    "applicable_results",
    "cases",
    "clean",
    "compute_deterministic_short_circuit_bounds",
    "count_unknown_required_cases",
    "evidence_digest",
    "import_attested_report",
    "import_report",
    "load_authoritative_source_maps",
    "load_eval",
    "load_run",
    "materialize_cached_run",
    "pre_store_wire_v2_observations",
    "project_fields",
    "resolve_run_eval_for_gate",
    "results_query",
    "review",
    "run_has_authoritative_verification_cases",
    "serialize_eval_run",
    "store_observation_artifacts_outside_tx",
]


def load_eval(db, ctx, identifier):
    return one(db, scoped(ctx, EvalRun).where(EvalRun.id == identifier))


def serialize_eval_run(row: EvalRun, plan: dict | None) -> EvalRunView:
    view = EvalRunView.model_validate(row)
    decision = (plan or {}).get("cache_decision")
    if row.cache_source_eval_run_id:
        view.cache_status = "HIT"
    elif decision in ("MISS", "BYPASS", "DISABLED"):
        view.cache_status = decision
    return view


def count_unknown_required_cases(db, ctx, eval_run_id: str) -> int:
    """Count required cases (critical or requiring authoritative verification) whose derived status is UNKNOWN."""
    effective_status = func.coalesce(EvalCaseResult.derived_status, EvalCaseResult.status)
    count = db.scalar(
        scoped(ctx, EvalCaseResult)
        .with_only_columns(func.count(EvalCaseResult.id))
        .join(
            EvalCase,
            (EvalCase.workspace_id == EvalCaseResult.workspace_id)
            & (EvalCase.id == EvalCaseResult.case_id),
        )
        .where(
            EvalCaseResult.eval_run_id == eval_run_id,
            effective_status == "UNKNOWN",
            or_(
                EvalCase.requires_authoritative_verification.is_(True),
                EvalCase.is_critical.is_(True),
                EvalCase.evaluation_mode.in_(("HYBRID", "SEMANTIC_OR_HUMAN")),
            ),
        )
    )
    return int(count or 0)


def run_has_authoritative_verification_cases(db, ctx, eval_run_id: str) -> bool:
    """Return True when the EvalRun's dataset version contains any case requiring authoritative verification."""
    found = db.scalar(
        scoped(ctx, EvalCaseResult)
        .with_only_columns(EvalCaseResult.id)
        .join(
            EvalCase,
            (EvalCase.workspace_id == EvalCaseResult.workspace_id)
            & (EvalCase.id == EvalCaseResult.case_id),
        )
        .where(
            EvalCaseResult.eval_run_id == eval_run_id,
            EvalCase.requires_authoritative_verification.is_(True),
        )
        .limit(1)
    )
    return found is not None


def cases(db, ctx, identifier, status, review_status, page, size):
    load_eval(db, ctx, identifier)
    query = results_query(ctx, identifier)
    if status:
        query = query.where(
            func.coalesce(EvalCaseResult.derived_status, EvalCaseResult.status) == status
        )
    if review_status:
        query = query.where(EvalCaseResult.review_status == review_status)

    def view(pair):
        result, case = pair
        return dict(
            case_key=case.case_key,
            category=case.category,
            is_critical=case.is_critical,
            requires_authoritative_verification=case.requires_authoritative_verification,
            evaluation_mode=case.evaluation_mode,
            case_verification_spec_json=case.case_verification_spec_json,
            result=EvalCaseResultView.model_validate(result),
        )

    return page_rows(db, query.order_by(EvalCase.case_key), page, size, view, joined=True)


def review(db, ctx, identifier, case_id, data):
    require_operator(ctx)
    result = one(
        db,
        scoped(ctx, EvalCaseResult).where(
            EvalCaseResult.eval_run_id == identifier,
            or_(EvalCaseResult.case_id == case_id, EvalCaseResult.id == case_id),
        ),
    )
    result.review_status = data.review_status
    append(db, ctx, "eval_case_result.review", "eval_case_result", result.id)
    db.commit()
    return EvalCaseResultView.model_validate(result)
