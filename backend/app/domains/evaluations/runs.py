"""Public domain facade for evaluation runs, case review, and gate queries.

Delegates business responsibilities to cohesive internal modules:
- `run_evidence`: case/trial assertion, engine-result, and knowledge provenance derivation
- `run_trials`: multi-trial run aggregation, resource accounting, and short-circuit bounds
- `run_cache`: evidence digest projection, cache eligibility, and cached run materialization
- `run_ingestion`: unified manual, scheduled self-reported, and Wire v2 attested ingestion
"""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import func, or_

from app.core.db import scoped
from app.core.redaction import Redactor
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
from .local_sdk import (
    import_local_sdk_report as import_local_sdk_report,
    resolve_or_create_local_sdk_dataset_version as resolve_or_create_local_sdk_dataset_version,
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
    "bound_case_payload",
    "cases",
    "clean",
    "compute_deterministic_short_circuit_bounds",
    "count_unknown_required_cases",
    "evidence_digest",
    "extract_actual_output",
    "import_attested_report",
    "import_local_sdk_report",
    "import_report",
    "load_authoritative_source_maps",
    "load_eval",
    "load_run",
    "materialize_cached_run",
    "pre_store_wire_v2_observations",
    "project_fields",
    "resolve_or_create_local_sdk_dataset_version",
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


_CASE_FIELD_MAX_STR = 4096
_CASE_FIELD_MAX_ITEMS = 64
_CASE_FIELD_MAX_DEPTH = 6
_CASE_FIELD_MAX_JSON_CHARS = 8192
_TRUNCATED_SUFFIX = "... [truncated]"
_DEFAULT_CASE_REDACTOR = Redactor()


def _redact_and_bound_node(value: Any, redactor: Redactor, depth: int) -> tuple[Any, bool]:
    if value is None or isinstance(value, (bool, int, float)):
        return value, False
    if isinstance(value, str):
        redacted = redactor.redact(value)
        if len(redacted) > _CASE_FIELD_MAX_STR:
            return redacted[:_CASE_FIELD_MAX_STR] + _TRUNCATED_SUFFIX, True
        return redacted, False
    if depth >= _CASE_FIELD_MAX_DEPTH:
        summary = redactor.redact(json.dumps(value, ensure_ascii=False, default=str))
        if len(summary) > _CASE_FIELD_MAX_STR:
            return summary[:_CASE_FIELD_MAX_STR] + _TRUNCATED_SUFFIX, True
        return summary, True
    if isinstance(value, list):
        truncated = len(value) > _CASE_FIELD_MAX_ITEMS
        out_list: list[Any] = []
        for item in value[:_CASE_FIELD_MAX_ITEMS]:
            bounded, child_trunc = _redact_and_bound_node(item, redactor, depth + 1)
            out_list.append(bounded)
            truncated = truncated or child_trunc
        return out_list, truncated
    if isinstance(value, dict):
        items = list(value.items())
        truncated = len(items) > _CASE_FIELD_MAX_ITEMS
        out_dict: dict[str, Any] = {}
        for k, v in items[:_CASE_FIELD_MAX_ITEMS]:
            rk = redactor.redact(str(k))
            bounded, child_trunc = _redact_and_bound_node(v, redactor, depth + 1)
            out_dict[rk] = bounded
            truncated = truncated or child_trunc
        return out_dict, truncated
    text = redactor.redact(str(value))
    if len(text) > _CASE_FIELD_MAX_STR:
        return text[:_CASE_FIELD_MAX_STR] + _TRUNCATED_SUFFIX, True
    return text, False


def bound_case_payload(value: Any, redactor: Redactor = _DEFAULT_CASE_REDACTOR) -> tuple[Any, bool]:
    if value is None:
        return None, False
    bounded, truncated = _redact_and_bound_node(value, redactor, 0)
    serialized = json.dumps(bounded, ensure_ascii=False, default=str)
    if len(serialized) > _CASE_FIELD_MAX_JSON_CHARS:
        return serialized[:_CASE_FIELD_MAX_JSON_CHARS] + _TRUNCATED_SUFFIX, True
    return bounded, truncated


_bound_case_payload = bound_case_payload


def extract_actual_output(result: EvalCaseResult) -> Any:
    ev = result.evidence_json
    if not isinstance(ev, dict):
        return None
    if "aof_actual_output" in ev:
        return ev["aof_actual_output"]
    if "actual_output" in ev:
        return ev["actual_output"]
    trials = ev.get("aof_trials")
    if isinstance(trials, list):
        for item in trials:
            if not isinstance(item, dict):
                continue
            if "aof_actual_output" in item:
                return item["aof_actual_output"]
            if "actual_output" in item:
                return item["actual_output"]
    return None


_extract_actual_output = extract_actual_output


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
        inp, t_in = _bound_case_payload(case.input_json)
        exp_out, t_exp = _bound_case_payload(case.expected_output_json)
        exp_tools, t_tools = _bound_case_payload(case.expected_tools_json)
        exp_ctx, t_ctx = _bound_case_payload(case.expected_contexts_json)
        act_out, t_act = _bound_case_payload(_extract_actual_output(result))
        return dict(
            case_key=case.case_key,
            category=case.category,
            is_critical=case.is_critical,
            requires_authoritative_verification=case.requires_authoritative_verification,
            evaluation_mode=case.evaluation_mode,
            case_verification_spec_json=case.case_verification_spec_json,
            input=inp,
            expected_output=exp_out,
            expected_tools=exp_tools,
            expected_contexts=exp_ctx,
            actual_output=act_out,
            output_truncated=bool(t_in or t_exp or t_tools or t_ctx or t_act),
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
