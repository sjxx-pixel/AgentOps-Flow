"""Vendor-neutral failure log / OTLP / OpenInference preview and DRAFT candidate staging.

Preserves strict anti-circularity (GLOSSARY.md, ADR-0017):
- Online SUT outputs, tool trajectories, and retrieved documents are stored exclusively under
  `provenance_json["historical_evidence"]` (`evidence_tier="T4_T5_OBSERVATION"`).
- `expected_output_json`, `expected_tools_json`, and `expected_contexts_json` are always initialized to `None`
  and require human Oracle anchoring + content-hash-bound review before DatasetVersion publication.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy.orm import Session

from app.adapters.observability.trace_import import (
    MAX_RETURNED_FAILURE_RECORDS,
    NormalizedFailureRecord,
    parse_failure_logs,
)
from app.adapters.protocols import ObservabilityProvider
from app.core.context import AccessContext
from app.core.db import scoped
from app.core.errors import conflict
from app.core.redaction import Redactor
from app.domains.audit import append
from app.domains.projects import load_project, require_operator
from app.models import EvaluationCandidate
from app.schemas.evaluations import (
    EvaluationCandidateView,
    FailureSkipReason,
    ImportFailureLogsRequest,
    NormalizedFailureRecordView,
    ParseFailureLogsRequest,
    ParseFailureLogsResponse,
    RejectedDraftView,
    StageCandidatesResponse,
)

from .candidate_staging import _normalize_trace_input_payload
from .candidate_templates import _semantic_case_signature, _slug_part
from .candidate_validation import _validate_and_build_candidate
from .datasets import dataset, digest


def _collect_existing_dedup_sets(
    existing: Sequence[EvaluationCandidate],
) -> tuple[set[str], set[str], set[str], set[str]]:
    seen_sigs = {_semantic_case_signature(c.case_json) for c in existing}
    seen_input_digests = {
        digest(c.case_json.get("input_json"))
        for c in existing
        if isinstance(c.case_json, Mapping) and c.case_json.get("input_json") is not None
    }
    seen_keys = {c.case_key for c in existing}
    seen_trace_or_rec_ids: set[str] = set()
    for cand in existing:
        prov = cand.provenance_json if isinstance(cand.provenance_json, Mapping) else {}
        hist = prov.get("historical_evidence")
        if not isinstance(hist, Mapping):
            continue
        for id_field in ("failure_record_id", "trace_id", "langfuse_trace_id"):
            val = hist.get(id_field)
            if isinstance(val, str) and val.strip():
                seen_trace_or_rec_ids.add(val.strip())
    return seen_sigs, seen_input_digests, seen_keys, seen_trace_or_rec_ids


def _resolve_record_trace_url(
    ctx: AccessContext,
    rec: NormalizedFailureRecord,
    observability: ObservabilityProvider | None,
) -> str | None:
    if rec.external_trace_url:
        return rec.external_trace_url
    if observability is not None and rec.trace_id:
        return observability.trace_url_for(ctx, rec.trace_id)
    return None


def _check_record_skip_reason(
    rec: NormalizedFailureRecord,
    *,
    seen_trace_or_rec_ids: set[str],
    seen_sigs: set[str],
    seen_input_digests: set[str],
) -> tuple[dict[str, Any] | None, FailureSkipReason | None]:
    if rec.record_id in seen_trace_or_rec_ids or (
        rec.trace_id and rec.trace_id in seen_trace_or_rec_ids
    ):
        return None, "DUPLICATE_CANDIDATE"
    input_json = _normalize_trace_input_payload(rec.input_payload)
    if input_json is None:
        return None, "EMPTY_TRACE_INPUT"
    if digest(input_json) in seen_input_digests:
        return None, "DUPLICATE_CANDIDATE"
    sig = _semantic_case_signature(
        {
            "input_json": input_json,
            "expected_output_json": None,
            "expected_tools_json": None,
            "expected_contexts_json": None,
        }
    )
    if sig in seen_sigs:
        return None, "DUPLICATE_CANDIDATE"
    return input_json, None


def preview_failure_logs(
    db: Session,
    ctx: AccessContext,
    dataset_id: str,
    data: ParseFailureLogsRequest,
    *,
    redactor: Redactor,
    observability: ObservabilityProvider | None = None,
) -> ParseFailureLogsResponse:
    """Parse, redact, and preview OTLP/OpenInference/JSONL logs without writing to the database."""
    require_operator(ctx)
    target_ds = dataset(db, ctx, dataset_id)
    existing = list(
        db.scalars(
            scoped(ctx, EvaluationCandidate).where(
                EvaluationCandidate.dataset_id == target_ds.id,
                EvaluationCandidate.approval_status != "REJECTED",
            )
        )
    )
    seen_sigs, seen_input_digests, _, seen_ids = _collect_existing_dedup_sets(existing)
    raw_source: str | Sequence[Mapping[str, Any]] = (
        data.payload if data.payload is not None else (data.records or ())
    )
    batch = parse_failure_logs(
        raw_source,
        redactor=redactor,
        format_hint=data.format_hint,
        failed_only=data.failed_only,
        max_score=data.max_score,
        tag=data.tag,
        limit=data.limit,
    )

    preview_sigs = set(seen_sigs)
    preview_input_digests = set(seen_input_digests)
    preview_ids = set(seen_ids)
    views: list[NormalizedFailureRecordView] = []
    for rec in batch.records:
        input_json, skip_reason = _check_record_skip_reason(
            rec,
            seen_trace_or_rec_ids=preview_ids,
            seen_sigs=preview_sigs,
            seen_input_digests=preview_input_digests,
        )
        if skip_reason is None and input_json is not None:
            preview_ids.add(rec.record_id)
            if rec.trace_id:
                preview_ids.add(rec.trace_id)
            preview_input_digests.add(digest(input_json))
            preview_sigs.add(
                _semantic_case_signature(
                    {
                        "input_json": input_json,
                        "expected_output_json": None,
                        "expected_tools_json": None,
                        "expected_contexts_json": None,
                    }
                )
            )
        views.append(
            NormalizedFailureRecordView(
                record_id=rec.record_id,
                trace_id=rec.trace_id,
                span_id=rec.span_id,
                source_format=rec.source_format,
                name=rec.name,
                status=rec.status,
                is_failure=rec.is_failure,
                failure_summary=rec.failure_summary,
                input_payload=rec.input_payload,
                observed_output=rec.observed_output,
                observed_tools=[dict(t) for t in rec.observed_tools],
                retrieved_contexts=list(rec.retrieved_contexts),
                score=rec.score,
                latency_ms=rec.latency_ms,
                tags=list(rec.tags),
                timestamp=rec.timestamp,
                external_trace_url=_resolve_record_trace_url(ctx, rec, observability),
                metadata=dict(rec.metadata),
                selectable=skip_reason is None,
                skip_reason=skip_reason,
            )
        )

    return ParseFailureLogsResponse(
        detected_format=batch.detected_format,
        total_parsed=batch.total_parsed,
        failed_count=batch.failed_count,
        matched_count=batch.matched_count,
        truncated=batch.truncated,
        records=views,
        warnings=list(batch.warnings),
    )


def _build_failure_candidate_draft(
    rec: NormalizedFailureRecord,
    *,
    cand_key: str,
    input_json: dict[str, Any],
    trace_url: str | None,
) -> dict[str, Any]:
    fmt_tag = rec.source_format.replace("_", "-")
    tags: list[str] = []
    for t in ("failure-flywheel", fmt_tag, *rec.tags):
        if t and t not in tags:
            tags.append(t)
    label_id = rec.trace_id or rec.record_id
    name_note = f" ({rec.name})" if rec.name else ""
    signal_note = (
        f" ({rec.failure_summary})"
        if rec.failure_summary
        else (f" (score={rec.score})" if rec.score is not None else f" ({rec.status})")
    )
    return {
        "case_key": cand_key,
        "category": "observability_regression",
        "tags_json": tags,
        "is_critical": False,
        "requires_authoritative_verification": False,
        "probe_id": "failure_regression",
        "family": f"fl-{_slug_part(label_id, 32)}",
        "grader_preference": "HUMAN_REVIEW",
        "rule_statement": (
            "Review imported T4/T5 failure observation and anchor an authoritative oracle "
            "or deterministic expectation before human approval."
        ),
        "design_rationale": (
            f"Staged from {rec.source_format} failure record {label_id}{name_note}."
        )[:500],
        "defect_hypothesis": (
            f"Regression candidate from {rec.source_format} failure {label_id}{signal_note}."
        )[:500],
        "input_json": input_json,
        "expected_output_json": None,
        "expected_tools_json": None,
        "expected_contexts_json": None,
        "historical_ref": {
            "evidence_tier": "T4_T5_OBSERVATION",
            "failure_record_id": rec.record_id,
            "trace_id": rec.trace_id,
            "span_id": rec.span_id,
            "source_format": rec.source_format,
            "trace_name": rec.name,
            "external_trace_url": trace_url,
            "status": rec.status,
            "failure_summary": rec.failure_summary,
            "score": str(rec.score) if rec.score is not None else None,
            "latency_ms": str(rec.latency_ms) if rec.latency_ms is not None else None,
            "tags": list(rec.tags),
            "timestamp": rec.timestamp.isoformat() if rec.timestamp else None,
            "observed_output": rec.observed_output,
            "observed_tools": [dict(t) for t in rec.observed_tools],
            "retrieved_contexts": list(rec.retrieved_contexts),
            "metadata": dict(rec.metadata),
        },
    }


def import_failure_logs(
    db: Session,
    ctx: AccessContext,
    dataset_id: str,
    data: ImportFailureLogsRequest,
    *,
    redactor: Redactor,
    observability: ObservabilityProvider | None = None,
) -> StageCandidatesResponse:
    """Normalize, redact, deduplicate, and stage selected failure records strictly as DRAFTs."""
    require_operator(ctx)
    target_ds = dataset(db, ctx, dataset_id)
    project = load_project(db, ctx, target_ds.project_id)
    if project.status != "ACTIVE":
        raise conflict("Archived projects cannot stage new evaluation candidates")

    raw_source: str | Sequence[Mapping[str, Any]] = (
        data.payload if data.payload is not None else (data.records or ())
    )
    selected_set = set(data.selected_record_ids) if data.selected_record_ids is not None else None
    batch = parse_failure_logs(
        raw_source,
        redactor=redactor,
        format_hint=data.format_hint,
        failed_only=(data.failed_only if selected_set is None else False),
        max_score=data.max_score,
        tag=data.tag,
        limit=(MAX_RETURNED_FAILURE_RECORDS if selected_set is not None else data.limit),
    )
    records_to_stage = (
        [
            r
            for r in batch.records
            if r.record_id in selected_set or (r.trace_id and r.trace_id in selected_set)
        ][: data.limit]
        if selected_set is not None
        else list(batch.records)
    )

    existing = list(
        db.scalars(
            scoped(ctx, EvaluationCandidate).where(
                EvaluationCandidate.dataset_id == target_ds.id,
                EvaluationCandidate.approval_status != "REJECTED",
            )
        )
    )
    seen_sigs, seen_input_digests, seen_keys, seen_ids = _collect_existing_dedup_sets(existing)
    gen_filter = {
        "detected_format": batch.detected_format,
        "failed_only": data.failed_only,
        "tag": data.tag,
        "max_score": str(data.max_score) if data.max_score is not None else None,
        "selected_count": len(selected_set) if selected_set is not None else None,
    }
    ctx_sha = digest({"source": "failure_log_import", "filter": gen_filter})
    egress_summary = {
        "external_llm_allowed": bool(target_ds.allow_external_llm),
        "reason": "AUTHORIZED" if target_ds.allow_external_llm else "DATASET_EGRESS_RESTRICTED",
    }

    created: list[EvaluationCandidate] = []
    rejected: list[RejectedDraftView] = []
    for rec in records_to_stage:
        cand_key = f"fl-{_slug_part(rec.trace_id or rec.record_id, 40)}"
        input_json, skip_reason = _check_record_skip_reason(
            rec,
            seen_trace_or_rec_ids=seen_ids,
            seen_sigs=seen_sigs,
            seen_input_digests=seen_input_digests,
        )
        if skip_reason is not None or input_json is None:
            rejected.append(
                RejectedDraftView(case_key=cand_key, reason=skip_reason or "EMPTY_TRACE_INPUT")
            )
            continue

        draft = _build_failure_candidate_draft(
            rec,
            cand_key=cand_key,
            input_json=input_json,
            trace_url=_resolve_record_trace_url(ctx, rec, observability),
        )
        built, err = _validate_and_build_candidate(
            raw_draft=draft,
            ctx=ctx,
            target_dataset=target_ds,
            playbook=None,
            producer="HUMAN",
            generation_config={"source": "failure_log_import", "filter": gen_filter},
            context_sha256=ctx_sha,
            context_role="observability",
            snapshots_by_id={},
            items_by_id={},
            approved_note_ids=set(),
            egress_summary=egress_summary,
            seen_signatures=seen_sigs,
            seen_keys=seen_keys,
            trusted_historical_ref=True,
            provenance_source="failure_log_import",
        )
        if built is None or err is not None:
            rejected.append(RejectedDraftView(case_key=cand_key, reason=err or "REJECTED"))
            continue

        row = EvaluationCandidate(
            workspace_id=ctx.workspace_id,
            project_id=target_ds.project_id,
            dataset_id=target_ds.id,
            case_key=built["case_key"],
            case_json=built["case_json"],
            provenance_json=built["provenance_json"],
            content_sha256=built["content_sha256"],
            approval_status="DRAFT",
        )
        db.add(row)
        created.append(row)
        seen_ids.add(rec.record_id)
        if rec.trace_id:
            seen_ids.add(rec.trace_id)
        seen_input_digests.add(digest(input_json))

    db.flush()
    for row in created:
        append(db, ctx, "evaluation_candidate.import_failure_logs", "evaluation_candidate", row.id)
    views = [EvaluationCandidateView.model_validate(r) for r in created]
    db.commit()
    return StageCandidatesResponse(candidates=views, rejected=rejected)


__all__ = [
    "import_failure_logs",
    "preview_failure_logs",
]
