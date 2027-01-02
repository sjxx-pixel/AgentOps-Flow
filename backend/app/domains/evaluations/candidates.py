"""Governed Test Agent, candidate generation, 11-group provenance, and human approval workflow.

Lives inside `domains/evaluations/` (ADR-0009, ADR-0016 — no separate test_assets/playbooks domain).
Depends strictly on `audit`, `projects`, `workspaces`, and `knowledge`.
Commits short DB transactions before and after external LLM I/O.
"""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from sqlalchemy.orm import Session

from app.adapters.protocols import (
    CandidateGenerationRequest,
    CandidateGenerator,
    EgressPolicy,
)
from app.core.context import AccessContext
from app.core.db import one, scoped
from app.core.errors import ServiceError, conflict
from app.domains.audit import append
from app.domains.projects import load_project, require_operator
from app.models import (
    EvaluationCandidate,
    KnowledgeSnapshot,
    KnowledgeSnapshotItem,
    TestGenerationRun,
)
from app.models.base import utcnow
from app.schemas.evaluations import (
    NATIVE_LLM_DEFAULT_MAX_CANDIDATES,
    NATIVE_LLM_DEFAULT_MAX_TOKENS,
    NATIVE_LLM_DEFAULT_TIMEOUT_SECONDS,
    NATIVE_TEMPLATE_DEFAULT_MAX_CANDIDATES,
    EvaluationCandidateView,
    GenerateCandidatesRequest,
    RejectedDraftView,
    TestGenerationRunView,
)
from app.schemas.projects import SutContract

from .assertions import (
    assertion_grammar_prompt_contract,
)
from .datasets import (
    dataset,
    digest,
)
from .playbooks import (
    LoadedPlaybook,
    load_playbook,
)
from .candidate_staging import (
    edit_candidate,
    import_langfuse_traces,
    publish_approved_candidates,
    review_candidate,
    stage_agent_candidates,
    stage_from_diagnostic_cases,
    stage_from_eval_failure,
    stage_from_langfuse_traces,
    stage_human_candidates,
)
from .failure_flywheel import (
    import_failure_logs,
    preview_failure_logs,
)
from .candidate_templates import (
    AUTHORITATIVE_TIERS,
    GENERATOR_VERSION,
    OBSERVATION_ONLY_TIERS,
    _collect_authority_conflicts,
    _detect_available_inputs,
    _is_sut_origin_snapshot,
    _load_historical_failures,
    _load_snapshot_bundle,
    _resolve_io_contract,
    _sanitize_generator_context,
    _semantic_case_signature,
    _template_failure_drafts,
    _template_note_drafts,
)
from .candidate_validation import (
    _compute_contributor_governance,
    _evaluate_generation_applicability,
    _load_fresh_approved_notes,
    _resolve_runtime_snapshot,
    _validate_and_build_candidate,
    _validate_case_and_assertions as _validate_case_and_assertions,
)

def _resolve_generation_limits(
    data: GenerateCandidatesRequest,
) -> tuple[int, int | None, int | None]:
    if data.producer == "NATIVE_LLM":
        max_candidates = (
            data.max_candidates
            if data.max_candidates is not None
            else NATIVE_LLM_DEFAULT_MAX_CANDIDATES
        )
        max_tokens = (
            data.max_tokens if data.max_tokens is not None else NATIVE_LLM_DEFAULT_MAX_TOKENS
        )
        timeout_seconds = (
            data.timeout_seconds
            if data.timeout_seconds is not None
            else NATIVE_LLM_DEFAULT_TIMEOUT_SECONDS
        )
        return max_candidates, max_tokens, timeout_seconds
    max_candidates = (
        data.max_candidates
        if data.max_candidates is not None
        else NATIVE_TEMPLATE_DEFAULT_MAX_CANDIDATES
    )
    return max_candidates, None, None


def _build_llm_generation_request(
    *,
    playbook: LoadedPlaybook,
    applicable_ids: set[str],
    context_projection: dict[str, Any],
    io_contract: SutContract | None,
    auth_snapshots: Sequence[KnowledgeSnapshot],
    items_by_snap: Mapping[str, list[KnowledgeSnapshotItem]],
    rt_snap: KnowledgeSnapshot | None,
    historical_failures: Sequence[Mapping[str, Any]],
    conflicting_external_ids: set[str],
    data: GenerateCandidatesRequest,
    max_candidates: int,
    max_tokens: int,
    timeout_seconds: int,
) -> CandidateGenerationRequest:
    """Materialize immutable generation request BEFORE db.commit() so zero ORM attributes load after commit."""
    auth_item_payload: tuple[dict[str, Any], ...] = tuple(
        {
            "snapshot_id": s.id,
            "authority_tier": s.authority_tier,
            "item_id": item.id,
            "external_id": item.external_id,
            "title": item.title,
            "content_text": item.content_text[:2000],
        }
        for s in auth_snapshots
        for item in items_by_snap.get(s.id, [])[:8]
        if item.external_id not in conflicting_external_ids
    )
    rt_item_payload: tuple[dict[str, Any], ...] = (
        tuple(
            {
                "snapshot_id": rt_snap.id,
                "authority_tier": rt_snap.authority_tier,
                "item_id": item.id,
                "external_id": item.external_id,
                "content_text": item.content_text[:1000],
            }
            for item in items_by_snap.get(rt_snap.id, [])[:8]
        )
        if rt_snap is not None and not _is_sut_origin_snapshot(rt_snap)
        else ()
    )
    selected_probe_ids = (
        set(data.probe_ids) if data.probe_ids else {p.probe_id for p in playbook.probes}
    )
    active_ids = applicable_ids or selected_probe_ids
    probe_strategies: tuple[dict[str, Any], ...] = tuple(
        {
            "probe_id": p.probe_id,
            "title": p.title,
            "preferred_grader": p.preferred_grader,
            "defect_strategy": p.defect_strategy,
        }
        for p in playbook.probes
        if p.probe_id in active_ids
    )
    return CandidateGenerationRequest(
        playbook_id=playbook.playbook_id,
        playbook_version=playbook.version,
        playbook_sha256=playbook.version_sha256,
        playbook_instructions=playbook.instructions_text,
        selected_probes=tuple(sorted(applicable_ids)),
        project_context=context_projection,
        authoritative_items=auth_item_payload,
        runtime_items=rt_item_payload,
        historical_failures=tuple(
            {
                "eval_run_id": f["eval_run_id"],
                "case_result_id": f["case_result_id"],
                "case_key": f["case_key"],
                "category": f["category"],
                "failure_reason": f["failure_reason"],
            }
            for f in historical_failures
        ),
        max_candidates=max_candidates,
        focus_notes=data.focus_notes,
        io_contract=io_contract.model_dump(mode="json") if io_contract is not None else None,
        playbook_examples=playbook.examples_json,
        probe_strategies=probe_strategies,
        assertion_grammar_spec=assertion_grammar_prompt_contract(),
        thinking_mode=data.thinking_mode,
        max_tokens=max_tokens,
        timeout_seconds=timeout_seconds,
    )


def _mark_generation_run_failed(
    db: Session, ctx: AccessContext, run_id: str, exc: Exception
) -> None:
    """Roll back any partial session state and transition TestGenerationRun to terminal FAILED (F-11)."""
    db.rollback()
    failed_run = one(db, scoped(ctx, TestGenerationRun).where(TestGenerationRun.id == run_id))
    failed_run.status = "FAILED"
    failed_run.error_message = str(exc)[:500]
    failed_run.finished_at = utcnow()
    failed_run.version_no += 1
    append(db, ctx, "test_generation_run.fail", "test_generation_run", failed_run.id)
    db.commit()


def generate_candidates(
    db: Session,
    ctx: AccessContext,
    dataset_id: str,
    data: GenerateCandidatesRequest,
    *,
    context_projection: dict[str, Any],
    context_sha256: str,
    egress_summary: dict[str, Any],
    llm_generator: CandidateGenerator | None = None,
) -> tuple[TestGenerationRunView, list[EvaluationCandidateView], list[RejectedDraftView]]:
    """Run governed Test Agent candidate generation (NATIVE_TEMPLATE or NATIVE_LLM).

    Commits short DB transactions before and after any external LLM I/O (zero ORM loads across I/O).
    """
    require_operator(ctx)
    target_ds = dataset(db, ctx, dataset_id)
    project = load_project(db, ctx, target_ds.project_id)
    if project.status != "ACTIVE":
        raise conflict("Archived projects cannot generate new evaluation candidates")

    sanitized_context = _sanitize_generator_context(context_projection)
    approved_notes = list(sanitized_context.get("approved_notes") or [])
    approved_note_ids = {str(n.get("note_id") or "") for n in approved_notes}
    approved_oracle_note_ids = {
        str(n.get("note_id") or "")
        for n in approved_notes
        if str(n.get("kind") or "") != "IO_CONTRACT"
    }
    io_contract, io_contract_note = _resolve_io_contract(approved_notes)
    if data.producer == "NATIVE_TEMPLATE" and io_contract is None:
        raise ServiceError(
            422,
            "IO_CONTRACT_REQUIRED",
            "An approved IO_CONTRACT project context note is required for NATIVE_TEMPLATE generation",
        )

    playbook = load_playbook(data.playbook_id, data.playbook_version)
    snap_ids = [str(s) for s in data.knowledge_snapshot_ids]
    if data.runtime_knowledge_snapshot_id:
        snap_ids.append(str(data.runtime_knowledge_snapshot_id))

    snapshots, items_by_snap = _load_snapshot_bundle(db, ctx, target_ds.project_id, snap_ids)
    snapshots_by_id = {s.id: s for s in snapshots}
    auth_snapshots = [
        s
        for s in snapshots
        if s.authority_tier in AUTHORITATIVE_TIERS and not _is_sut_origin_snapshot(s)
    ]
    rt_snap = _resolve_runtime_snapshot(
        snapshots, snapshots_by_id, data.runtime_knowledge_snapshot_id
    )
    conflicts_report, conflicting_ext_ids = _collect_authority_conflicts(
        auth_snapshots, items_by_snap, rt_snap
    )

    historical_failures = _load_historical_failures(
        db, ctx, target_ds.project_id, str(data.source_eval_run_id) if data.source_eval_run_id else None
    )
    verified_historical_records = {str(f["case_result_id"]): f for f in historical_failures}
    available_inputs, has_out_of_scope_topics = _detect_available_inputs(
        notes=approved_notes,
        auth_snapshots=auth_snapshots,
        runtime_snapshot=rt_snap,
        historical_failures=historical_failures,
    )
    applicability, applicable_ids = _evaluate_generation_applicability(
        playbook,
        producer=data.producer,
        io_contract=io_contract,
        available_inputs=available_inputs,
        has_out_of_scope_topics=has_out_of_scope_topics,
        requested_probes=data.probe_ids,
    )

    # Enforce transitive egress BEFORE creating/calling external LLM.
    if data.producer == "NATIVE_LLM":
        if not egress_summary.get("external_llm_allowed", False):
            raise ServiceError(
                403,
                "EGRESS_DENIED",
                f"External LLM test generation denied by transitive egress policy ({egress_summary.get('reason', 'RESTRICTED')})",
            )
        if llm_generator is None:
            raise ServiceError(
                503,
                "DEPENDENCY_UNAVAILABLE",
                "Configured LLM profile is required for NATIVE_LLM candidate generation",
            )

    contributor_allow_ext, contributor_manifest = _compute_contributor_governance(
        target_ds=target_ds,
        snapshots=[s for s in snapshots if not _is_sut_origin_snapshot(s)],
        approved_notes=approved_notes,
        historical_failures=historical_failures,
        egress_summary=egress_summary,
        producer=data.producer,
    )

    existing_candidates = list(
        db.scalars(
            scoped(ctx, EvaluationCandidate).where(
                EvaluationCandidate.dataset_id == target_ds.id,
                EvaluationCandidate.approval_status != "REJECTED",
            )
        )
    )
    seen_signatures = {_semantic_case_signature(c.case_json) for c in existing_candidates}
    seen_keys = {c.case_key for c in existing_candidates}

    max_candidates, max_tokens, timeout_seconds = _resolve_generation_limits(data)
    req_payload = data.model_dump(mode="json")
    gen_config: dict[str, Any] = {
        "producer": data.producer,
        "max_candidates": max_candidates,
        "model_profile_id": data.model_profile_id,
        "thinking_mode": data.thinking_mode if data.producer == "NATIVE_LLM" else None,
        "max_tokens": max_tokens,
        "timeout_seconds": timeout_seconds,
        "requested_probes": data.probe_ids or [p.probe_id for p in playbook.probes],
    }
    source_manifest: dict[str, Any] = {
        "knowledge_snapshot_ids": [s.id for s in snapshots if not _is_sut_origin_snapshot(s)],
        "authoritative_snapshot_ids": [s.id for s in auth_snapshots],
        "runtime_snapshot_id": rt_snap.id if rt_snap else None,
        "approved_note_ids": sorted(approved_note_ids),
        "io_contract_note_id": str(io_contract_note.get("note_id")) if io_contract_note else None,
        "source_eval_run_id": str(data.source_eval_run_id) if data.source_eval_run_id else None,
        "authority_conflicts_count": len(conflicts_report),
        "authority_conflicts": conflicts_report,
        "unresolved_conflict_external_ids": sorted(conflicting_ext_ids),
        "contributor_manifest": contributor_manifest,
        "rejected_drafts": [],
    }

    # Materialize ALL inputs & template drafts BEFORE db.commit() so zero ORM reads occur during I/O.
    precomputed_template_drafts: list[dict[str, Any]] = []
    llm_gen_req: CandidateGenerationRequest | None = None
    if data.producer == "NATIVE_TEMPLATE":
        assert io_contract is not None
        precomputed_template_drafts.extend(
            _template_note_drafts(
                approved_notes,
                io_contract,
                applicable_ids,
                max_candidates,
            )
        )
        if len(precomputed_template_drafts) < max_candidates:
            precomputed_template_drafts.extend(
                _template_failure_drafts(
                    historical_failures,
                    applicable_ids,
                    max_candidates - len(precomputed_template_drafts),
                )
            )
    else:
        assert max_tokens is not None and timeout_seconds is not None
        llm_gen_req = _build_llm_generation_request(
            playbook=playbook,
            applicable_ids=applicable_ids,
            context_projection=sanitized_context,
            io_contract=io_contract,
            auth_snapshots=auth_snapshots,
            items_by_snap=items_by_snap,
            rt_snap=rt_snap,
            historical_failures=historical_failures,
            conflicting_external_ids=conflicting_ext_ids,
            data=data,
            max_candidates=max_candidates,
            max_tokens=max_tokens,
            timeout_seconds=timeout_seconds,
        )

    run_row = TestGenerationRun(
        workspace_id=ctx.workspace_id,
        project_id=target_ds.project_id,
        dataset_id=target_ds.id,
        requested_by=ctx.principal.id,
        producer=data.producer,
        status="RUNNING",
        playbook_id=playbook.playbook_id,
        playbook_version=playbook.version,
        playbook_sha256=playbook.version_sha256,
        context_sha256=context_sha256,
        generation_config_json=gen_config,
        source_manifest_json=source_manifest,
        probe_applicability_json=[
            {
                "probe_id": p.probe_id,
                "status": p.status,
                "reason": p.reason,
                "missing_inputs": list(p.missing_inputs),
            }
            for p in applicability
        ],
        egress_json=egress_summary,
        request_sha256=digest(req_payload),
    )
    db.add(run_row)
    db.flush()
    append(db, ctx, "test_generation_run.start", "test_generation_run", run_row.id)
    run_id = run_row.id
    target_project_id = target_ds.project_id
    # Commit short DB transaction BEFORE external LLM I/O (AGENTS.md §5).
    db.commit()

    raw_drafts: list[dict[str, Any]] = []
    prompt_sha: str | None = None
    cost_usd = None
    try:
        if data.producer == "NATIVE_TEMPLATE":
            raw_drafts = precomputed_template_drafts
        else:
            assert llm_generator is not None and llm_gen_req is not None
            output = llm_generator.generate(
                ctx,
                llm_gen_req,
                EgressPolicy("model", bool(egress_summary.get("external_llm_allowed", False))),
            )
            raw_drafts = [dict(d) for d in output.drafts]
            prompt_sha = output.prompt_sha256
            cost_usd = output.cost_usd
            gen_config["model_name"] = output.model_name
            gen_config["protocol"] = output.protocol
            gen_config["prompt_sha256"] = prompt_sha

        # Short transaction AFTER generation: reload fresh rows, validate every draft & persist.
        fresh_ds = dataset(db, ctx, dataset_id)
        fresh_snaps, fresh_items_by_snap = _load_snapshot_bundle(
            db, ctx, target_project_id, snap_ids
        )
        fresh_snaps_by_id = {s.id: s for s in fresh_snaps}
        fresh_items_by_id = {
            item.id: item for items in fresh_items_by_snap.values() for item in items
        }
        fresh_notes_by_id = _load_fresh_approved_notes(
            db, ctx, target_project_id, approved_oracle_note_ids
        )
        io_contract_sha = (
            str(io_contract_note.get("content_sha256") or "") or None
            if io_contract_note is not None
            else None
        )
        run_row = one(db, scoped(ctx, TestGenerationRun).where(TestGenerationRun.id == run_id))
        created_rows: list[EvaluationCandidate] = []
        rejected_records: list[dict[str, str]] = []
        for idx, draft in enumerate(raw_drafts):
            raw_key = str(draft.get("case_key") or f"draft-{idx + 1}")
            if idx >= max_candidates:
                rejected_records.append(
                    {"case_key": raw_key, "reason": "MAX_CANDIDATES_EXCEEDED"}
                )
                continue
            built, err = _validate_and_build_candidate(
                raw_draft=draft,
                ctx=ctx,
                target_dataset=fresh_ds,
                playbook=playbook,
                producer=data.producer,
                generation_config=gen_config,
                context_sha256=context_sha256,
                context_role="test_design",
                snapshots_by_id=fresh_snaps_by_id,
                items_by_id=fresh_items_by_id,
                approved_note_ids=approved_oracle_note_ids,
                approved_notes_by_id=fresh_notes_by_id,
                egress_summary=egress_summary,
                seen_signatures=seen_signatures,
                seen_keys=seen_keys,
                io_contract=io_contract,
                io_contract_sha256=io_contract_sha,
                allowed_probe_ids=applicable_ids if data.producer == "NATIVE_LLM" else None,
                conflicting_external_ids=conflicting_ext_ids,
                verified_historical_records=verified_historical_records,
                contributor_allow_external=contributor_allow_ext,
                contributor_manifest=contributor_manifest,
            )
            if built is None or err is not None:
                rejected_records.append({"case_key": raw_key, "reason": err or "REJECTED"})
                continue
            row = EvaluationCandidate(
                workspace_id=ctx.workspace_id,
                project_id=fresh_ds.project_id,
                dataset_id=fresh_ds.id,
                generation_run_id=run_row.id,
                case_key=built["case_key"],
                case_json=built["case_json"],
                provenance_json=built["provenance_json"],
                content_sha256=built["content_sha256"],
                approval_status="DRAFT",
            )
            db.add(row)
            created_rows.append(row)

        updated_manifest = dict(run_row.source_manifest_json or {})
        updated_manifest["rejected_drafts"] = rejected_records
        run_row.source_manifest_json = updated_manifest
        run_row.status = "SUCCEEDED"
        run_row.generation_config_json = gen_config
        run_row.candidate_count = len(created_rows)
        run_row.rejected_draft_count = len(rejected_records)
        run_row.cost_usd = cost_usd
        run_row.finished_at = utcnow()
        run_row.version_no += 1
        db.flush()
        append(db, ctx, "test_generation_run.complete", "test_generation_run", run_row.id)
        run_view = TestGenerationRunView.model_validate(run_row)
        cand_views = [EvaluationCandidateView.model_validate(r) for r in created_rows]
        rejected_views = [RejectedDraftView.model_validate(r) for r in rejected_records]
        db.commit()
        return run_view, cand_views, rejected_views
    except Exception as exc:
        _mark_generation_run_failed(db, ctx, run_id, exc)
        raise


def list_generation_runs(
    db: Session, ctx: AccessContext, dataset_id: str
) -> list[TestGenerationRunView]:
    dataset(db, ctx, dataset_id)
    rows = db.scalars(
        scoped(ctx, TestGenerationRun)
        .where(TestGenerationRun.dataset_id == dataset_id)
        .order_by(TestGenerationRun.created_at.desc(), TestGenerationRun.id.desc())
        .limit(50)
    ).all()
    return [TestGenerationRunView.model_validate(r) for r in rows]


def list_candidates(
    db: Session,
    ctx: AccessContext,
    dataset_id: str,
    *,
    approval_status: str | None = None,
) -> list[EvaluationCandidateView]:
    dataset(db, ctx, dataset_id)
    query = scoped(ctx, EvaluationCandidate).where(
        EvaluationCandidate.dataset_id == dataset_id
    )
    if approval_status:
        query = query.where(EvaluationCandidate.approval_status == approval_status)
    rows = db.scalars(
        query.order_by(
            EvaluationCandidate.created_at.desc(), EvaluationCandidate.case_key.asc()
        ).limit(200)
    ).all()
    return [EvaluationCandidateView.model_validate(r) for r in rows]


__all__ = [
    "AUTHORITATIVE_TIERS",
    "GENERATOR_VERSION",
    "OBSERVATION_ONLY_TIERS",
    "edit_candidate",
    "generate_candidates",
    "import_failure_logs",
    "import_langfuse_traces",
    "list_candidates",
    "list_generation_runs",
    "preview_failure_logs",
    "publish_approved_candidates",
    "review_candidate",
    "stage_agent_candidates",
    "stage_from_diagnostic_cases",
    "stage_from_eval_failure",
    "stage_from_langfuse_traces",
    "stage_human_candidates",
]
