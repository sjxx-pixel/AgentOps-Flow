"""Candidate staging, editing, human review adjudication, and approved dataset publication."""


import hashlib
from typing import Any, Mapping, Sequence

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.adapters.protocols import (
    FailedTraceSample,
    ObservabilityProvider,
)
from app.core.context import AccessContext
from app.core.db import one, record, scoped
from app.core.errors import ServiceError, conflict, invalid
from app.domains.audit import append
from app.domains.projects import require_operator
from app.models import (
    EvalCase,
    EvalCaseResult,
    EvalDataset,
    EvalDatasetVersion,
    EvalRun,
    EvaluationCandidate,
    ProjectContextNote,
    Workspace,
)
from app.models.base import utcnow
from app.schemas.evaluations import (
    CandidateEditRequest,
    CandidateReviewRequest,
    EvaluationCandidateView,
    ImportLangfuseTracesRequest,
    PublishApprovedRequest,
    RejectedDraftView,
    StageCandidatesResponse,
)
from app.schemas.governance import ObservabilitySettings

from .assertions import (
    analyze_assertion_coverage,
    is_assertion_envelope,
    is_tautological_assertion,
    validate_assertion_envelope,
)
from .datasets import (
    ApprovalBinding,
    candidate_content_sha256,
    case_doc,
    dataset,
    digest,
    export,
    publish,
)
from .candidate_templates import (
    AUTHORITATIVE_TIERS,
    _collect_authority_conflicts,
    _grader_preference_from_case,
    _load_snapshot_bundle,
    _semantic_case_signature,
    _slug_part,
)
from .candidate_validation import (
    _compute_contributor_governance,
    _load_fresh_approved_notes,
    _load_project_io_contract,
    _recommend_evaluation_mode,
    _validate_and_build_candidate,
    _verify_oracle_note_refs,
)

def _stage_authored_candidates(
    db: Session,
    ctx: AccessContext,
    dataset_id: str,
    *,
    drafts: Sequence[Mapping[str, Any]],
    knowledge_snapshot_ids: Sequence[str] = (),
    producer: str,
    source_tag: str,
    context_role: str,
    audit_operation: str,
) -> StageCandidatesResponse:
    target_ds = dataset(db, ctx, dataset_id)
    snapshots, items_by_snap = _load_snapshot_bundle(
        db, ctx, target_ds.project_id, knowledge_snapshot_ids
    )
    auth_snapshots = [s for s in snapshots if s.authority_tier in AUTHORITATIVE_TIERS]
    snapshots_by_id = {s.id: s for s in auth_snapshots}
    items_by_id = {
        item.id: item for snap in auth_snapshots for item in items_by_snap.get(snap.id, [])
    }
    _, conflicting_external_ids = _collect_authority_conflicts(auth_snapshots, items_by_snap, None)
    io_contract, io_sha = _load_project_io_contract(db, ctx, target_ds.project_id)
    raw_note_ids = set(
        db.scalars(
            scoped(ctx, ProjectContextNote)
            .with_only_columns(ProjectContextNote.id)
            .where(
                ProjectContextNote.project_id == target_ds.project_id,
                ProjectContextNote.review_status == "APPROVED",
            )
        )
    )
    approved_notes_by_id = _load_fresh_approved_notes(db, ctx, target_ds.project_id, raw_note_ids)
    approved_note_ids = set(approved_notes_by_id.keys())
    existing = list(
        db.scalars(
            scoped(ctx, EvaluationCandidate).where(
                EvaluationCandidate.dataset_id == target_ds.id,
                EvaluationCandidate.approval_status != "REJECTED",
            )
        )
    )
    seen_sigs = {_semantic_case_signature(c.case_json) for c in existing}
    seen_keys = {c.case_key for c in existing}
    ctx_sha = digest({"source": source_tag, "snapshot_ids": sorted(snapshots_by_id.keys())})
    created: list[EvaluationCandidate] = []
    rejected: list[RejectedDraftView] = []
    for idx, raw in enumerate(drafts):
        if not isinstance(raw, Mapping):
            rejected.append(RejectedDraftView(case_key=f"manual-{idx + 1}", reason="INVALID_CASE_SCHEMA"))
            continue
        raw_key = str(raw.get("case_key") or f"manual-{idx + 1}")
        raw_note_refs = raw.get("oracle_note_refs")
        ref_note_objs = [
            approved_notes_by_id[str(nr.get("note_id") or "").strip()]
            for nr in (raw_note_refs if isinstance(raw_note_refs, list) else ())
            if isinstance(nr, Mapping)
            and str(nr.get("note_id") or "").strip() in approved_notes_by_id
        ]
        allow_ext, contrib_manifest = _compute_contributor_governance(
            target_ds=target_ds,
            snapshots=auth_snapshots,
            approved_notes=ref_note_objs,
            historical_failures=(),
            egress_summary={
                "external_llm_allowed": bool(target_ds.allow_external_llm),
                "reason": "AUTHORIZED" if target_ds.allow_external_llm else "DATASET_EGRESS_RESTRICTED",
            },
            producer=producer,
        )
        draft_egress = {
            "external_llm_allowed": allow_ext,
            "reason": (
                "AUTHORIZED"
                if allow_ext
                else (
                    "NOTE_EGRESS_RESTRICTED"
                    if any(n.get("allow_external_llm") is False for n in ref_note_objs)
                    else (
                        "KNOWLEDGE_EGRESS_RESTRICTED"
                        if any(not s.allow_external_llm for s in auth_snapshots)
                        else "DATASET_EGRESS_RESTRICTED"
                    )
                )
            ),
        }
        built, err = _validate_and_build_candidate(
            raw_draft=raw,
            ctx=ctx,
            target_dataset=target_ds,
            playbook=None,
            producer=producer,
            generation_config={"source": source_tag},
            context_sha256=ctx_sha,
            context_role=context_role,
            snapshots_by_id=snapshots_by_id,
            items_by_id=items_by_id,
            approved_note_ids=approved_note_ids,
            egress_summary=draft_egress,
            seen_signatures=seen_sigs,
            seen_keys=seen_keys,
            io_contract=io_contract,
            io_contract_sha256=io_sha,
            approved_notes_by_id=approved_notes_by_id,
            conflicting_external_ids=conflicting_external_ids,
            contributor_allow_external=allow_ext,
            contributor_manifest=contrib_manifest,
            validate_human_contract=(producer == "HUMAN"),
        )
        if built is None or err is not None:
            rejected.append(RejectedDraftView(case_key=raw_key, reason=err or "REJECTED"))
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
    db.flush()
    for row in created:
        append(db, ctx, audit_operation, "evaluation_candidate", row.id)
    views = [EvaluationCandidateView.model_validate(r) for r in created]
    db.commit()
    return StageCandidatesResponse(candidates=views, rejected=rejected)


def stage_human_candidates(
    db: Session,
    ctx: AccessContext,
    dataset_id: str,
    *,
    drafts: Sequence[Mapping[str, Any]],
    knowledge_snapshot_ids: Sequence[str] = (),
) -> StageCandidatesResponse:
    """Stage explicitly human-authored candidate drafts with verified T1/T2 or approved-note oracles."""
    require_operator(ctx)
    if ctx.principal.machine:
        raise ServiceError(
            403,
            "HUMAN_APPROVAL_REQUIRED",
            "Machine principals cannot stage human-authored candidates",
        )
    return _stage_authored_candidates(
        db,
        ctx,
        dataset_id,
        drafts=drafts,
        knowledge_snapshot_ids=knowledge_snapshot_ids,
        producer="HUMAN",
        source_tag="human_manual_design",
        context_role="human_authoring",
        audit_operation="evaluation_candidate.stage_human",
    )


def stage_agent_candidates(
    db: Session,
    ctx: AccessContext,
    dataset_id: str,
    *,
    drafts: Sequence[Mapping[str, Any]],
    knowledge_snapshot_ids: Sequence[str] = (),
) -> StageCandidatesResponse:
    """Stage scoped external agent candidate drafts strictly as DRAFT requiring human approval (ADR-0014)."""
    require_operator(ctx)
    return _stage_authored_candidates(
        db,
        ctx,
        dataset_id,
        drafts=drafts,
        knowledge_snapshot_ids=knowledge_snapshot_ids,
        producer="NATIVE_LLM",
        source_tag="scoped_mcp_agent",
        context_role="test_design",
        audit_operation="evaluation_candidate.stage_agent",
    )


def stage_from_diagnostic_cases(
    db: Session,
    ctx: AccessContext,
    dataset_id: str,
    *,
    diagnostic_report_id: str,
    diagnostic_project_id: str,
    suggested_cases: Sequence[Mapping[str, Any]],
) -> StageCandidatesResponse:
    """Stage diagnostic suggested cases strictly as DRAFT candidates requiring human approval."""
    require_operator(ctx)
    target_ds = dataset(db, ctx, dataset_id)
    if target_ds.project_id != diagnostic_project_id:
        raise invalid("Diagnostic report belongs to another project")
    existing = list(
        db.scalars(
            scoped(ctx, EvaluationCandidate).where(
                EvaluationCandidate.dataset_id == target_ds.id,
                EvaluationCandidate.approval_status != "REJECTED",
            )
        )
    )
    seen_sigs = {_semantic_case_signature(c.case_json) for c in existing}
    seen_keys = {c.case_key for c in existing}
    created: list[EvaluationCandidate] = []
    rejected: list[RejectedDraftView] = []
    ctx_sha = hashlib.sha256(f"diagnostic:{diagnostic_report_id}".encode()).hexdigest()

    for idx, raw in enumerate(suggested_cases):
        if not isinstance(raw, Mapping):
            rejected.append(
                RejectedDraftView(case_key=f"diagnostic-{idx + 1}", reason="INVALID_CASE_SCHEMA")
            )
            continue
        raw_key = str(raw.get("case_key") or f"diagnostic-{idx + 1}")
        draft = {
            **dict(raw),
            "probe_id": "failure_regression",
            "family": f"diag-{_slug_part(raw_key, 24)}",
            "rule_statement": str(
                raw.get("rule_statement")
                or "Satisfy the approved business and contract expectations verified for this scenario."
            ),
            "design_rationale": str(
                raw.get("design_rationale") or f"Staged from diagnostic report {diagnostic_report_id}."
            ),
            "defect_hypothesis": f"Staged from diagnostic report {diagnostic_report_id}",
            "historical_ref": {"diagnostic_report_id": diagnostic_report_id},
        }
        built, err = _validate_and_build_candidate(
            raw_draft=draft,
            ctx=ctx,
            target_dataset=target_ds,
            playbook=None,
            producer="HUMAN",
            generation_config={"source": "diagnostic_suggestion"},
            context_sha256=ctx_sha,
            context_role="diagnostics",
            snapshots_by_id={},
            items_by_id={},
            approved_note_ids=set(),
            egress_summary={"external_llm_allowed": bool(target_ds.allow_external_llm)},
            seen_signatures=seen_sigs,
            seen_keys=seen_keys,
            trusted_historical_ref=True,
        )
        if built is None or err is not None:
            rejected.append(RejectedDraftView(case_key=raw_key, reason=err or "REJECTED"))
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
    db.flush()
    for row in created:
        append(db, ctx, "evaluation_candidate.stage_diagnostic", "evaluation_candidate", row.id)
    views = [EvaluationCandidateView.model_validate(r) for r in created]
    db.commit()
    return StageCandidatesResponse(candidates=views, rejected=rejected)


def stage_from_eval_failure(
    db: Session,
    ctx: AccessContext,
    dataset_id: str,
    *,
    eval_run_id: str,
    case_result_ids: Sequence[str],
) -> StageCandidatesResponse:
    """Stage failed EvalCaseResults as DRAFT regression candidates with full lineage."""
    require_operator(ctx)
    target_ds = dataset(db, ctx, dataset_id)
    run = one(
        db,
        scoped(ctx, EvalRun).where(
            EvalRun.id == eval_run_id,
            EvalRun.project_id == target_ds.project_id,
        ),
    )
    effective_status = func.coalesce(EvalCaseResult.derived_status, EvalCaseResult.status)
    rows = db.execute(
        scoped(ctx, EvalCaseResult)
        .add_columns(EvalCase)
        .join(
            EvalCase,
            (EvalCase.workspace_id == EvalCaseResult.workspace_id)
            & (EvalCase.id == EvalCaseResult.case_id),
        )
        .where(
            EvalCaseResult.eval_run_id == run.id,
            EvalCaseResult.id.in_(list(case_result_ids)),
            effective_status.in_(("FAIL", "ERROR")),
        )
    ).all()
    if len(rows) != len(set(case_result_ids)):
        raise invalid("Select distinct failed case results from this evaluation run")

    # F-03: Inherit source dataset, dataset version manifest, and bound snapshot egress restrictions!
    source_version = db.get(EvalDatasetVersion, run.dataset_version_id)
    source_dataset = (
        db.get(EvalDataset, source_version.dataset_id) if source_version is not None else None
    )
    source_manifest = (
        source_version.approval_manifest_json
        if source_version is not None and isinstance(source_version.approval_manifest_json, dict)
        else {}
    )
    source_auth_candidate_ids = [
        sid
        for sid in (
            run.reference_knowledge_snapshot_id,
            *(source_manifest.get("knowledge_snapshot_ids") or ()),
        )
        if isinstance(sid, str) and sid
    ]
    source_runtime_ids = [
        sid
        for sid in (run.runtime_knowledge_snapshot_id,)
        if isinstance(sid, str) and sid
    ]
    source_snaps, _ = _load_snapshot_bundle(
        db, ctx, target_ds.project_id, [*source_auth_candidate_ids, *source_runtime_ids]
    )
    snaps_by_id = {s.id: s for s in source_snaps}
    inherited_auth_snap_ids = sorted(
        {
            sid
            for sid in source_auth_candidate_ids
            if sid in snaps_by_id and snaps_by_id[sid].authority_tier in ("T1", "T2")
        }
    )
    inherited_runtime_snap_ids = sorted(
        {sid for sid in source_runtime_ids if sid in snaps_by_id}
    )
    source_allow_external = (
        (bool(source_dataset.allow_external_llm) if source_dataset is not None else False)
        and source_manifest.get("inherited_allow_external_llm", True) is not False
        and all(bool(s.allow_external_llm) for s in source_snaps)
    )
    stage_contributor_manifest = {
        "source_eval_run_id": run.id,
        "source_dataset_id": source_dataset.id if source_dataset is not None else None,
        "source_dataset_version_id": run.dataset_version_id,
        "authoritative_snapshot_ids": inherited_auth_snap_ids,
        "runtime_snapshot_ids": inherited_runtime_snap_ids,
        "source_allow_external_llm": source_allow_external,
        "effective_allow_external_llm": bool(target_ds.allow_external_llm) and source_allow_external,
    }

    existing = list(
        db.scalars(
            scoped(ctx, EvaluationCandidate).where(
                EvaluationCandidate.dataset_id == target_ds.id,
                EvaluationCandidate.approval_status != "REJECTED",
            )
        )
    )
    seen_sigs = {_semantic_case_signature(c.case_json) for c in existing}
    seen_keys = {c.case_key for c in existing}
    created: list[EvaluationCandidate] = []
    rejected: list[RejectedDraftView] = []
    ctx_sha = hashlib.sha256(f"eval_run:{run.id}".encode()).hexdigest()

    for res_row, case_row in rows:
        orig = case_doc(case_row)
        orig_spec = (
            orig.get("case_verification_spec_json")
            if isinstance(orig.get("case_verification_spec_json"), Mapping)
            else {}
        )
        cand_key = f"reg-{_slug_part(orig['case_key'], 40)}"
        draft = {
            **orig,
            "case_key": cand_key,
            "is_critical": True,
            "probe_id": "failure_regression",
            "family": f"reg-{_slug_part(orig['case_key'], 32)}",
            "grader_preference": _grader_preference_from_case(orig),
            "source_evaluation_mode": orig.get("evaluation_mode"),
            "rule_statement": str(
                orig_spec.get("rule_statement")
                or "Satisfy the approved business and contract expectations verified for this scenario."
            ),
            "design_rationale": f"Staged from failed eval run {run.id} ({res_row.failure_reason or 'FAIL'}).",
            "defect_hypothesis": f"Regression candidate from failed eval run {run.id} ({res_row.failure_reason or 'FAIL'})",
            "historical_ref": {
                "eval_run_id": run.id,
                "case_result_id": res_row.id,
                "source_case_key": orig["case_key"],
            },
        }
        built, err = _validate_and_build_candidate(
            raw_draft=draft,
            ctx=ctx,
            target_dataset=target_ds,
            playbook=None,
            producer="HUMAN",
            generation_config={"source": "eval_failure_stage"},
            context_sha256=ctx_sha,
            context_role="test_design",
            snapshots_by_id={s.id: s for s in source_snaps},
            items_by_id={},
            approved_note_ids=set(),
            egress_summary={
                "external_llm_allowed": bool(target_ds.allow_external_llm) and source_allow_external,
                "reason": "AUTHORIZED" if source_allow_external else "DATASET_EGRESS_RESTRICTED",
            },
            seen_signatures=seen_sigs,
            seen_keys=seen_keys,
            contributor_allow_external=source_allow_external,
            contributor_manifest=stage_contributor_manifest,
            inherited_authoritative_snapshot_ids=inherited_auth_snap_ids,
            trusted_historical_ref=True,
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
    db.flush()
    for row in created:
        append(db, ctx, "evaluation_candidate.stage_failure", "evaluation_candidate", row.id)
    views = [EvaluationCandidateView.model_validate(r) for r in created]
    db.commit()
    return StageCandidatesResponse(candidates=views, rejected=rejected)


def _normalize_trace_input_payload(payload: Any) -> dict[str, Any] | None:
    if payload is None:
        return None
    if isinstance(payload, dict):
        return dict(payload) if payload else None
    if isinstance(payload, str) and not payload.strip():
        return None
    return {"input": payload}


def stage_from_langfuse_traces(
    db: Session,
    ctx: AccessContext,
    dataset_id: str,
    *,
    traces: Sequence[FailedTraceSample],
    source_filter: Mapping[str, Any] | None = None,
) -> StageCandidatesResponse:
    """Stage redacted failed Langfuse traces strictly as DRAFT candidates requiring human approval."""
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
    seen_sigs = {_semantic_case_signature(c.case_json) for c in existing}
    seen_keys = {c.case_key for c in existing}
    seen_trace_ids = {
        str(tid)
        for c in existing
        if isinstance(c.provenance_json, Mapping)
        and isinstance(c.provenance_json.get("historical_evidence"), Mapping)
        and (tid := c.provenance_json["historical_evidence"].get("langfuse_trace_id"))
    }
    created: list[EvaluationCandidate] = []
    rejected: list[RejectedDraftView] = []
    ctx_sha = digest({"source": "langfuse_trace", "filter": dict(source_filter or {})})

    for trace in traces:
        cand_key = f"lf-{_slug_part(trace.trace_id, 40)}"
        if trace.trace_id in seen_trace_ids:
            rejected.append(RejectedDraftView(case_key=cand_key, reason="DUPLICATE_CANDIDATE"))
            continue
        input_json = _normalize_trace_input_payload(trace.input_payload)
        if input_json is None:
            rejected.append(RejectedDraftView(case_key=cand_key, reason="EMPTY_TRACE_INPUT"))
            continue
        tags = ["langfuse", "failed-trace", *trace.tags]
        score_note = f" (score={trace.score})" if trace.score is not None else ""
        name_note = f" ({trace.name})" if trace.name else ""
        draft: dict[str, Any] = {
            "case_key": cand_key,
            "category": "observability_regression",
            "tags_json": tags,
            "is_critical": False,
            "requires_authoritative_verification": False,
            "probe_id": "failure_regression",
            "family": f"lf-{_slug_part(trace.trace_id, 32)}",
            "grader_preference": "HUMAN_REVIEW",
            "rule_statement": (
                "Review imported failed Langfuse trace and specify verified expected behavior "
                "before human approval."
            ),
            "design_rationale": f"Imported failed Langfuse trace {trace.trace_id}{name_note}.",
            "defect_hypothesis": f"Regression candidate from failed Langfuse trace {trace.trace_id}{score_note}.",
            "input_json": input_json,
            "expected_output_json": None,
            "expected_tools_json": None,
            "expected_contexts_json": None,
            "historical_ref": {
                "langfuse_trace_id": trace.trace_id,
                "trace_name": trace.name,
                "external_trace_url": trace.trace_url,
                "score": str(trace.score) if trace.score is not None else None,
                "tags": list(trace.tags),
                "timestamp": trace.timestamp.isoformat() if trace.timestamp else None,
                "observed_output": trace.output_payload,
                "metadata": dict(trace.metadata),
            },
        }
        built, err = _validate_and_build_candidate(
            raw_draft=draft,
            ctx=ctx,
            target_dataset=target_ds,
            playbook=None,
            producer="HUMAN",
            generation_config={"source": "langfuse_trace", "filter": dict(source_filter or {})},
            context_sha256=ctx_sha,
            context_role="observability",
            snapshots_by_id={},
            items_by_id={},
            approved_note_ids=set(),
            egress_summary={
                "external_llm_allowed": bool(target_ds.allow_external_llm),
                "reason": "AUTHORIZED" if target_ds.allow_external_llm else "DATASET_EGRESS_RESTRICTED",
            },
            seen_signatures=seen_sigs,
            seen_keys=seen_keys,
            trusted_historical_ref=True,
            provenance_source="langfuse_trace",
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
        seen_trace_ids.add(trace.trace_id)

    db.flush()
    for row in created:
        append(db, ctx, "evaluation_candidate.import_langfuse_traces", "evaluation_candidate", row.id)
    views = [EvaluationCandidateView.model_validate(r) for r in created]
    db.commit()
    return StageCandidatesResponse(candidates=views, rejected=rejected)


def import_langfuse_traces(
    db: Session,
    ctx: AccessContext,
    dataset_id: str,
    data: ImportLangfuseTracesRequest,
    *,
    observability: ObservabilityProvider,
) -> StageCandidatesResponse:
    """Fetch failed traces from Langfuse outside the DB transaction and stage them as DRAFTs."""
    require_operator(ctx)
    dataset(db, ctx, dataset_id)
    raw_obs = db.scalar(
        select(Workspace.observability_settings_json).where(Workspace.id == ctx.workspace_id)
    )
    obs_settings = ObservabilitySettings.model_validate(raw_obs or {})
    if obs_settings.provider != "langfuse" or not obs_settings.enabled or not obs_settings.enable_trace_import:
        raise ServiceError(
            422,
            "LANGFUSE_TRACE_IMPORT_DISABLED",
            "Langfuse trace import is disabled in workspace observability settings",
        )
    # Commit short DB transaction before external HTTP I/O (AGENTS.md §5).
    db.commit()
    traces = observability.fetch_failed_traces(
        ctx,
        limit=data.limit,
        since=data.since,
        tag=data.tag,
        max_score=data.max_score,
    )
    return stage_from_langfuse_traces(
        db,
        ctx,
        dataset_id,
        traces=traces,
        source_filter=data.model_dump(mode="json"),
    )


def _sync_edit_author_verification_spec(
    case_dict: dict[str, Any], design: dict[str, Any]
) -> dict[str, Any] | None:
    """Sync author-controlled binary_rubrics/trajectory_policy on edit without retaining approval metadata."""
    raw_edit_spec = case_dict.get("case_verification_spec_json")
    clear_unspecified = raw_edit_spec is not None or case_dict.get("evaluation_mode") is not None
    for field in ("binary_rubrics", "trajectory_policy"):
        if isinstance(raw_edit_spec, Mapping) and raw_edit_spec.get(field) is not None:
            design[field] = raw_edit_spec[field]
        elif clear_unspecified:
            design.pop(field, None)
    author_spec = {
        field: design[field]
        for field in ("binary_rubrics", "trajectory_policy")
        if field in design
    }
    return author_spec or None


def _apply_candidate_edit_oracle_and_governance(
    db: Session,
    ctx: AccessContext,
    row: EvaluationCandidate,
    prov: dict[str, Any],
    data: CandidateEditRequest,
) -> dict[str, Any]:
    oracle = dict(prov.get("oracle") or {})
    if data.human_adjudication_note is not None:
        cleaned_note = data.human_adjudication_note.strip()
        oracle["human_adjudication_note"] = cleaned_note or None
    if data.oracle_note_ids is not None:
        req_ids = {str(nid) for nid in data.oracle_note_ids}
        approved_notes = (
            _load_fresh_approved_notes(db, ctx, row.project_id, req_ids)
            if req_ids
            else {}
        )
        raw_refs = [{"note_id": str(nid)} for nid in dict.fromkeys(data.oracle_note_ids)]
        verified_notes, note_err = _verify_oracle_note_refs(
            raw_refs, approved_notes, producer="HUMAN"
        )
        if note_err is not None:
            raise invalid(f"Invalid authoritative project note reference: {note_err}")
        oracle["note_refs"] = verified_notes
        if verified_notes:
            oracle["authority_kind"] = "APPROVED_PROJECT_NOTE"
            oracle["source_authority_tier"] = "APPROVED_PROJECT_NOTE"
            oracle["ref_integrity"] = "NOT_APPLICABLE"
        elif not oracle.get("spans"):
            oracle["authority_kind"] = "HUMAN_ADJUDICATION"
            oracle["source_authority_tier"] = "HUMAN_ADJUDICATION"
            oracle["ref_integrity"] = "NOT_APPLICABLE"
        notes_allow_ext = all(
            approved_notes.get(str(nr.get("note_id") or ""), {}).get("allow_external_llm")
            is not False
            for nr in verified_notes
        )
        gov = dict(prov.get("governance") or {})
        target_ds = dataset(db, ctx, row.dataset_id)
        kn = prov.get("knowledge") if isinstance(prov.get("knowledge"), Mapping) else {}
        snaps = kn.get("snapshots") if isinstance(kn.get("snapshots"), list) else ()
        snaps_allow_ext = all(
            s.get("allow_external_llm") is not False
            for s in snaps
            if isinstance(s, Mapping)
        )
        contrib = dict(gov.get("contributor_manifest") or {})
        source_allow_ext = contrib.get("source_allow_external_llm", True) is not False
        effective_allow_ext = (
            bool(target_ds.allow_external_llm)
            and snaps_allow_ext
            and source_allow_ext
            and notes_allow_ext
        )
        contrib["referenced_note_ids"] = sorted(
            {str(nr.get("note_id") or "") for nr in verified_notes if nr.get("note_id")}
        )
        contrib["notes_allow_external_llm"] = notes_allow_ext
        contrib["effective_allow_external_llm"] = effective_allow_ext
        gov["contributor_manifest"] = contrib
        gov["allow_external_llm"] = effective_allow_ext
        egress_sum = dict(gov.get("egress_summary") or {})
        egress_sum["external_llm_allowed"] = effective_allow_ext
        egress_sum["reason"] = (
            "AUTHORIZED"
            if effective_allow_ext
            else (
                "NOTE_EGRESS_RESTRICTED"
                if not notes_allow_ext
                else (
                    "KNOWLEDGE_EGRESS_RESTRICTED"
                    if not snaps_allow_ext
                    else "DATASET_EGRESS_RESTRICTED"
                )
            )
        )
        gov["egress_summary"] = egress_sum
        prov["governance"] = gov

    oracle.pop("support_confirmed_by", None)
    oracle.pop("support_confirmed_at", None)
    oracle["oracle_support_status"] = "UNCONFIRMED"
    return oracle


def _candidate_has_expectation_or_oracle_anchor(
    case_json: Mapping[str, Any],
    design: Mapping[str, Any],
    oracle: Mapping[str, Any],
) -> bool:
    has_expectation = (
        case_json.get("expected_output_json") not in (None, {})
        or case_json.get("expected_tools_json") is not None
        or case_json.get("expected_contexts_json") is not None
        or bool(design.get("binary_rubrics"))
        or bool(design.get("trajectory_policy"))
    )
    if has_expectation:
        return True
    has_oracle_anchor = (
        bool(oracle.get("spans"))
        or bool(oracle.get("note_refs"))
        or bool(str(oracle.get("human_adjudication_note") or "").strip())
    )
    return has_oracle_anchor


def edit_candidate(
    db: Session,
    ctx: AccessContext,
    candidate_id: str,
    data: CandidateEditRequest,
) -> EvaluationCandidateView:
    """Edit a candidate draft; any edit immediately invalidates prior human approval."""
    require_operator(ctx)
    row = one(
        db, scoped(ctx, EvaluationCandidate).where(EvaluationCandidate.id == candidate_id)
    )
    if row.version_no != data.version_no:
        raise conflict("Version mismatch")
    if row.published_dataset_version_id is not None:
        raise conflict("Published candidates are immutable; create a new draft instead")
    if row.approval_status == "SUPERSEDED":
        raise ServiceError(
            409,
            "CANDIDATE_SUPERSEDED",
            "Superseded candidates are immutable; create a new draft instead",
        )

    case_dict = data.case.model_dump()
    if is_assertion_envelope(case_dict["expected_output_json"]):
        try:
            case_dict["expected_output_json"] = validate_assertion_envelope(
                case_dict["expected_output_json"]
            )
        except ValueError as exc:
            raise invalid(f"Invalid $aof_assertions: {exc}") from None
        if is_tautological_assertion(case_dict["expected_output_json"]):
            raise invalid("Tautological assertions are not allowed")

    prov = dict(row.provenance_json or {})
    design = dict(prov.get("test_design") or {})
    if data.defect_hypothesis is not None:
        design["defect_hypothesis"] = data.defect_hypothesis.strip()
    io_contract, io_sha = _load_project_io_contract(db, ctx, row.project_id)
    coverage = analyze_assertion_coverage(
        case_dict["expected_output_json"],
        io_contract,
        expected_tools=case_dict["expected_tools_json"],
        expected_contexts=case_dict["expected_contexts_json"],
    )
    author_spec = _sync_edit_author_verification_spec(case_dict, design)
    has_det_expectation = (
        case_dict["expected_output_json"] not in (None, {})
        or case_dict["expected_tools_json"] is not None
        or case_dict["expected_contexts_json"] is not None
        or bool(design.get("trajectory_policy"))
    )
    if data.grader_preference is not None:
        design["grader_preference"] = data.grader_preference
        rec_mode, rec_verifier = _recommend_evaluation_mode(data.grader_preference)
        design["recommended_evaluation_mode"] = rec_mode
        design["recommended_semantic_verifier"] = rec_verifier
    elif prov.get("source") == "failure_log_import":
        if has_det_expectation and not design.get("binary_rubrics"):
            design["grader_preference"] = "DETERMINISTIC"
            design["recommended_evaluation_mode"] = "DETERMINISTIC_COMPONENT"
            design["recommended_semantic_verifier"] = "NONE"
        elif not has_det_expectation:
            inferred_pref = "JUDGE" if design.get("binary_rubrics") else "HUMAN_REVIEW"
            design["grader_preference"] = inferred_pref
            rec_mode, rec_verifier = _recommend_evaluation_mode(inferred_pref)
            design["recommended_evaluation_mode"] = rec_mode
            design["recommended_semantic_verifier"] = rec_verifier

    producer_kind = str((prov.get("producer") or {}).get("kind") or "")
    rec_mode = str(design.get("recommended_evaluation_mode") or "DETERMINISTIC_COMPONENT")
    design["coverage_warnings"] = list(coverage.warnings)
    design["control_signal_only"] = coverage.control_signal_only
    design["unverified_answer_body"] = coverage.unverified_answer_body
    design["asserted_paths"] = [list(p) for p in coverage.asserted_paths]
    design["requires_scope_decision"] = bool(
        coverage.control_signal_only
        and rec_mode == "DETERMINISTIC_COMPONENT"
        and (producer_kind == "NATIVE_LLM" or case_dict.get("requires_authoritative_verification"))
    )
    if io_sha is not None:
        design["sut_contract_sha256"] = io_sha
    design["uses_declarative_assertions"] = is_assertion_envelope(
        case_dict["expected_output_json"]
    )
    design["semantic_signature"] = _semantic_case_signature(case_dict)
    prov["test_design"] = design
    prov["oracle"] = _apply_candidate_edit_oracle_and_governance(db, ctx, row, prov, data)

    # Invalidate approval immediately on edit, clearing approval/platform-owned fields while
    # preserving validated author-controlled binary_rubrics and trajectory_policy (P1-09).
    case_dict["evaluation_mode"] = None
    case_dict["case_verification_spec_json"] = author_spec
    prov["approval"] = {
        "status": "DRAFT",
        "approved_content_sha256": None,
        "approved_by": None,
        "reviewed_at": None,
        "reason": None,
        "evaluation_mode": None,
        "semantic_verifier": None,
    }
    row.case_key = case_dict["case_key"]
    row.case_json = case_dict
    row.provenance_json = prov
    row.content_sha256 = candidate_content_sha256(case_dict, prov)
    row.approval_status = "DRAFT"
    row.approved_content_sha256 = None
    row.approved_by = None
    row.reviewed_at = None
    row.review_reason = None
    row.version_no += 1
    db.flush()
    append(db, ctx, "evaluation_candidate.edit", "evaluation_candidate", row.id)
    view = EvaluationCandidateView.model_validate(row)
    db.commit()
    return view


def _resolve_approved_verification_mode(
    case_json: dict[str, Any],
    design: Mapping[str, Any],
    oracle: Mapping[str, Any],
    data: CandidateReviewRequest,
) -> tuple[str, str]:
    if design.get("requires_scope_decision") and data.evaluation_mode is None:
        raise ServiceError(
            422,
            "COVERAGE_SCOPE_DECISION_REQUIRED",
            "Assertions only cover control signals without verifying the answer body; explicitly choose evaluation_mode='HYBRID' or 'DETERMINISTIC_COMPONENT'",
        )
    final_mode = str(
        data.evaluation_mode
        or design.get("recommended_evaluation_mode")
        or "DETERMINISTIC_COMPONENT"
    )
    has_deterministic = (
        case_json.get("expected_output_json") not in (None, {})
        or case_json.get("expected_tools_json") is not None
        or case_json.get("expected_contexts_json") is not None
        or (isinstance(design.get("trajectory_policy"), Mapping) and bool(design["trajectory_policy"]))
    )
    if final_mode in ("DETERMINISTIC_COMPONENT", "HYBRID") and not has_deterministic:
        raise ServiceError(
            422,
            "DETERMINISTIC_ASSERTION_REQUIRED",
            f"evaluation_mode '{final_mode}' requires at least one deterministic expectation",
        )
    if final_mode == "DETERMINISTIC_COMPONENT":
        if isinstance(design.get("binary_rubrics"), list) and design["binary_rubrics"]:
            raise ServiceError(
                422,
                "INVALID_VERIFICATION_CONTRACT",
                "binary_rubrics requires evaluation_mode 'HYBRID' or 'SEMANTIC_OR_HUMAN'",
            )
        if data.semantic_verifier in ("JUDGE", "HUMAN_REVIEW"):
            raise ServiceError(
                422,
                "INVALID_SEMANTIC_VERIFIER",
                "DETERMINISTIC_COMPONENT cannot use JUDGE or HUMAN_REVIEW semantic_verifier",
            )
        if design.get("control_signal_only"):
            case_json["requires_authoritative_verification"] = False
        return final_mode, "NONE"

    inherited_verifier = design.get("recommended_semantic_verifier")
    if data.semantic_verifier is not None:
        final_verifier = str(data.semantic_verifier)
    elif inherited_verifier in ("JUDGE", "HUMAN_REVIEW"):
        final_verifier = str(inherited_verifier)
    else:
        final_verifier = "JUDGE"
    if final_verifier not in ("JUDGE", "HUMAN_REVIEW"):
        raise ServiceError(
            422,
            "INVALID_SEMANTIC_VERIFIER",
            f"evaluation_mode '{final_mode}' requires semantic_verifier 'JUDGE' or 'HUMAN_REVIEW'",
        )
    if oracle.get("authority_kind") == "KNOWLEDGE_T1_T2":
        case_json["requires_authoritative_verification"] = True
    return final_mode, final_verifier


def review_candidate(
    db: Session,
    ctx: AccessContext,
    candidate_id: str,
    data: CandidateReviewRequest,
) -> EvaluationCandidateView:
    """Human-only content-hash-bound approval or rejection of an EvaluationCandidate."""
    require_operator(ctx)
    if ctx.principal.machine:
        raise ServiceError(
            403,
            "HUMAN_APPROVAL_REQUIRED",
            "Machine principals cannot approve or reject evaluation candidates",
        )
    row = one(
        db, scoped(ctx, EvaluationCandidate).where(EvaluationCandidate.id == candidate_id)
    )
    if row.published_dataset_version_id is not None:
        raise ServiceError(
            409,
            "CANDIDATE_ALREADY_PUBLISHED",
            "Published candidates are immutable and cannot be reviewed again",
        )
    if row.approval_status == "SUPERSEDED":
        raise ServiceError(
            409,
            "CANDIDATE_SUPERSEDED",
            "Superseded candidates are immutable and cannot be reviewed",
        )
    if row.version_no != data.version_no:
        raise conflict("Version mismatch")
    recomputed = candidate_content_sha256(row.case_json, row.provenance_json)
    if row.content_sha256 != recomputed or row.content_sha256 != data.expected_content_sha256:
        raise conflict("Candidate content changed since review preview; refresh before approving")

    now = utcnow()
    case_json = dict(row.case_json or {})
    prov = dict(row.provenance_json or {})
    design = dict(prov.get("test_design") or {})
    oracle = dict(prov.get("oracle") or {})
    producer_kind = str((prov.get("producer") or {}).get("kind") or "")
    authority_kind = str(oracle.get("authority_kind") or "")

    approved_mode: str | None = None
    approved_verifier: str | None = None
    if data.decision == "APPROVED":
        if prov.get("source") == "failure_log_import" and not _candidate_has_expectation_or_oracle_anchor(
            case_json, design, oracle
        ):
            raise ServiceError(
                422,
                "ORACLE_ANCHOR_REQUIRED",
                "Imported failure observation carries only T4/T5 runtime evidence; anchor an authoritative oracle or expected outcome before approving",
            )
        needs_support_confirm = authority_kind == "KNOWLEDGE_T1_T2" or (
            authority_kind == "APPROVED_PROJECT_NOTE" and producer_kind == "NATIVE_LLM"
        )
        if needs_support_confirm and not data.confirm_oracle_support:
            raise ServiceError(
                422,
                "ORACLE_SUPPORT_CONFIRMATION_REQUIRED",
                f"Approving a {authority_kind} candidate requires explicit confirmation that the cited oracle supports the expected outcome",
            )
        if data.confirm_oracle_support:
            oracle["oracle_support_status"] = "HUMAN_CONFIRMED"
            oracle["support_confirmed_by"] = ctx.principal.id
            oracle["support_confirmed_at"] = now.isoformat()
        elif authority_kind == "HUMAN_ADJUDICATION":
            oracle["oracle_support_status"] = "HUMAN_CONFIRMED"
        else:
            oracle.setdefault("oracle_support_status", "UNCONFIRMED")
        approved_mode, approved_verifier = _resolve_approved_verification_mode(
            case_json, design, oracle, data
        )
        case_json["evaluation_mode"] = approved_mode
    else:
        oracle.pop("support_confirmed_by", None)
        oracle.pop("support_confirmed_at", None)
        oracle["oracle_support_status"] = "REJECTED"
        case_json["evaluation_mode"] = None

    prov["oracle"] = oracle
    new_content_sha = candidate_content_sha256(case_json, prov)
    row.case_json = case_json
    row.content_sha256 = new_content_sha
    row.approval_status = data.decision
    row.reviewed_at = now
    row.review_reason = data.reason.strip() if data.reason else None
    if data.decision == "APPROVED":
        row.approved_content_sha256 = new_content_sha
        row.approved_by = ctx.principal.id
    else:
        row.approved_content_sha256 = None
        row.approved_by = None

    prov["approval"] = {
        "status": data.decision,
        "approved_content_sha256": row.approved_content_sha256,
        "approved_by": row.approved_by,
        "reviewed_at": now.isoformat(),
        "reason": row.review_reason,
        "evaluation_mode": approved_mode,
        "semantic_verifier": approved_verifier,
    }
    row.provenance_json = prov
    row.version_no += 1
    db.flush()
    append(
        db,
        ctx,
        f"evaluation_candidate.{data.decision.lower()}",
        "evaluation_candidate",
        row.id,
    )
    view = EvaluationCandidateView.model_validate(row)
    db.commit()
    return view


def publish_approved_candidates(
    db: Session,
    ctx: AccessContext,
    dataset_id: str,
    data: PublishApprovedRequest,
) -> tuple[dict[str, Any], bool]:
    """Publish selected approved candidates into a new immutable Dataset Version via datasets.publish()."""
    require_operator(ctx)
    if ctx.principal.machine:
        raise ServiceError(
            403,
            "HUMAN_APPROVAL_REQUIRED",
            "Human operator approval is required to publish a Dataset Version",
        )
    target_ds = dataset(db, ctx, dataset_id)
    candidate_ids = [str(cid) for cid in data.candidate_ids]
    unique_ids = list(dict.fromkeys(candidate_ids))
    rows = list(
        db.scalars(
            scoped(ctx, EvaluationCandidate).where(
                EvaluationCandidate.id.in_(unique_ids),
                EvaluationCandidate.dataset_id == target_ds.id,
            )
        )
    )
    if len(rows) != len(unique_ids):
        raise invalid("Unknown evaluation candidate IDs")

    merged: dict[str, dict[str, Any]] = {}
    if data.base_version_tag:
        _, base_cases = export(db, ctx, target_ds.id, data.base_version_tag)
        for c in base_cases:
            merged[c["case_key"]] = c

    seen_new_keys: set[str] = set()
    for row in rows:
        key = row.case_key
        if key in seen_new_keys:
            raise conflict(f"Duplicate candidate case_key '{key}' in publish batch")
        seen_new_keys.add(key)
        merged[key] = dict(row.case_json)

    version_row, created = publish(
        db,
        ctx,
        target_ds.id,
        data.version_tag,
        list(merged.values()),
        approval_binding=ApprovalBinding(
            mode="CANDIDATE_APPROVAL",
            candidate_ids=tuple(unique_ids),
            base_version_tag=data.base_version_tag,
        ),
    )
    db.commit()
    return record(version_row), created
