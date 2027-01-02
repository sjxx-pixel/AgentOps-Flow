"""Oracle provenance verification, contract validation, and candidate model builder."""


import json
from typing import Any, Mapping, Sequence

from sqlalchemy.orm import Session

from app.core.context import AccessContext
from app.core.db import scoped
from app.models import (
    EvalDataset,
    KnowledgeSnapshot,
    KnowledgeSnapshotItem,
    ProjectContextNote,
)
from app.schemas.evaluations import (
    CaseInput,
)
from app.schemas.projects import SutContract

from .assertions import (
    ASSERTION_ENVELOPE_KEY,
    analyze_assertion_coverage,
    is_assertion_envelope,
    is_tautological_assertion,
    validate_assertion_envelope,
)
from .citations import verify_exact_utf8_span
from .datasets import (
    AUTHORITATIVE_NOTE_KINDS,
    candidate_content_sha256,
    canonical,
    find_exact_utf8_span,
    format_note_source_text,
    is_sut_origin_note,
)
from .playbooks import (
    LoadedPlaybook,
    ProbeApplicability,
    evaluate_probe_applicability,
)
from .candidate_templates import (
    AUTHORITATIVE_TIERS,
    GENERATOR_VERSION,
    _HARD_ORACLE_REJECTION_PREFIXES,
    _ensure_family_tag,
    _is_sut_origin_snapshot,
    _semantic_case_signature,
    _slug_part,
    _template_unsupported_probes,
    _utf8_quote_span,
)

def _check_single_oracle_ref(
    ref: Any,
    snapshots_by_id: Mapping[str, KnowledgeSnapshot],
    items_by_id: Mapping[str, KnowledgeSnapshotItem],
    blocked_ext: set[str],
) -> tuple[dict[str, Any] | None, str | None]:
    if not isinstance(ref, Mapping):
        return None, "MALFORMED_ORACLE_REF"
    sid = str(ref.get("snapshot_id") or "")
    iid = str(ref.get("item_id") or "")
    snap = snapshots_by_id.get(sid)
    if snap is None:
        return None, f"UNKNOWN_ORACLE_SNAPSHOT:{sid}"
    if snap.authority_tier not in AUTHORITATIVE_TIERS:
        return None, f"NON_AUTHORITATIVE_ORACLE_TIER:{snap.authority_tier}"
    if _is_sut_origin_snapshot(snap):
        return None, "SUT_DERIVED_ORACLE_FORBIDDEN"
    item = items_by_id.get(iid)
    if item is None or item.snapshot_id != snap.id:
        return None, f"UNKNOWN_ORACLE_ITEM:{iid}"
    if item.external_id in blocked_ext:
        return None, f"UNRESOLVED_AUTHORITY_CONFLICT:{item.external_id}"
    quote = ref.get("quote")
    if not isinstance(quote, str) or not quote.strip():
        return None, "EMPTY_ORACLE_QUOTE"
    b_start = ref.get("byte_start")
    b_end = ref.get("byte_end")
    if type(b_start) is not int or type(b_end) is not int:
        located = _utf8_quote_span(item.content_text, quote)
        if located is None:
            return None, "ORACLE_QUOTE_NOT_FOUND_IN_ITEM"
        b_start, b_end = located
    ok, reason = verify_exact_utf8_span(item.content_text, b_start, b_end, quote)
    if not ok:
        return None, f"ORACLE_SPAN_INVALID:{reason}"
    return {
        "snapshot_id": snap.id,
        "snapshot_sha256": snap.content_sha256,
        "item_id": item.id,
        "item_sha256": item.content_sha256,
        "authority_tier": snap.authority_tier,
        "byte_start": b_start,
        "byte_end": b_end,
        "quote": quote,
    }, None


def _verify_oracle_refs(
    raw_refs: Sequence[Mapping[str, Any]],
    snapshots_by_id: Mapping[str, KnowledgeSnapshot],
    items_by_id: Mapping[str, KnowledgeSnapshotItem],
    conflicting_external_ids: set[str] | None = None,
) -> tuple[list[dict[str, Any]], str | None]:
    """Verify all oracle refs; hard anti-circularity violations always take precedence regardless of ref order."""
    verified: list[dict[str, Any]] = []
    blocked_ext = conflicting_external_ids or set()
    first_soft_err: str | None = None
    for ref in raw_refs:
        span, err = _check_single_oracle_ref(ref, snapshots_by_id, items_by_id, blocked_ext)
        if err is not None:
            if err.startswith(_HARD_ORACLE_REJECTION_PREFIXES):
                return [], err
            if first_soft_err is None:
                first_soft_err = err
            continue
        assert span is not None
        verified.append(span)
    if first_soft_err is not None:
        return [], first_soft_err
    return verified, None


def _resolve_verified_historical_ref(
    raw_draft: Mapping[str, Any],
    case_dict: Mapping[str, Any],
    *,
    producer: str,
    verified_historical_records: Mapping[str, Mapping[str, Any]] | None,
    trusted_historical_ref: bool = False,
) -> tuple[dict[str, Any] | None, bool, str | None]:
    raw_val = raw_draft.get("historical_ref")
    if raw_val is None:
        return None, False, None
    if not isinstance(raw_val, Mapping):
        return None, False, "INVALID_HISTORICAL_REF"
    raw_hist_ref = dict(raw_val)
    cr_id = str(raw_hist_ref.get("case_result_id") or "")
    if verified_historical_records is not None and cr_id and cr_id in verified_historical_records:
        rec = verified_historical_records[cr_id]
        ref_run = raw_hist_ref.get("eval_run_id")
        ref_key = raw_hist_ref.get("source_case_key")
        rec_doc = rec.get("case_doc") or {}
        run_matches = ref_run is not None and str(ref_run) == str(rec.get("eval_run_id"))
        key_matches = (
            isinstance(ref_key, str)
            and bool(ref_key.strip())
            and ref_key == str(rec.get("case_key"))
        )
        expected_matches = (
            producer == "HUMAN"
            or (
                canonical(case_dict.get("input_json")) == canonical(rec_doc.get("input_json"))
                and canonical(case_dict.get("expected_output_json"))
                == canonical(rec_doc.get("expected_output_json"))
                and canonical(case_dict.get("expected_tools_json"))
                == canonical(rec_doc.get("expected_tools_json"))
                and canonical(case_dict.get("expected_contexts_json"))
                == canonical(rec_doc.get("expected_contexts_json"))
            )
        )
        if run_matches and key_matches and expected_matches:
            return (
                {
                    "eval_run_id": str(rec["eval_run_id"]),
                    "case_result_id": cr_id,
                    "source_case_key": str(rec["case_key"]),
                },
                True,
                None,
            )
    elif (
        producer == "HUMAN"
        and trusted_historical_ref
        and (
            raw_hist_ref.get("diagnostic_report_id")
            or raw_hist_ref.get("case_result_id")
            or raw_hist_ref.get("langfuse_trace_id")
            or raw_hist_ref.get("failure_record_id")
        )
    ):
        return raw_hist_ref, False, None
    return None, False, "INVALID_HISTORICAL_REF"


def _validate_draft_against_contract(
    case_dict: Mapping[str, Any],
    io_contract: SutContract | None,
    *,
    producer: str,
    allow_extra_keys: bool,
    validate_human: bool = False,
) -> str | None:
    if io_contract is None or (producer == "HUMAN" and not validate_human):
        return None
    input_err = io_contract.validate_input_payload(
        case_dict["input_json"], allow_extra_keys=allow_extra_keys
    )
    if input_err is not None:
        return input_err
    if is_assertion_envelope(case_dict["expected_output_json"]):
        for pred in case_dict["expected_output_json"][ASSERTION_ENVELOPE_KEY]["all"]:
            if not io_contract.is_declared_response_path(pred["path"]):
                joined = ".".join(str(seg) for seg in pred["path"])
                return f"CONTRACT_UNDECLARED_ASSERTION_PATH:{joined}"
    return None


def _recommend_evaluation_mode(grader_preference: str) -> tuple[str, str]:
    pref = grader_preference.strip().upper()
    if pref == "HYBRID":
        return "HYBRID", "JUDGE"
    if pref == "JUDGE":
        return "SEMANTIC_OR_HUMAN", "JUDGE"
    if pref == "HUMAN_REVIEW":
        return "SEMANTIC_OR_HUMAN", "HUMAN_REVIEW"
    return "DETERMINISTIC_COMPONENT", "NONE"


def _extract_strings(value: Any, out: list[str]) -> None:
    if isinstance(value, str):
        out.append(value)
    elif isinstance(value, Mapping):
        for k, v in value.items():
            out.append(str(k))
            _extract_strings(v, out)
    elif isinstance(value, list):
        for item in value:
            _extract_strings(item, out)


def _note_searchable_segments(note: Mapping[str, Any]) -> list[str]:
    """Return independent searchable segments without synthetic cross-element concatenation (F07)."""
    segments: list[str] = []
    title = note.get("title")
    if isinstance(title, str) and title:
        segments.append(title)
    body = note.get("body_json")
    if body is not None:
        segments.append(json.dumps(body, ensure_ascii=False, sort_keys=True))
        _extract_strings(body, segments)
    return segments


def _verify_oracle_note_refs(
    raw_note_refs: Sequence[Any],
    approved_notes_by_id: Mapping[str, Mapping[str, Any]],
    *,
    producer: str,
) -> tuple[list[dict[str, Any]], str | None]:
    verified: list[dict[str, Any]] = []
    for ref in raw_note_refs:
        if not isinstance(ref, Mapping):
            return [], "MALFORMED_ORACLE_NOTE_REF"
        nid = str(ref.get("note_id") or "").strip()
        note = approved_notes_by_id.get(nid)
        if note is None or is_sut_origin_note(note.get("body_json")):
            return [], f"UNKNOWN_OR_UNAPPROVED_ORACLE_NOTE:{nid}"
        kind = str(note.get("kind") or "")
        if kind not in AUTHORITATIVE_NOTE_KINDS:
            return [], f"NON_AUTHORITATIVE_ORACLE_NOTE_KIND:{kind}"
        title = str(note.get("title") or "")
        canonical_text = format_note_source_text(kind, title, note.get("body_json"))
        has_quote_field = "quote" in ref and ref.get("quote") is not None
        raw_quote = ref.get("quote")
        quote: str | None = None
        byte_start: int | None = None
        byte_end: int | None = None
        if producer == "NATIVE_LLM" or has_quote_field:
            if not isinstance(raw_quote, str) or not raw_quote.strip():
                return [], "EMPTY_ORACLE_NOTE_QUOTE"
            quote = raw_quote.strip()
            span = find_exact_utf8_span(canonical_text, quote)
            if span is None:
                return [], "ORACLE_NOTE_QUOTE_NOT_FOUND"
            byte_start, byte_end = span
        note_sha = str(note.get("content_sha256") or "")
        entry: dict[str, Any] = {
            "note_id": nid,
            "kind": kind,
            "title": title,
            "content_sha256": note_sha,
            "note_sha256": note_sha,
            "quote": quote,
        }
        if byte_start is not None and byte_end is not None:
            entry["byte_start"] = byte_start
            entry["byte_end"] = byte_end
        verified.append(entry)
    return verified, None


def _load_project_io_contract(
    db: Session, ctx: AccessContext, project_id: str
) -> tuple[SutContract | None, str | None]:
    note = db.scalar(
        scoped(ctx, ProjectContextNote).where(
            ProjectContextNote.project_id == project_id,
            ProjectContextNote.kind == "IO_CONTRACT",
            ProjectContextNote.review_status == "APPROVED",
        )
    )
    if note is None:
        return None, None
    try:
        return SutContract.model_validate(note.body_json), note.content_sha256
    except ValueError:
        return None, None


def _validate_case_and_assertions(
    raw_draft: Mapping[str, Any],
    seen_keys: set[str],
    family: str,
    *,
    recommended_mode: str = "DETERMINISTIC_COMPONENT",
) -> tuple[dict[str, Any] | None, str | None]:
    raw_tags_val = raw_draft.get("tags_json")
    raw_tags: list[Any] = raw_tags_val if isinstance(raw_tags_val, list) else []
    tags = _ensure_family_tag([str(t) for t in raw_tags], family)
    base_key = str(raw_draft.get("case_key") or f"cand-{len(seen_keys) + 1}").strip()[:150]
    case_key = base_key
    suffix = 2
    while case_key in seen_keys:
        case_key = f"{base_key[:144]}-{suffix}"
        suffix += 1
    raw_spec = raw_draft.get("case_verification_spec_json")
    author_spec: dict[str, Any] = {}
    if isinstance(raw_spec, Mapping):
        if raw_spec.get("binary_rubrics") is not None:
            author_spec["binary_rubrics"] = raw_spec["binary_rubrics"]
        if raw_spec.get("trajectory_policy") is not None:
            author_spec["trajectory_policy"] = raw_spec["trajectory_policy"]
    draft_mode = raw_draft.get("evaluation_mode") or (recommended_mode if author_spec else None)
    try:
        validated_case = CaseInput.model_validate(
            {
                "case_key": case_key,
                "category": str(raw_draft.get("category") or "general")[:80],
                "tags_json": tags,
                "is_critical": bool(raw_draft.get("is_critical", False)),
                "requires_authoritative_verification": bool(
                    raw_draft.get("requires_authoritative_verification", False)
                ),
                "input_json": raw_draft.get("input_json"),
                "expected_output_json": raw_draft.get("expected_output_json"),
                "expected_tools_json": raw_draft.get("expected_tools_json"),
                "expected_contexts_json": raw_draft.get("expected_contexts_json"),
                **(
                    {"evaluation_mode": draft_mode, "case_verification_spec_json": author_spec}
                    if author_spec
                    else {}
                ),
            }
        )
    except ValueError:
        return None, "INVALID_CASE_SCHEMA"

    case_dict = validated_case.model_dump()
    has_traj_policy = bool(author_spec.get("trajectory_policy"))
    if (
        recommended_mode != "SEMANTIC_OR_HUMAN"
        and case_dict["expected_output_json"] is None
        and case_dict["expected_tools_json"] is None
        and case_dict["expected_contexts_json"] is None
        and not has_traj_policy
    ):
        return None, "EMPTY_EXPECTATION"
    if is_assertion_envelope(case_dict["expected_output_json"]):
        try:
            case_dict["expected_output_json"] = validate_assertion_envelope(
                case_dict["expected_output_json"]
            )
        except ValueError as exc:
            return None, f"INVALID_ASSERTION:{exc}"
        if is_tautological_assertion(case_dict["expected_output_json"]):
            return None, "TAUTOLOGICAL_ASSERTION"
    return case_dict, None


def _extract_design_traceability(
    raw_draft: Mapping[str, Any],
    *,
    producer: str,
    playbook: LoadedPlaybook | None,
    allowed_probe_ids: set[str] | None,
) -> tuple[str, str, str, str | None]:
    raw_rule = raw_draft.get("rule_statement")
    raw_rat = raw_draft.get("design_rationale")
    raw_probe = raw_draft.get("probe_id")
    if producer == "NATIVE_LLM":
        if not isinstance(raw_rule, str) or not raw_rule.strip():
            return "", "", "", "MISSING_RULE_STATEMENT"
        if not isinstance(raw_rat, str) or not raw_rat.strip():
            return "", "", "", "MISSING_DESIGN_RATIONALE"
        if playbook is not None:
            valid_probes = (
                allowed_probe_ids
                if allowed_probe_ids is not None
                else {p.probe_id for p in playbook.probes}
            )
            if not isinstance(raw_probe, str) or raw_probe not in valid_probes:
                return "", "", "", "INVALID_PROBE_ID"
    rule_statement = raw_rule.strip()[:500] if isinstance(raw_rule, str) else ""
    design_rationale = raw_rat.strip()[:500] if isinstance(raw_rat, str) else ""
    probe_id = raw_probe.strip() if isinstance(raw_probe, str) and raw_probe.strip() else "manual"
    return rule_statement, design_rationale, probe_id, None


def _resolve_oracle_evidence(
    raw_draft: Mapping[str, Any],
    *,
    producer: str,
    snapshots_by_id: Mapping[str, KnowledgeSnapshot],
    items_by_id: Mapping[str, KnowledgeSnapshotItem],
    approved_notes_by_id: Mapping[str, Mapping[str, Any]],
    conflicting_external_ids: set[str] | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str | None, str | None]:
    """Verify snapshot oracle spans and approved project-note refs; returns (spans, note_refs, downgrade_reason, hard_err)."""
    raw_oracle_refs = raw_draft.get("oracle_refs")
    if raw_oracle_refs is not None and not isinstance(raw_oracle_refs, list):
        return [], [], None, "MALFORMED_ORACLE_REFS"
    raw_note_refs_val = raw_draft.get("oracle_note_refs")
    if raw_note_refs_val is not None and not isinstance(raw_note_refs_val, list):
        return [], [], None, "MALFORMED_ORACLE_NOTE_REFS"
    raw_note_refs_list: list[Any] = list(raw_note_refs_val) if raw_note_refs_val is not None else []
    snap_refs: list[Any] = []
    if raw_oracle_refs is not None:
        for ref in raw_oracle_refs:
            if (
                isinstance(ref, Mapping)
                and ref.get("note_id")
                and not ref.get("snapshot_id")
                and not ref.get("item_id")
            ):
                raw_note_refs_list.append(ref)
            else:
                snap_refs.append(ref)

    verified_spans: list[dict[str, Any]] = []
    downgrade_reason: str | None = None
    if snap_refs:
        verified_spans, err = _verify_oracle_refs(
            snap_refs,
            snapshots_by_id,
            items_by_id,
            conflicting_external_ids=conflicting_external_ids,
        )
        if err:
            if producer == "NATIVE_LLM" and not err.startswith(_HARD_ORACLE_REJECTION_PREFIXES):
                verified_spans = []
                downgrade_reason = err
            else:
                return [], [], None, err

    verified_notes: list[dict[str, Any]] = []
    if raw_note_refs_list:
        verified_notes, note_err = _verify_oracle_note_refs(
            raw_note_refs_list, approved_notes_by_id, producer=producer
        )
        if note_err:
            if producer == "NATIVE_LLM":
                verified_notes = []
                if downgrade_reason is None:
                    downgrade_reason = note_err
            else:
                return [], [], None, note_err

    return verified_spans, verified_notes, downgrade_reason, None


def _build_oracle_provenance(
    *,
    verified_oracle_spans: list[dict[str, Any]],
    verified_note_refs: list[dict[str, Any]],
    hist_ref: dict[str, Any] | None,
    is_exploratory: bool,
    human_oracle_note: str | None,
    oracle_downgrade_reason: str | None,
) -> dict[str, Any]:
    if verified_oracle_spans:
        authority_kind = "KNOWLEDGE_T1_T2"
        source_authority_tier = (
            "T1_KNOWLEDGE"
            if any(sp.get("authority_tier") == "T1" for sp in verified_oracle_spans)
            else "T2_KNOWLEDGE"
        )
        ref_integrity = "VERIFIED_EXACT_SPAN"
    elif verified_note_refs:
        authority_kind = "APPROVED_PROJECT_NOTE"
        source_authority_tier = "APPROVED_PROJECT_NOTE"
        ref_integrity = (
            "VERIFIED_EXACT_SPAN"
            if all(
                bool(n.get("quote"))
                and type(n.get("byte_start")) is int
                and type(n.get("byte_end")) is int
                for n in verified_note_refs
            )
            else "NOT_APPLICABLE"
        )
    elif hist_ref and (
        hist_ref.get("case_result_id")
        or hist_ref.get("diagnostic_report_id")
        or hist_ref.get("langfuse_trace_id")
    ):
        authority_kind = "HISTORICAL_CASE"
        source_authority_tier = "HISTORICAL_CASE"
        ref_integrity = "NOT_APPLICABLE"
    elif is_exploratory:
        authority_kind = "EXPLORATORY"
        source_authority_tier = "EXPLORATORY"
        ref_integrity = "FAILED" if oracle_downgrade_reason is not None else "NOT_APPLICABLE"
    else:
        authority_kind = "HUMAN_ADJUDICATION"
        source_authority_tier = "HUMAN_ADJUDICATION"
        ref_integrity = "NOT_APPLICABLE"

    oracle_prov: dict[str, Any] = {
        "authority_kind": authority_kind,
        "ref_integrity": ref_integrity,
        "source_authority_tier": source_authority_tier,
        "oracle_support_status": "UNCONFIRMED",
        "spans": verified_oracle_spans,
        "note_refs": verified_note_refs,
        "human_adjudication_note": human_oracle_note,
    }
    if oracle_downgrade_reason is not None:
        oracle_prov["downgrade_reason"] = oracle_downgrade_reason
    return oracle_prov


def _validate_and_build_candidate(
    *,
    raw_draft: Mapping[str, Any],
    ctx: AccessContext,
    target_dataset: EvalDataset,
    playbook: LoadedPlaybook | None,
    producer: str,
    generation_config: dict[str, Any],
    context_sha256: str,
    context_role: str,
    snapshots_by_id: Mapping[str, KnowledgeSnapshot],
    items_by_id: Mapping[str, KnowledgeSnapshotItem],
    approved_note_ids: set[str],
    egress_summary: dict[str, Any],
    seen_signatures: set[str],
    seen_keys: set[str],
    io_contract: SutContract | None = None,
    io_contract_sha256: str | None = None,
    approved_notes_by_id: Mapping[str, Mapping[str, Any]] | None = None,
    allowed_probe_ids: set[str] | None = None,
    conflicting_external_ids: set[str] | None = None,
    verified_historical_records: Mapping[str, Mapping[str, Any]] | None = None,
    contributor_allow_external: bool | None = None,
    contributor_manifest: dict[str, Any] | None = None,
    inherited_authoritative_snapshot_ids: Sequence[str] | None = None,
    validate_human_contract: bool = False,
    trusted_historical_ref: bool = False,
    provenance_source: str | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    rule_statement, design_rationale, probe_id, trace_err = _extract_design_traceability(
        raw_draft,
        producer=producer,
        playbook=playbook,
        allowed_probe_ids=allowed_probe_ids,
    )
    if trace_err is not None:
        return None, trace_err

    grader_preference = str(raw_draft.get("grader_preference") or "DETERMINISTIC")
    rec_mode, rec_verifier = _recommend_evaluation_mode(grader_preference)
    family = str(raw_draft.get("family") or raw_draft.get("category") or "general")
    case_dict, case_err = _validate_case_and_assertions(
        raw_draft, seen_keys, family, recommended_mode=rec_mode
    )
    if case_dict is None or case_err is not None:
        return None, case_err
    case_key = case_dict["case_key"]

    notes_lookup: Mapping[str, Mapping[str, Any]] = (
        approved_notes_by_id
        if approved_notes_by_id is not None
        else {nid: {"note_id": nid, "kind": "RULE", "title": "", "content_sha256": ""} for nid in approved_note_ids}
    )
    verified_oracle_spans, verified_note_refs, oracle_downgrade_reason, oracle_hard_err = (
        _resolve_oracle_evidence(
            raw_draft,
            producer=producer,
            snapshots_by_id=snapshots_by_id,
            items_by_id=items_by_id,
            approved_notes_by_id=notes_lookup,
            conflicting_external_ids=conflicting_external_ids,
        )
    )
    if oracle_hard_err is not None:
        return None, oracle_hard_err

    hist_ref, hist_ref_verified, hist_err = _resolve_verified_historical_ref(
        raw_draft,
        case_dict,
        producer=producer,
        verified_historical_records=verified_historical_records,
        trusted_historical_ref=trusted_historical_ref,
    )
    if hist_err is not None:
        return None, hist_err
    human_oracle_note = (
        str(raw_draft["human_adjudication_note"]).strip()
        if isinstance(raw_draft.get("human_adjudication_note"), str)
        and raw_draft["human_adjudication_note"].strip()
        else None
    )

    contract_err = _validate_draft_against_contract(
        case_dict,
        io_contract,
        producer=producer,
        allow_extra_keys=hist_ref_verified,
        validate_human=validate_human_contract,
    )
    if contract_err is not None:
        return None, contract_err

    is_exploratory = False
    if not verified_oracle_spans and not verified_note_refs and hist_ref is None:
        if producer == "NATIVE_LLM":
            is_exploratory = True
            case_dict["requires_authoritative_verification"] = False
            case_dict["is_critical"] = False
        elif producer != "HUMAN":
            return None, "MISSING_AUTHORITATIVE_ORACLE"

    sig = _semantic_case_signature(case_dict)
    if sig in seen_signatures:
        return None, "DUPLICATE_CANDIDATE"

    coverage = analyze_assertion_coverage(
        case_dict["expected_output_json"],
        io_contract,
        expected_tools=case_dict["expected_tools_json"],
        expected_contexts=case_dict["expected_contexts_json"],
    )
    requires_scope_decision = bool(
        coverage.control_signal_only
        and rec_mode == "DETERMINISTIC_COMPONENT"
        and (producer == "NATIVE_LLM" or case_dict.get("requires_authoritative_verification"))
    )

    # 5. Assemble complete 11-group provenance
    inherited_auth_ids = (
        set()
        if is_exploratory
        else {
            sid
            for sid in (inherited_authoritative_snapshot_ids or ())
            if sid in snapshots_by_id and snapshots_by_id[sid].authority_tier in ("T1", "T2")
        }
    )
    referenced_snap_ids = (
        []
        if is_exploratory
        else sorted({o["snapshot_id"] for o in verified_oracle_spans} | inherited_auth_ids)
    )
    snap_records = [
        {
            "snapshot_id": sid,
            "content_sha256": snapshots_by_id[sid].content_sha256,
            "authority_tier": snapshots_by_id[sid].authority_tier,
            "allow_external_llm": snapshots_by_id[sid].allow_external_llm,
        }
        for sid in referenced_snap_ids
        if sid in snapshots_by_id
    ]
    notes_allow_ext = all(
        (approved_notes_by_id or {})
        .get(str(nr.get("note_id") or ""), {})
        .get("allow_external_llm")
        is not False
        for nr in verified_note_refs
    )
    allow_ext = (
        bool(target_dataset.allow_external_llm)
        and all(s["allow_external_llm"] for s in snap_records)
        and notes_allow_ext
        and (contributor_allow_external if contributor_allow_external is not None else True)
    )
    effective_egress_summary = dict(egress_summary)
    if not notes_allow_ext:
        effective_egress_summary["external_llm_allowed"] = False
        effective_egress_summary["reason"] = "NOTE_EGRESS_RESTRICTED"
    effective_contrib_manifest = dict(contributor_manifest or {})
    if verified_note_refs:
        effective_contrib_manifest["referenced_note_ids"] = sorted(
            {str(nr.get("note_id") or "") for nr in verified_note_refs if nr.get("note_id")}
        )
        effective_contrib_manifest["notes_allow_external_llm"] = notes_allow_ext
        effective_contrib_manifest["effective_allow_external_llm"] = allow_ext
    oracle_prov = _build_oracle_provenance(
        verified_oracle_spans=verified_oracle_spans,
        verified_note_refs=verified_note_refs,
        hist_ref=hist_ref,
        is_exploratory=is_exploratory,
        human_oracle_note=human_oracle_note,
        oracle_downgrade_reason=oracle_downgrade_reason,
    )

    provenance: dict[str, Any] = {
        "scope": {
            "workspace_id": ctx.workspace_id,
            "project_id": target_dataset.project_id,
            "dataset_id": target_dataset.id,
        },
        "producer": {
            "kind": producer,
            "actor": ctx.principal.id,
            "generator_version": GENERATOR_VERSION,
        },
        "generation_config": generation_config,
        "methodology": {
            "playbook_id": playbook.playbook_id if playbook else None,
            "playbook_version": playbook.version if playbook else None,
            "playbook_sha256": playbook.version_sha256 if playbook else None,
            "probe_id": probe_id,
        },
        "project_context": {
            "consumer_role": context_role,
            "digest_sha256": context_sha256,
        },
        "knowledge": {
            "snapshots": snap_records,
        },
        "historical_evidence": hist_ref or {},
        "oracle": oracle_prov,
        "test_design": {
            "rule_statement": rule_statement,
            "design_rationale": design_rationale,
            "defect_hypothesis": str(raw_draft.get("defect_hypothesis") or "")[:500],
            "family": _slug_part(family, 48),
            "grader_preference": grader_preference,
            "recommended_evaluation_mode": rec_mode,
            "recommended_semantic_verifier": rec_verifier,
            "source_evaluation_mode": raw_draft.get("source_evaluation_mode"),
            "coverage_warnings": list(coverage.warnings),
            "control_signal_only": coverage.control_signal_only,
            "unverified_answer_body": coverage.unverified_answer_body,
            "asserted_paths": [list(p) for p in coverage.asserted_paths],
            "requires_scope_decision": requires_scope_decision,
            "sut_contract_sha256": io_contract_sha256,
            "uses_declarative_assertions": is_assertion_envelope(
                case_dict["expected_output_json"]
            ),
            "semantic_signature": sig,
            **(
                {"binary_rubrics": case_dict["case_verification_spec_json"]["binary_rubrics"]}
                if isinstance(case_dict.get("case_verification_spec_json"), Mapping)
                and case_dict["case_verification_spec_json"].get("binary_rubrics") is not None
                else {}
            ),
            **(
                {"trajectory_policy": case_dict["case_verification_spec_json"]["trajectory_policy"]}
                if isinstance(case_dict.get("case_verification_spec_json"), Mapping)
                and case_dict["case_verification_spec_json"].get("trajectory_policy") is not None
                else {}
            ),
        },
        "governance": {
            "sensitivity_level": target_dataset.sensitivity_level,
            "allow_external_llm": allow_ext,
            "contributor_manifest": effective_contrib_manifest,
            "egress_summary": effective_egress_summary,
        },
        "approval": {
            "status": "DRAFT",
            "approved_content_sha256": None,
            "approved_by": None,
            "reviewed_at": None,
            "reason": None,
            "evaluation_mode": None,
            "semantic_verifier": None,
        },
    }
    if provenance_source is not None:
        provenance["source"] = provenance_source
    content_sha = candidate_content_sha256(case_dict, provenance)
    seen_signatures.add(sig)
    seen_keys.add(case_key)
    return {
        "case_key": case_key,
        "case_json": case_dict,
        "provenance_json": provenance,
        "content_sha256": content_sha,
    }, None


_DATA_RESTRICTED_EGRESS_REASONS = frozenset(
    {
        "DATASET_EGRESS_RESTRICTED",
        "KNOWLEDGE_EGRESS_RESTRICTED",
        "NOTE_EGRESS_RESTRICTED",
        "PROJECT_ARCHIVED",
    }
)


def _compute_contributor_governance(
    *,
    target_ds: EvalDataset,
    snapshots: Sequence[KnowledgeSnapshot],
    approved_notes: Sequence[Mapping[str, Any]],
    historical_failures: Sequence[Mapping[str, Any]],
    egress_summary: Mapping[str, Any],
    producer: str = "NATIVE_TEMPLATE",
) -> tuple[bool, dict[str, Any]]:
    """Compute unified contributor data-egress allowance across dataset, snapshots, notes, and history (F-03/P2-1).

    Decouples candidate data-level egress restriction from whether a workspace external LLM endpoint is
    currently configured (so offline NATIVE_TEMPLATE on unrestricted sources stays publishable).
    """
    all_snaps_allow = all(bool(s.allow_external_llm) for s in snapshots)
    all_notes_allow = all(n.get("allow_external_llm") is not False for n in approved_notes)
    reason = str(egress_summary.get("reason") or "")
    data_egress_ok = (
        reason not in _DATA_RESTRICTED_EGRESS_REASONS
        and (
            producer == "NATIVE_TEMPLATE"
            or egress_summary.get("external_llm_allowed") is not False
        )
    )
    allow_external = (
        bool(target_ds.allow_external_llm)
        and all_snaps_allow
        and all_notes_allow
        and data_egress_ok
    )
    manifest = {
        "dataset_id": target_ds.id,
        "snapshot_ids": sorted({s.id for s in snapshots}),
        "note_ids": sorted({str(n.get("note_id") or "") for n in approved_notes if n.get("note_id")}),
        "historical_eval_run_ids": sorted(
            {str(f.get("eval_run_id") or "") for f in historical_failures if f.get("eval_run_id")}
        ),
        "all_snapshots_allow_external_llm": all_snaps_allow,
        "all_notes_allow_external_llm": all_notes_allow,
        "effective_allow_external_llm": allow_external,
    }
    return allow_external, manifest


def _evaluate_generation_applicability(
    playbook: LoadedPlaybook,
    *,
    producer: str,
    io_contract: SutContract | None,
    available_inputs: set[str],
    has_out_of_scope_topics: bool,
    requested_probes: list[str] | None,
) -> tuple[list[ProbeApplicability], set[str]]:
    unsupported = (
        _template_unsupported_probes(io_contract)
        if producer == "NATIVE_TEMPLATE" and io_contract is not None
        else {}
    )
    applicability = evaluate_probe_applicability(
        playbook,
        available_inputs=available_inputs,
        requested_probes=requested_probes,
        unsupported_probes=unsupported,
    )
    if producer == "NATIVE_TEMPLATE" and not has_out_of_scope_topics:
        applicability = [
            ProbeApplicability(
                probe_id=p.probe_id,
                status="NOT_APPLICABLE",
                reason="Missing required inputs: out_of_scope_topics",
                missing_inputs=("out_of_scope_topics",),
            )
            if p.probe_id == "negative_and_recovery" and p.status == "APPLICABLE"
            else p
            for p in applicability
        ]
    return applicability, {p.probe_id for p in applicability if p.status == "APPLICABLE"}


def _resolve_runtime_snapshot(
    snapshots: Sequence[KnowledgeSnapshot],
    snapshots_by_id: Mapping[str, KnowledgeSnapshot],
    explicit_id: Any,
) -> KnowledgeSnapshot | None:
    rt_snap = snapshots_by_id.get(str(explicit_id)) if explicit_id else None
    if rt_snap is None:
        return next(
            (s for s in snapshots if s.authority_tier == "T4" and not _is_sut_origin_snapshot(s)),
            None,
        )
    return None if _is_sut_origin_snapshot(rt_snap) else rt_snap


def _load_fresh_approved_notes(
    db: Session,
    ctx: AccessContext,
    project_id: str,
    authorized_note_ids: set[str],
) -> dict[str, dict[str, Any]]:
    """Reload strictly authorized, approved, non-SUT/non-T5 authoritative notes from DB (F03)."""
    if not authorized_note_ids:
        return {}
    fresh_notes = list(
        db.scalars(
            scoped(ctx, ProjectContextNote).where(
                ProjectContextNote.project_id == project_id,
                ProjectContextNote.id.in_(sorted(authorized_note_ids)),
                ProjectContextNote.review_status == "APPROVED",
            )
        )
    )
    return {
        n.id: {
            "note_id": n.id,
            "kind": n.kind,
            "title": n.title,
            "body_json": n.body_json,
            "content_sha256": n.content_sha256,
            "allow_external_llm": bool(n.allow_external_llm),
        }
        for n in fresh_notes
        if n.kind in AUTHORITATIVE_NOTE_KINDS and not is_sut_origin_note(n.body_json)
    }

