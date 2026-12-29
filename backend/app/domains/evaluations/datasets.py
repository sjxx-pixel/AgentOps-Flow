from collections.abc import Mapping
from dataclasses import dataclass
import hashlib
import json
from typing import Any

from sqlalchemy.exc import IntegrityError

from app.core.db import (
    immediate_write_transaction,
    one as one,
    page_rows as page_rows,
    record as record,
    scoped as scoped,
)
from app.core.errors import ServiceError, conflict as conflict, invalid as invalid
from app.domains.audit import append
from app.domains.knowledge.authority import verify_snapshot_integrity
from app.domains.projects import load_project, require_operator
from app.models import (
    EvalCase,
    EvalDataset,
    EvalDatasetVersion,
    EvaluationCandidate,
    ProjectContextNote,
)
from app.models.base import utcnow
from app.schemas.evaluations import CaseInput
from app.schemas.projects import SutContract

from .assertions import (
    analyze_assertion_coverage,
    is_assertion_envelope,
    is_tautological_assertion,
    validate_assertion_envelope,
)
from .citations import verify_exact_utf8_span

LIMIT = 32 * 1024**2
AUTHORITATIVE_NOTE_KINDS = frozenset(
    {"TOOL_CONTRACT", "RULE", "SPEC", "STATE_MACHINE", "CONSTRAINT"}
)
SUT_ORIGIN_MARKERS = frozenset(
    {
        "T5",
        "SUT_DERIVED",
        "SUT_README",
        "SUT_PROMPT",
        "SUT_OUTPUT",
        "SUT_CODE",
        "SUT_BEHAVIOR",
        "SUT_CONFIG",
    }
)
_VALID_EVALUATION_MODES = frozenset(
    {"DETERMINISTIC_COMPONENT", "HYBRID", "SEMANTIC_OR_HUMAN"}
)
_VALID_SEMANTIC_VERIFIERS = frozenset({"NONE", "JUDGE", "HUMAN_REVIEW"})
_ALLOWED_RAW_IMPORT_SPEC_KEYS = frozenset(
    {
        "spec_version",
        "evaluation_mode",
        "semantic_verifier",
        "rule_statement",
        "design_rationale",
        "requires_authoritative_verification",
        "binary_rubrics",
        "trajectory_policy",
    }
)
_SLICE2_DESIGN_KEYS = frozenset(
    {
        "recommended_evaluation_mode",
        "recommended_semantic_verifier",
        "coverage_warnings",
        "control_signal_only",
        "unverified_answer_body",
        "requires_scope_decision",
    }
)
_SLICE2_APPROVAL_KEYS = frozenset({"evaluation_mode", "semantic_verifier"})
_SLICE2_ORACLE_KEYS = frozenset({"ref_integrity", "source_authority_tier", "oracle_support_status"})


def is_sut_origin_note(body_json: Any) -> bool:
    """Return True if a ProjectContextNote carries T5 / SUT-derived origin markers."""
    if not isinstance(body_json, dict):
        return False
    if str(body_json.get("authority_tier") or "").upper() == "T5":
        return True
    origin = str(body_json.get("origin_kind") or body_json.get("source_origin") or "").upper()
    return origin in SUT_ORIGIN_MARKERS


@dataclass(frozen=True)
class ApprovalBinding:
    mode: str  # "CANDIDATE_APPROVAL" | "HUMAN_ATTESTED_IMPORT" | "HUMAN_PROMOTION"
    candidate_ids: tuple[str, ...] = ()
    base_version_tag: str | None = None
    source_eval_run_id: str | None = None


def canonical(value):
    return json.dumps(
        value,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
        allow_nan=False,
    ).encode()


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


_LEGACY_OMITTED_CASE_FIELDS = frozenset(
    {
        "requires_authoritative_verification",
        "evaluation_mode",
        "case_verification_spec_json",
    }
)


def canonical_case_for_digest(case_json: dict[str, Any]) -> dict[str, Any]:
    """Canonical case projection for content_sha256 preserving pre-0014/0016 legacy digests when new fields are unset."""
    doc = {
        name: case_json.get(name)
        for name in CaseInput.model_fields
        if name not in _LEGACY_OMITTED_CASE_FIELDS
    }
    if bool(case_json.get("requires_authoritative_verification", False)):
        doc["requires_authoritative_verification"] = True
    if case_json.get("evaluation_mode") is not None:
        doc["evaluation_mode"] = case_json["evaluation_mode"]
    if case_json.get("case_verification_spec_json") is not None:
        doc["case_verification_spec_json"] = case_json["case_verification_spec_json"]
    return doc


def semantic_case_signature(case_json: dict[str, Any] | Any) -> str:
    """Canonical signature over case inputs and expectations, independent of case_key/tags/flags."""
    if not isinstance(case_json, dict):
        return digest(case_json)
    return digest(
        {
            "input_json": case_json.get("input_json"),
            "expected_output_json": case_json.get("expected_output_json"),
            "expected_tools_json": case_json.get("expected_tools_json"),
            "expected_contexts_json": case_json.get("expected_contexts_json"),
        }
    )


def candidate_content_sha256(case_json: dict[str, Any], provenance_json: dict[str, Any]) -> str:
    """Compute immutable candidate content digest excluding mutable review decision fields."""
    immutable_prov = {k: v for k, v in provenance_json.items() if k != "approval"}
    oracle = immutable_prov.get("oracle")
    if isinstance(oracle, dict) and any(
        k in oracle
        for k in ("support_confirmed_by", "support_confirmed_at", "oracle_support_status")
    ):
        immutable_prov["oracle"] = {
            k: v
            for k, v in oracle.items()
            if k not in ("support_confirmed_by", "support_confirmed_at", "oracle_support_status")
        }
    return digest({"case_json": case_json, "provenance_json": immutable_prov})


def unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Duplicate JSON key")
    return obj


def dataset(db, ctx, identifier):
    return one(db, scoped(ctx, EvalDataset).where(EvalDataset.id == identifier))


def create(db, ctx, data):
    require_operator(ctx)
    with immediate_write_transaction(db):
        load_project(db, ctx, str(data.project_id))
        row = EvalDataset(workspace_id=ctx.workspace_id, **data.model_dump(mode="json"))
        db.add(row)
        db.flush()
        append(db, ctx, "eval_dataset.create", "eval_dataset", row.id)
        db.commit()
    return record(row)


def versions(ctx, identifier):
    return scoped(ctx, EvalDatasetVersion).where(EvalDatasetVersion.dataset_id == identifier)


def case_rows(db, ctx, version_id):
    return db.scalars(
        scoped(ctx, EvalCase)
        .where(EvalCase.dataset_version_id == version_id)
        .order_by(EvalCase.case_key)
    )


def case_doc(row):
    doc = {
        name: getattr(row, name)
        for name in CaseInput.model_fields
        if name not in ("evaluation_mode", "case_verification_spec_json")
    }
    if getattr(row, "evaluation_mode", None) is not None:
        doc["evaluation_mode"] = row.evaluation_mode
    if getattr(row, "case_verification_spec_json", None) is not None:
        doc["case_verification_spec_json"] = row.case_verification_spec_json
    return doc


def export(db, ctx, identifier, tag):
    version = one(db, versions(ctx, identifier).where(EvalDatasetVersion.version_tag == tag))
    return version, [case_doc(row) for row in case_rows(db, ctx, version.id)]


def _validate_case_assertions(cases: list[dict[str, Any]]) -> None:
    for case in cases:
        expected = case.get("expected_output_json")
        if is_assertion_envelope(expected):
            try:
                validate_assertion_envelope(expected)
            except ValueError as exc:
                raise invalid(
                    f"Invalid $aof_assertions in case '{case.get('case_key')}': {exc}"
                ) from None
            if is_tautological_assertion(expected):
                raise invalid(
                    f"Tautological $aof_assertions rejected in case '{case.get('case_key')}'"
                )


def _collect_unescaped_leaf_strings(value: Any, out: list[str]) -> None:
    if isinstance(value, str):
        if value:
            out.append(value)
    elif isinstance(value, Mapping):
        for key in sorted(value.keys(), key=str):
            _collect_unescaped_leaf_strings(value[key], out)
    elif isinstance(value, list):
        for item in value:
            _collect_unescaped_leaf_strings(item, out)


def format_note_source_text(kind: str, title: str, body_json: Any) -> str:
    """Single canonical deterministic text representation of an approved ProjectContextNote.

    Used identically across candidate staging, Judge grounding, citation verification, and
    server call accounting. Appends isolated `[text]` lines ONLY for leaf strings altered by
    JSON escaping (e.g. quotes/newlines), preserving F07 (no cross-element concatenation).
    """
    header = f"[{kind}] {title}".strip()
    if isinstance(body_json, str):
        return f"{header}\n{body_json}" if header else body_json
    body_text = json.dumps(body_json, ensure_ascii=False, sort_keys=True)
    leaves: list[str] = []
    _collect_unescaped_leaf_strings(body_json, leaves)
    extras = [leaf for leaf in leaves if leaf not in body_text]
    parts = [p for p in (header, body_text) if p]
    if extras:
        parts.extend(f"[text] {leaf}" for leaf in extras)
    return "\n".join(parts)


def format_authoritative_note_source(note: ProjectContextNote) -> str:
    """Canonical deterministic text representation of an approved ProjectContextNote for ref:note:<id> citations."""
    return format_note_source_text(str(note.kind or ""), str(note.title or ""), note.body_json)


def find_exact_utf8_span(
    source_text: str,
    quote: str,
    byte_start: Any = None,
    byte_end: Any = None,
) -> tuple[int, int] | None:
    """Verify exact UTF-8 byte span (fail closed when explicit byte offsets do not match)."""
    if not isinstance(source_text, str) or not isinstance(quote, str) or not quote:
        return None
    if type(byte_start) is int and type(byte_end) is int:
        ok, _ = verify_exact_utf8_span(source_text, byte_start, byte_end, quote)
        return (byte_start, byte_end) if ok else None
    src_bytes = source_text.encode("utf-8")
    q_bytes = quote.encode("utf-8")
    idx = src_bytes.find(q_bytes)
    return (idx, idx + len(q_bytes)) if idx >= 0 else None


def _normalize_ref_source_map(sources: Mapping[str, Any] | None) -> dict[str, str]:
    if not isinstance(sources, Mapping):
        return {}
    return {
        (k if k.startswith("ref:") else f"ref:{k}"): v
        for k, v in sources.items()
        if isinstance(k, str) and k.strip() and isinstance(v, str) and v
    }


def _resolve_single_oracle_ref(
    ref: Any,
    snapshot_ref: Mapping[str, str],
) -> tuple[str, str, dict[str, Any]] | None:
    if not isinstance(ref, Mapping):
        return None
    candidates: list[str] = []
    for fld in ("external_id", "item_id"):
        val = ref.get(fld)
        if isinstance(val, str) and val.strip():
            candidates.append(val if val.startswith("ref:") else f"ref:{val}")
    key = next((c for c in candidates if c in snapshot_ref), None)
    quote = ref.get("quote")
    if key is None or not isinstance(quote, str) or not quote.strip():
        return None
    body = snapshot_ref[key]
    expected_item_sha = ref.get("item_sha256")
    if isinstance(expected_item_sha, str) and expected_item_sha.strip():
        actual_sha = hashlib.sha256(body.encode("utf-8")).hexdigest()
        if actual_sha != expected_item_sha.strip():
            return None
    span = find_exact_utf8_span(body, quote, ref.get("byte_start"), ref.get("byte_end"))
    if span is None:
        return None
    entry: dict[str, Any] = {
        "source_id": key,
        "byte_start": span[0],
        "byte_end": span[1],
        "quote": quote,
    }
    tier = ref.get("authority_tier")
    if isinstance(tier, str) and tier.strip():
        entry["authority_tier"] = tier
    return key, body, entry


def _resolve_single_note_ref(
    nref: Any,
    all_ref: Mapping[str, str],
) -> tuple[str, str, dict[str, Any]] | None:
    if not isinstance(nref, Mapping):
        return None
    nid = nref.get("note_id")
    if not isinstance(nid, str) or not nid.strip():
        return None
    nid_clean = nid.strip()
    canonical_key = nid_clean if nid_clean.startswith("ref:note:") else f"ref:note:{nid_clean}"
    expected_sha = nref.get("content_sha256") or nref.get("note_sha256")
    if isinstance(expected_sha, str) and expected_sha.strip():
        lookup_key = f"{canonical_key}@{expected_sha.strip()}"
    else:
        lookup_key = canonical_key
    body = all_ref.get(lookup_key)
    if not isinstance(body, str) or not body:
        return None
    entry: dict[str, Any] = {"source_id": canonical_key}
    for fld in ("kind", "title"):
        val = nref.get(fld)
        if isinstance(val, str) and val.strip():
            entry[fld] = val
    raw_quote = nref.get("quote")
    if raw_quote is not None:
        if not isinstance(raw_quote, str) or not raw_quote.strip():
            return None
        span = find_exact_utf8_span(
            body, raw_quote, nref.get("byte_start"), nref.get("byte_end")
        )
        if span is None:
            return None
        entry["byte_start"] = span[0]
        entry["byte_end"] = span[1]
        entry["quote"] = raw_quote
    return canonical_key, body, entry


def resolve_case_authoritative_context(
    spec: Mapping[str, Any] | None,
    raw_ref_sources: Mapping[str, Any] | None,
) -> tuple[dict[str, str], list[dict[str, Any]], list[dict[str, Any]]]:
    """Resolve per-case authoritative ref: sources with all-or-nothing hash & span enforcement.

    - Cases without declared oracle_refs/oracle_note_refs receive ONLY snapshot ref: entries
      (never sibling ref:note: sources).
    - Cases with declared oracle_refs and/or oracle_note_refs MUST resolve EVERY declared
      reference with matching frozen hash and exact UTF-8 quote span; partial revocation or
      stale hash fails closed to ({}, [], []).
    """
    all_ref = _normalize_ref_source_map(raw_ref_sources)
    snapshot_ref = {k: v for k, v in all_ref.items() if not k.startswith("ref:note:")}
    if not isinstance(spec, Mapping):
        return snapshot_ref, [], []
    raw_oracle_refs = spec.get("oracle_refs")
    raw_note_refs = spec.get("oracle_note_refs")
    if raw_oracle_refs is not None and not isinstance(raw_oracle_refs, list):
        return {}, [], []
    if raw_note_refs is not None and not isinstance(raw_note_refs, list):
        return {}, [], []
    oracle_list = raw_oracle_refs or []
    note_list = raw_note_refs or []
    if not oracle_list and not note_list:
        return snapshot_ref, [], []

    focused: dict[str, str] = {}
    verified_oracles: list[dict[str, Any]] = []
    for ref in oracle_list:
        resolved = _resolve_single_oracle_ref(ref, snapshot_ref)
        if resolved is None:
            return {}, [], []
        key, body, entry = resolved
        focused[key] = body
        verified_oracles.append(entry)

    verified_notes: list[dict[str, Any]] = []
    for nref in note_list:
        resolved_note = _resolve_single_note_ref(nref, all_ref)
        if resolved_note is None:
            return {}, [], []
        key, body, entry = resolved_note
        focused[key] = body
        verified_notes.append(entry)

    return focused, verified_oracles, verified_notes


def load_approved_sut_contract(db, ctx, project_id: str) -> SutContract | None:
    io_note = db.scalar(
        scoped(ctx, ProjectContextNote).where(
            ProjectContextNote.project_id == project_id,
            ProjectContextNote.kind == "IO_CONTRACT",
            ProjectContextNote.review_status == "APPROVED",
        )
    )
    if io_note is None:
        return None
    try:
        return SutContract.model_validate(io_note.body_json)
    except ValueError:
        return None


_load_approved_io_contract = load_approved_sut_contract


def _validate_case_verification_contracts(
    cases: list[dict[str, Any]],
    *,
    raw_import: bool = False,
    io_contract: SutContract | None = None,
) -> None:
    """Validate typed verification contracts on every publication path (F02)."""
    for case in cases:
        try:
            CaseInput.model_validate(case)
        except ValueError as exc:
            raise ServiceError(
                422,
                "INVALID_VERIFICATION_CONTRACT",
                f"Invalid verification contract in case '{case.get('case_key')}': {exc}",
            ) from None
        if raw_import:
            spec = case.get("case_verification_spec_json")
            if isinstance(spec, dict):
                disallowed = sorted(set(spec.keys()) - _ALLOWED_RAW_IMPORT_SPEC_KEYS)
                if disallowed:
                    raise ServiceError(
                        422,
                        "INVALID_VERIFICATION_CONTRACT",
                        f"Raw import cannot supply disallowed or platform-owned verification spec fields {disallowed} in case '{case.get('case_key')}'",
                    )
            if (
                io_contract is not None
                and bool(case.get("requires_authoritative_verification"))
                and case.get("evaluation_mode") in (None, "DETERMINISTIC_COMPONENT")
            ):
                live_cov = analyze_assertion_coverage(
                    case.get("expected_output_json"),
                    io_contract,
                    expected_tools=case.get("expected_tools_json"),
                    expected_contexts=case.get("expected_contexts_json"),
                )
                if live_cov.control_signal_only:
                    raise ServiceError(
                        422,
                        "INVALID_VERIFICATION_CONTRACT",
                        f"Case '{case.get('case_key')}' requires authoritative verification over control-signal-only assertions and must declare evaluation_mode 'HYBRID' or 'SEMANTIC_OR_HUMAN'",
                    )


def _verify_oracle_note_refs_on_publish(
    db, ctx, target_dataset: EvalDataset, oracle: dict[str, Any]
) -> tuple[list[dict[str, Any]], bool]:
    frozen: list[dict[str, Any]] = []
    notes_allow_external = True
    for ref in oracle.get("note_refs") or ():
        if not isinstance(ref, dict):
            continue
        note_id = ref.get("note_id")
        if not isinstance(note_id, str) or not note_id.strip():
            continue
        note = db.scalar(
            scoped(ctx, ProjectContextNote).where(
                ProjectContextNote.id == note_id,
                ProjectContextNote.project_id == target_dataset.project_id,
            )
        )
        expected_sha = ref.get("content_sha256") or ref.get("note_sha256")
        if (
            note is None
            or note.review_status != "APPROVED"
            or note.kind not in AUTHORITATIVE_NOTE_KINDS
            or is_sut_origin_note(note.body_json)
            or (isinstance(expected_sha, str) and expected_sha and note.content_sha256 != expected_sha)
        ):
            raise ServiceError(
                409,
                "ORACLE_NOTE_INVALID_OR_MODIFIED",
                f"Referenced project note '{note_id}' is no longer approved, not authoritative, or changed since candidate approval",
            )
        if not note.allow_external_llm:
            notes_allow_external = False
            if target_dataset.allow_external_llm:
                raise conflict(
                    f"Restricted project note '{note_id}' cannot publish into an external-LLM-enabled dataset"
                )
        raw_quote = ref.get("quote")
        note_entry: dict[str, Any] = {
            "note_id": note.id,
            "kind": note.kind,
            "title": note.title,
            "content_sha256": note.content_sha256,
            "quote": raw_quote,
        }
        if isinstance(raw_quote, str) and raw_quote.strip():
            span = find_exact_utf8_span(
                format_authoritative_note_source(note),
                raw_quote,
                ref.get("byte_start"),
                ref.get("byte_end"),
            )
            if span is None:
                raise ServiceError(
                    409,
                    "ORACLE_NOTE_INVALID_OR_MODIFIED",
                    f"Referenced quote in project note '{note_id}' no longer matches canonical note content",
                )
            note_entry["byte_start"] = span[0]
            note_entry["byte_end"] = span[1]
        frozen.append(note_entry)
    return frozen, notes_allow_external


def _resolve_candidate_semantic_verifier(
    case_key: str,
    eval_mode: str,
    existing_spec: dict[str, Any],
    approval: dict[str, Any],
    design: dict[str, Any],
) -> str:
    spec_verifier = existing_spec.get("semantic_verifier")
    app_verifier = approval.get("semantic_verifier")
    for label, v in (
        ("case_verification_spec_json.semantic_verifier", spec_verifier),
        ("approval.semantic_verifier", app_verifier),
    ):
        if v is not None and v not in _VALID_SEMANTIC_VERIFIERS:
            raise ServiceError(
                422,
                "INVALID_VERIFICATION_CONTRACT",
                f"Invalid {label} '{v}' in candidate '{case_key}'",
            )
    if spec_verifier is not None and app_verifier is not None and spec_verifier != app_verifier:
        raise ServiceError(
            422,
            "INVALID_VERIFICATION_CONTRACT",
            f"Conflicting semantic_verifier in candidate '{case_key}'",
        )
    explicit_verifier = spec_verifier if spec_verifier is not None else app_verifier
    if explicit_verifier is not None:
        if eval_mode == "DETERMINISTIC_COMPONENT" and explicit_verifier != "NONE":
            raise ServiceError(
                422,
                "INVALID_VERIFICATION_CONTRACT",
                f"DETERMINISTIC_COMPONENT candidate '{case_key}' cannot use semantic_verifier '{explicit_verifier}'",
            )
        if eval_mode in ("HYBRID", "SEMANTIC_OR_HUMAN") and explicit_verifier not in (
            "JUDGE",
            "HUMAN_REVIEW",
        ):
            raise ServiceError(
                422,
                "INVALID_VERIFICATION_CONTRACT",
                f"Candidate '{case_key}' with mode '{eval_mode}' requires semantic_verifier 'JUDGE' or 'HUMAN_REVIEW'",
            )
        return str(explicit_verifier)
    if eval_mode == "DETERMINISTIC_COMPONENT":
        return "NONE"
    if design.get("recommended_semantic_verifier") in ("JUDGE", "HUMAN_REVIEW"):
        return str(design["recommended_semantic_verifier"])
    return "JUDGE"


def _resolve_candidate_verification_mode(
    cand: EvaluationCandidate,
    design: dict[str, Any],
    oracle: dict[str, Any],
    approval: dict[str, Any],
) -> tuple[str | None, str | None]:
    case_mode = cand.case_json.get("evaluation_mode")
    app_mode = approval.get("evaluation_mode")
    rec_mode = design.get("recommended_evaluation_mode")
    for label, candidate_mode in (
        ("case_json.evaluation_mode", case_mode),
        ("approval.evaluation_mode", app_mode),
        ("test_design.recommended_evaluation_mode", rec_mode),
    ):
        if candidate_mode is not None and candidate_mode not in _VALID_EVALUATION_MODES:
            raise ServiceError(
                422,
                "INVALID_VERIFICATION_CONTRACT",
                f"Invalid {label} '{candidate_mode}' in candidate '{cand.case_key}'",
            )
    if case_mode is not None and app_mode is not None and case_mode != app_mode:
        raise ServiceError(
            422,
            "INVALID_VERIFICATION_CONTRACT",
            f"Conflicting evaluation_mode between case_json and approval in candidate '{cand.case_key}'",
        )
    raw_existing_spec = cand.case_json.get("case_verification_spec_json")
    if raw_existing_spec is not None and not isinstance(raw_existing_spec, dict):
        raise ServiceError(
            422,
            "INVALID_VERIFICATION_CONTRACT",
            f"Invalid case_verification_spec_json in candidate '{cand.case_key}'",
        )

    has_slice2_markers = (
        case_mode is not None
        or raw_existing_spec is not None
        or bool(_SLICE2_DESIGN_KEYS & set(design.keys()))
        or bool(_SLICE2_APPROVAL_KEYS & set(approval.keys()))
        or bool(_SLICE2_ORACLE_KEYS & set(oracle.keys()))
    )
    if not has_slice2_markers:
        # F05: Genuine pre-Slice-2 approved candidate lacking Slice 2 contract metadata;
        # live coverage revalidation already ran in _verify_single_approved_candidate.
        return None, None

    eval_mode = case_mode or app_mode
    if eval_mode is None:
        raise ServiceError(
            422,
            "INVALID_VERIFICATION_CONTRACT",
            f"Candidate '{cand.case_key}' carries Slice 2 metadata but lacks an approved evaluation_mode",
        )
    existing_spec: dict[str, Any] = raw_existing_spec if isinstance(raw_existing_spec, dict) else {}
    sem_verifier = _resolve_candidate_semantic_verifier(
        cand.case_key, eval_mode, existing_spec, approval, design
    )
    return eval_mode, sem_verifier


def _build_frozen_case_verification_spec(
    cand: EvaluationCandidate,
    verified_snaps: dict[str, Any],
    frozen_note_refs: list[dict[str, Any]],
) -> tuple[str | None, dict[str, Any] | None]:
    prov: dict[str, Any] = cand.provenance_json if isinstance(cand.provenance_json, dict) else {}
    raw_design: Any = prov.get("test_design")
    design: dict[str, Any] = raw_design if isinstance(raw_design, dict) else {}
    raw_oracle: Any = prov.get("oracle")
    oracle: dict[str, Any] = raw_oracle if isinstance(raw_oracle, dict) else {}
    raw_approval: Any = prov.get("approval")
    approval: dict[str, Any] = raw_approval if isinstance(raw_approval, dict) else {}

    eval_mode, sem_verifier = _resolve_candidate_verification_mode(
        cand, design, oracle, approval
    )
    if eval_mode is None:
        return None, None

    coverage_scope = (
        "COMPONENT_CONTRACT"
        if eval_mode == "DETERMINISTIC_COMPONENT"
        else "FULL_BUSINESS_SEMANTIC"
    )

    frozen_oracle_refs: list[dict[str, Any]] = []
    for sp in oracle.get("spans") or ():
        if not isinstance(sp, dict):
            continue
        sid = sp.get("snapshot_id")
        snap = verified_snaps.get(sid) if isinstance(sid, str) else None
        frozen_oracle_refs.append(
            {
                "snapshot_id": sid,
                "snapshot_content_sha256": (
                    snap.content_sha256
                    if snap is not None
                    else (sp.get("snapshot_content_sha256") or sp.get("snapshot_sha256"))
                ),
                "item_id": sp.get("item_id"),
                "item_sha256": sp.get("item_sha256"),
                "external_id": sp.get("external_id"),
                "authority_tier": sp.get("authority_tier") or (snap.authority_tier if snap is not None else None),
                "byte_start": sp.get("byte_start"),
                "byte_end": sp.get("byte_end"),
                "quote": sp.get("quote"),
            }
        )

    spec: dict[str, Any] = {
        "spec_version": 1,
        "evaluation_mode": eval_mode,
        "semantic_verifier": sem_verifier,
        "coverage_scope": coverage_scope,
        "coverage_warnings": list(design.get("coverage_warnings") or []),
        "rule_statement": design.get("rule_statement"),
        "design_rationale": design.get("design_rationale"),
        "requires_authoritative_verification": bool(
            cand.case_json.get("requires_authoritative_verification", False)
        ),
        "authority_kind": oracle.get("authority_kind"),
        "ref_integrity": oracle.get("ref_integrity"),
        "source_authority_tier": oracle.get("source_authority_tier"),
        "oracle_support_status": oracle.get("oracle_support_status")
        or ("HUMAN_CONFIRMED" if oracle.get("support_confirmed_by") else "UNCONFIRMED"),
        "oracle_support_confirmed_by": oracle.get("support_confirmed_by"),
        "oracle_support_confirmed_at": oracle.get("support_confirmed_at"),
        "oracle_refs": frozen_oracle_refs,
        "oracle_note_refs": frozen_note_refs,
        "sut_contract_sha256": design.get("sut_contract_sha256"),
        "approved_by": cand.approved_by,
        "approved_content_sha256": cand.approved_content_sha256,
    }
    raw_case_spec = cand.case_json.get("case_verification_spec_json")
    rubrics_val = (
        raw_case_spec.get("binary_rubrics")
        if isinstance(raw_case_spec, dict) and raw_case_spec.get("binary_rubrics") is not None
        else design.get("binary_rubrics")
    )
    traj_val = (
        raw_case_spec.get("trajectory_policy")
        if isinstance(raw_case_spec, dict) and raw_case_spec.get("trajectory_policy") is not None
        else design.get("trajectory_policy")
    )
    if isinstance(rubrics_val, list) and rubrics_val and eval_mode != "DETERMINISTIC_COMPONENT":
        spec["binary_rubrics"] = rubrics_val
    if isinstance(traj_val, dict) and traj_val:
        spec["trajectory_policy"] = traj_val
    return eval_mode, spec


def _verify_single_approved_candidate(
    db, ctx, target_dataset: EvalDataset, cand: EvaluationCandidate
) -> tuple[dict[str, Any], dict[str, str] | None, list[str], bool, str | None, dict[str, Any] | None]:
    if cand.approval_status != "APPROVED" or not cand.approved_content_sha256 or not cand.approved_by:
        raise ServiceError(
            403,
            "HUMAN_APPROVAL_REQUIRED",
            f"Candidate '{cand.case_key}' is not approved for publication",
        )
    prov: dict[str, Any] = cand.provenance_json if isinstance(cand.provenance_json, dict) else {}
    raw_oracle: Any = prov.get("oracle")
    oracle: dict[str, Any] = raw_oracle if isinstance(raw_oracle, dict) else {}
    raw_producer: Any = prov.get("producer")
    producer_kind = raw_producer.get("kind") if isinstance(raw_producer, dict) else None
    needs_support_confirm = oracle.get("authority_kind") == "KNOWLEDGE_T1_T2" or (
        oracle.get("authority_kind") == "APPROVED_PROJECT_NOTE" and producer_kind == "NATIVE_LLM"
    )
    if needs_support_confirm and not (
        oracle.get("support_confirmed_by") and oracle.get("support_confirmed_at")
    ):
        raise ServiceError(
            422,
            "ORACLE_SUPPORT_CONFIRMATION_REQUIRED",
            f"Candidate '{cand.case_key}' lacks confirmed authoritative oracle support",
        )
    recomputed = candidate_content_sha256(cand.case_json, cand.provenance_json)
    if cand.content_sha256 != recomputed or cand.approved_content_sha256 != recomputed:
        raise conflict(
            f"Candidate '{cand.case_key}' content digest changed after approval; re-approval required"
        )
    gov_raw = prov.get("governance")
    gov: dict[str, Any] = gov_raw if isinstance(gov_raw, dict) else {}
    allow_external = True
    if gov.get("allow_external_llm") is False:
        allow_external = False
        if target_dataset.allow_external_llm:
            raise conflict(
                f"Candidate '{cand.case_key}' carries restricted egress provenance and cannot publish into an external-LLM-enabled dataset"
            )
    kn_raw = prov.get("knowledge")
    kn: dict[str, Any] = kn_raw if isinstance(kn_raw, dict) else {}
    cand_snaps: list[str] = []
    verified_snaps: dict[str, Any] = {}
    for snap_ref in kn.get("snapshots") or []:
        if isinstance(snap_ref, dict) and isinstance(snap_ref.get("snapshot_id"), str):
            sid = snap_ref["snapshot_id"]
            snap = verify_snapshot_integrity(db, ctx, sid)
            if not snap.allow_external_llm:
                allow_external = False
                if target_dataset.allow_external_llm:
                    raise conflict(
                        "Restricted knowledge snapshot cannot publish into an external-LLM-enabled dataset"
                    )
            cand_snaps.append(sid)
            verified_snaps[sid] = snap
    frozen_note_refs, notes_allow_external = _verify_oracle_note_refs_on_publish(
        db, ctx, target_dataset, oracle
    )
    if not notes_allow_external:
        allow_external = False
    # F05: Revalidate legacy approved candidates lacking Slice 2 coverage analysis against current approved IO_CONTRACT.
    raw_design_check: Any = prov.get("test_design")
    design_check: dict[str, Any] = raw_design_check if isinstance(raw_design_check, dict) else {}
    raw_approval_check: Any = prov.get("approval")
    approval_check: dict[str, Any] = (
        raw_approval_check if isinstance(raw_approval_check, dict) else {}
    )
    if (
        "coverage_warnings" not in design_check
        and not cand.case_json.get("evaluation_mode")
        and not approval_check.get("evaluation_mode")
    ):
        live_contract = _load_approved_io_contract(db, ctx, target_dataset.project_id)
        if live_contract is not None:
            live_cov = analyze_assertion_coverage(
                cand.case_json.get("expected_output_json"),
                live_contract,
                expected_tools=cand.case_json.get("expected_tools_json"),
                expected_contexts=cand.case_json.get("expected_contexts_json"),
            )
            if live_cov.control_signal_only and (
                producer_kind == "NATIVE_LLM"
                or bool(cand.case_json.get("requires_authoritative_verification"))
            ):
                raise ServiceError(
                    422,
                    "COVERAGE_SCOPE_DECISION_REQUIRED",
                    f"Legacy approved candidate '{cand.case_key}' only asserts control signals and requires explicit evaluation_mode re-approval before publication",
                )
    eval_mode, frozen_spec = _build_frozen_case_verification_spec(
        cand, verified_snaps, frozen_note_refs
    )
    meth_raw = prov.get("methodology")
    meth: dict[str, Any] = meth_raw if isinstance(meth_raw, dict) else {}
    pb_id, pb_ver, pb_sha = meth.get("playbook_id"), meth.get("playbook_version"), meth.get("playbook_sha256")
    pb_ref = (
        {"playbook_id": pb_id, "version": pb_ver, "version_sha256": pb_sha}
        if isinstance(pb_id, str) and isinstance(pb_ver, str) and isinstance(pb_sha, str)
        else None
    )
    meta = {
        "case_key": cand.case_key,
        "candidate_id": cand.id,
        "approved_content_sha256": cand.approved_content_sha256,
        "approved_by": cand.approved_by,
        "playbook_sha256": pb_sha if isinstance(pb_sha, str) else None,
        "knowledge_snapshot_ids": sorted(set(cand_snaps)),
        "evaluation_mode": eval_mode,
        "oracle_note_ids": sorted({n["note_id"] for n in frozen_note_refs}),
    }
    return meta, pb_ref, cand_snaps, allow_external, eval_mode, frozen_spec


def _carry_forward_base_lineage(
    db,
    ctx,
    target_dataset: EvalDataset,
    base_version_tag: str | None,
) -> tuple[
    dict[str, dict[str, Any]],
    dict[str, dict[str, Any]],
    dict[tuple[str, str, str], dict[str, str]],
    set[str],
    bool,
]:
    """Load unchanged base-version case docs, per-case approval bindings, playbooks, snapshots, and egress (F-04)."""
    base_by_key: dict[str, dict[str, Any]] = {}
    base_bindings_by_key: dict[str, dict[str, Any]] = {}
    playbook_refs: dict[tuple[str, str, str], dict[str, str]] = {}
    snapshot_ids: set[str] = set()
    inherited_allow_external = True
    if not base_version_tag:
        return base_by_key, base_bindings_by_key, playbook_refs, snapshot_ids, inherited_allow_external

    base_version, base_cases = export(db, ctx, target_dataset.id, base_version_tag)
    base_by_key = {c["case_key"]: c for c in base_cases}
    base_manifest = (
        base_version.approval_manifest_json
        if isinstance(getattr(base_version, "approval_manifest_json", None), dict)
        else {}
    )
    if base_manifest.get("inherited_allow_external_llm") is False:
        inherited_allow_external = False
    for row in base_manifest.get("candidate_bindings") or ():
        if isinstance(row, dict) and isinstance(row.get("case_key"), str):
            base_bindings_by_key[row["case_key"]] = dict(row)
    for row in base_manifest.get("case_approvals") or ():
        if isinstance(row, dict) and isinstance(row.get("case_key"), str):
            base_bindings_by_key.setdefault(row["case_key"], dict(row))
    for pb in base_manifest.get("playbook_refs") or ():
        if (
            isinstance(pb, dict)
            and isinstance(pb.get("playbook_id"), str)
            and isinstance(pb.get("version"), str)
            and isinstance(pb.get("version_sha256"), str)
        ):
            playbook_refs[(pb["playbook_id"], pb["version"], pb["version_sha256"])] = dict(pb)
    for sid in base_manifest.get("knowledge_snapshot_ids") or ():
        if isinstance(sid, str):
            snap = verify_snapshot_integrity(db, ctx, sid)
            if not snap.allow_external_llm:
                inherited_allow_external = False
            snapshot_ids.add(sid)
    return base_by_key, base_bindings_by_key, playbook_refs, snapshot_ids, inherited_allow_external


def _verify_candidate_approval_binding(
    db,
    ctx,
    target_dataset: EvalDataset,
    cases: list[dict[str, Any]],
    binding: ApprovalBinding,
) -> tuple[dict[str, Any], list[EvaluationCandidate]]:
    if not binding.candidate_ids:
        raise ServiceError(403, "HUMAN_APPROVAL_REQUIRED", "Candidate approval IDs are required")
    unique_ids = list(dict.fromkeys(binding.candidate_ids))
    candidates = list(
        db.scalars(
            scoped(ctx, EvaluationCandidate).where(
                EvaluationCandidate.id.in_(unique_ids),
                EvaluationCandidate.dataset_id == target_dataset.id,
                EvaluationCandidate.project_id == target_dataset.project_id,
            )
        )
    )
    if len(candidates) != len(unique_ids):
        raise ServiceError(422, "VALIDATION_ERROR", "Unknown or mismatched evaluation candidates")

    (
        base_by_key,
        base_bindings_by_key,
        playbook_refs,
        snapshot_ids,
        inherited_allow_external,
    ) = _carry_forward_base_lineage(db, ctx, target_dataset, binding.base_version_tag)

    approved_by_key: dict[str, EvaluationCandidate] = {}
    new_bindings_by_key: dict[str, dict[str, Any]] = {}
    frozen_specs_by_key: dict[str, tuple[str | None, dict[str, Any] | None]] = {}

    for cand in candidates:
        meta, pb_ref, cand_snaps, allow_ext, eval_mode, frozen_spec = _verify_single_approved_candidate(
            db, ctx, target_dataset, cand
        )
        inherited_allow_external = inherited_allow_external and allow_ext
        snapshot_ids.update(cand_snaps)
        if pb_ref is not None:
            playbook_refs[(pb_ref["playbook_id"], pb_ref["version"], pb_ref["version_sha256"])] = pb_ref
        approved_by_key[cand.case_key] = cand
        new_bindings_by_key[cand.case_key] = meta
        frozen_specs_by_key[cand.case_key] = (eval_mode, frozen_spec)

    merged_bindings: list[dict[str, Any]] = []
    case_approvals: list[dict[str, Any]] = []
    frozen_case_specs: dict[str, dict[str, Any]] = {}
    for case in cases:
        key = case["case_key"]
        if key in approved_by_key:
            if canonical(canonical_case_for_digest(approved_by_key[key].case_json)) != canonical(
                canonical_case_for_digest(case)
            ):
                raise conflict(f"Published case '{key}' differs from approved candidate content")
            eval_mode, frozen_spec = frozen_specs_by_key[key]
            if eval_mode is not None and frozen_spec is not None:
                case["evaluation_mode"] = eval_mode
                case["case_verification_spec_json"] = frozen_spec
                frozen_case_specs[key] = frozen_spec
            else:
                case.pop("evaluation_mode", None)
                case.pop("case_verification_spec_json", None)
            case_sha = digest(canonical_case_for_digest(case))
            meta = new_bindings_by_key[key]
            merged_bindings.append(meta)
            case_approvals.append(
                {
                    "case_key": key,
                    "case_sha256": case_sha,
                    "source": "CANDIDATE_APPROVAL",
                    "candidate_id": meta["candidate_id"],
                    "approved_content_sha256": meta["approved_content_sha256"],
                    "approved_by": meta["approved_by"],
                    "evaluation_mode": eval_mode,
                }
            )
        elif key in base_by_key and canonical(canonical_case_for_digest(base_by_key[key])) == canonical(
            canonical_case_for_digest(case)
        ):
            case_sha = digest(canonical_case_for_digest(case))
            if isinstance(base_by_key[key].get("case_verification_spec_json"), dict):
                frozen_case_specs[key] = dict(base_by_key[key]["case_verification_spec_json"])
            prior = base_bindings_by_key.get(key)
            if prior is not None:
                merged_bindings.append(prior)
                case_approvals.append(
                    {
                        "case_key": key,
                        "case_sha256": case_sha,
                        "source": prior.get("source", "INHERITED_BASE_VERSION"),
                        "candidate_id": prior.get("candidate_id"),
                        "approved_content_sha256": prior.get("approved_content_sha256"),
                        "approved_by": prior.get("approved_by"),
                        "inherited_from_version_tag": binding.base_version_tag,
                        "evaluation_mode": case.get("evaluation_mode"),
                    }
                )
            else:
                case_approvals.append(
                    {
                        "case_key": key,
                        "case_sha256": case_sha,
                        "source": "INHERITED_BASE_VERSION",
                        "approved_by": ctx.principal.id,
                        "inherited_from_version_tag": binding.base_version_tag,
                        "evaluation_mode": case.get("evaluation_mode"),
                    }
                )
        else:
            raise ServiceError(
                403,
                "HUMAN_APPROVAL_REQUIRED",
                f"Case '{key}' lacks content-hash-bound candidate approval",
            )

    if not inherited_allow_external and target_dataset.allow_external_llm:
        raise conflict(
            "Restricted base or candidate provenance cannot publish into an external-LLM-enabled dataset"
        )

    manifest = {
        "mode": "CANDIDATE_APPROVAL",
        "approved_by": ctx.principal.id,
        "approved_at": utcnow().isoformat(),
        "base_version_tag": binding.base_version_tag,
        "candidate_bindings": sorted(merged_bindings, key=lambda b: b["case_key"]),
        "case_approvals": sorted(case_approvals, key=lambda b: b["case_key"]),
        "case_verification_specs": {k: frozen_case_specs[k] for k in sorted(frozen_case_specs)},
        "playbook_refs": sorted(
            playbook_refs.values(), key=lambda p: (p["playbook_id"], p["version"])
        ),
        "knowledge_snapshot_ids": sorted(snapshot_ids),
        "inherited_allow_external_llm": inherited_allow_external and bool(target_dataset.allow_external_llm),
    }
    return manifest, candidates


def _candidate_carries_governed_provenance(cand: EvaluationCandidate) -> bool:
    prov = cand.provenance_json if isinstance(cand.provenance_json, dict) else {}
    raw_gov = prov.get("governance")
    if isinstance(raw_gov, dict) and raw_gov.get("allow_external_llm") is False:
        return True
    raw_kn = prov.get("knowledge")
    if isinstance(raw_kn, dict) and raw_kn.get("snapshots"):
        return True
    raw_meth = prov.get("methodology")
    if isinstance(raw_meth, dict) and raw_meth.get("playbook_id"):
        return True
    raw_oracle = prov.get("oracle")
    if isinstance(raw_oracle, dict) and (raw_oracle.get("spans") or raw_oracle.get("note_refs")):
        return True
    case_j = cand.case_json if isinstance(cand.case_json, dict) else {}
    if bool(case_j.get("requires_authoritative_verification")):
        return True
    if case_j.get("evaluation_mode") in ("HYBRID", "SEMANTIC_OR_HUMAN"):
        return True
    raw_design = prov.get("test_design")
    if isinstance(raw_design, dict) and raw_design.get("recommended_evaluation_mode") in (
        "HYBRID",
        "SEMANTIC_OR_HUMAN",
    ):
        return True
    return False


def _check_raw_import_not_bypassing_unapproved_candidate(
    db, ctx, target_dataset: EvalDataset, cases: list[dict[str, Any]]
) -> None:
    """Prevent HUMAN_ATTESTED_IMPORT from bypassing candidate review, knowledge provenance, or egress locks (F-04).

    Independent enterprise-uploaded or hand-authored cases that do NOT match any governed candidate
    continue to import seamlessly.
    """
    if not cases:
        return
    all_candidates = list(
        db.scalars(
            scoped(ctx, EvaluationCandidate).where(
                EvaluationCandidate.project_id == target_dataset.project_id,
            )
        )
    )
    if not all_candidates:
        return
    unapproved_digests: set[str] = set()
    unapproved_sigs: set[str] = set()
    governed_digests: set[str] = set()
    governed_sigs: set[str] = set()
    for cand in all_candidates:
        cdig = digest(cand.case_json)
        csig = semantic_case_signature(cand.case_json)
        if cand.approval_status in ("DRAFT", "REJECTED"):
            unapproved_digests.add(cdig)
            unapproved_sigs.add(csig)
        elif _candidate_carries_governed_provenance(cand):
            governed_digests.add(cdig)
            governed_sigs.add(csig)
    for case in cases:
        cdig = digest(case)
        csig = semantic_case_signature(case)
        if cdig in unapproved_digests or csig in unapproved_sigs:
            raise conflict(
                f"Case '{case['case_key']}' matches an unapproved evaluation candidate; approve it through candidate review instead of raw import"
            )
        if cdig in governed_digests or csig in governed_sigs:
            raise conflict(
                f"Case '{case['case_key']}' matches a governed evaluation candidate carrying approval, knowledge, or egress provenance; publish it through publish-approved instead of raw import"
            )


def _build_promotion_manifest(
    db, ctx, target_dataset: EvalDataset, cases: list[dict[str, Any]], approval_binding: ApprovalBinding
) -> dict[str, Any]:
    (
        base_by_key,
        base_bindings_by_key,
        playbook_refs,
        snapshot_ids,
        inherited_allow_external,
    ) = _carry_forward_base_lineage(db, ctx, target_dataset, approval_binding.base_version_tag)
    inherited_bindings: list[dict[str, Any]] = []
    case_approvals: list[dict[str, Any]] = []
    for c in cases:
        key = c["case_key"]
        c_sha = digest(canonical_case_for_digest(c))
        if key in base_by_key and canonical(canonical_case_for_digest(base_by_key[key])) == canonical(
            canonical_case_for_digest(c)
        ):
            prior = base_bindings_by_key.get(key)
            if prior is not None:
                inherited_bindings.append(prior)
            case_approvals.append(
                {
                    "case_key": key,
                    "case_sha256": c_sha,
                    "source": (prior or {}).get("source", "INHERITED_BASE_VERSION"),
                    "candidate_id": (prior or {}).get("candidate_id"),
                    "approved_content_sha256": (prior or {}).get("approved_content_sha256"),
                    "approved_by": (prior or {}).get("approved_by") or ctx.principal.id,
                    "inherited_from_version_tag": approval_binding.base_version_tag,
                }
            )
        else:
            case_approvals.append(
                {
                    "case_key": key,
                    "case_sha256": c_sha,
                    "source": "HUMAN_PROMOTION",
                    "approved_by": ctx.principal.id,
                    "source_eval_run_id": approval_binding.source_eval_run_id,
                }
            )
    return {
        "mode": "HUMAN_PROMOTION",
        "approved_by": ctx.principal.id,
        "approved_at": utcnow().isoformat(),
        "base_version_tag": approval_binding.base_version_tag,
        "source_eval_run_id": approval_binding.source_eval_run_id,
        "case_count": len(cases),
        "candidate_bindings": sorted(inherited_bindings, key=lambda b: b["case_key"]),
        "case_approvals": sorted(case_approvals, key=lambda b: b["case_key"]),
        "playbook_refs": sorted(
            playbook_refs.values(), key=lambda p: (p["playbook_id"], p["version"])
        ),
        "knowledge_snapshot_ids": sorted(snapshot_ids),
        "inherited_allow_external_llm": inherited_allow_external and bool(target_dataset.allow_external_llm),
    }


def _resolve_publication_manifest(
    db, ctx, target_dataset: EvalDataset, cases: list[dict[str, Any]], approval_binding: ApprovalBinding
) -> tuple[dict[str, Any], list[EvaluationCandidate]]:
    if approval_binding.mode == "CANDIDATE_APPROVAL":
        return _verify_candidate_approval_binding(db, ctx, target_dataset, cases, approval_binding)
    if approval_binding.mode == "HUMAN_ATTESTED_IMPORT":
        live_contract = _load_approved_io_contract(db, ctx, target_dataset.project_id)
        _validate_case_verification_contracts(
            cases, raw_import=True, io_contract=live_contract
        )
        _check_raw_import_not_bypassing_unapproved_candidate(db, ctx, target_dataset, cases)
        return {
            "mode": "HUMAN_ATTESTED_IMPORT",
            "approved_by": ctx.principal.id,
            "approved_at": utcnow().isoformat(),
            "case_count": len(cases),
            "case_approvals": [
                {
                    "case_key": c["case_key"],
                    "case_sha256": digest(c),
                    "source": "HUMAN_ATTESTED_IMPORT",
                    "approved_by": ctx.principal.id,
                }
                for c in cases
            ],
            "playbook_refs": [],
            "knowledge_snapshot_ids": [],
            "inherited_allow_external_llm": bool(target_dataset.allow_external_llm),
        }, []
    if approval_binding.mode == "HUMAN_PROMOTION":
        return _build_promotion_manifest(db, ctx, target_dataset, cases, approval_binding), []
    raise ServiceError(422, "VALIDATION_ERROR", f"Unsupported approval mode: {approval_binding.mode}")


def publish(
    db,
    ctx,
    identifier,
    tag,
    cases,
    *,
    approval_binding: ApprovalBinding | None = None,
):
    require_operator(ctx)
    if ctx.principal.machine:
        raise ServiceError(
            403,
            "HUMAN_APPROVAL_REQUIRED",
            "Machine principals cannot publish Dataset Versions without human approval",
        )
    if approval_binding is None:
        raise ServiceError(
            403,
            "HUMAN_APPROVAL_REQUIRED",
            "Explicit human approval binding is required to publish a Dataset Version",
        )
    target_dataset = dataset(db, ctx, identifier)
    cases = [dict(c) for c in sorted(cases, key=lambda c: c["case_key"])]
    if len(cases) > 10000 or len({c["case_key"] for c in cases}) != len(cases):
        raise invalid("Too many cases or duplicate case key")
    _validate_case_assertions(cases)
    manifest, candidates_to_link = _resolve_publication_manifest(
        db, ctx, target_dataset, cases, approval_binding
    )
    _validate_case_verification_contracts(cases, raw_import=False)

    try:
        encoded = canonical([canonical_case_for_digest(c) for c in cases])
    except (ValueError, RecursionError):
        raise invalid("Dataset must contain finite, UTF-8 encodable JSON") from None
    if len(encoded) > LIMIT:
        raise ServiceError(413, "TOO_LARGE", "Dataset exceeds 32 MiB")
    sha = hashlib.sha256(encoded).hexdigest()

    manifest["dataset_content_sha256"] = sha
    manifest["manifest_sha256"] = digest(
        {k: v for k, v in manifest.items() if k != "approved_at"}
    )

    query = versions(ctx, identifier).where(EvalDatasetVersion.version_tag == tag)
    existing = db.scalar(query)
    if existing is None:
        try:
            with db.begin_nested():
                row = EvalDatasetVersion(
                    workspace_id=ctx.workspace_id,
                    dataset_id=identifier,
                    version_tag=tag,
                    content_sha256=sha,
                    case_count=len(cases),
                    critical_case_count=sum(c["is_critical"] for c in cases),
                    approval_manifest_json=manifest,
                )
                db.add(row)
                db.flush()
                db.add_all(
                    EvalCase(workspace_id=ctx.workspace_id, dataset_version_id=row.id, **c)
                    for c in cases
                )
                for cand in candidates_to_link:
                    cand.published_dataset_version_id = row.id
                append(db, ctx, "eval_dataset_version.publish", "eval_dataset_version", row.id)
            return row, True
        except IntegrityError:
            existing = db.scalar(query)
            if existing is None:
                raise
    if existing.content_sha256 != sha:
        raise conflict("Version tag already identifies different content")
    return existing, False


def import_version(db, ctx, identifier, data):
    require_operator(ctx)
    cases = data.cases
    if data.jsonl is not None:
        if len(data.jsonl.encode()) > LIMIT:
            raise ServiceError(413, "TOO_LARGE", "Dataset exceeds 32 MiB")
        try:
            cases = []
            for line in data.jsonl.splitlines():
                if line.strip():
                    if len(cases) >= 10000:
                        raise ValueError("Too many cases")
                    cases.append(
                        CaseInput.model_validate(
                            json.loads(line, object_pairs_hook=unique_object)
                        )
                    )
        except ValueError:
            raise invalid("Invalid JSONL case") from None
    with immediate_write_transaction(db):
        row, created = publish(
            db,
            ctx,
            identifier,
            data.version_tag,
            [c.model_dump() for c in cases],
            approval_binding=ApprovalBinding(mode="HUMAN_ATTESTED_IMPORT"),
        )
        db.commit()
    return record(row), created
