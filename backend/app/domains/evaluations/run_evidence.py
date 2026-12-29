"""Case- and trial-level evidence derivation, assertion verification, and knowledge provenance."""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN, localcontext
import json
from typing import Any

from app.core.db import scoped
from app.models import KnowledgeSnapshotItem, ProjectContextNote

from .assertions import evaluate_assertions, is_assertion_envelope
from .datasets import (
    AUTHORITATIVE_NOTE_KINDS,
    format_authoritative_note_source,
    is_sut_origin_note,
    resolve_case_authoritative_context,
)
from .metric_registry import (
    BACKEND_DERIVED_ONLY_METRICS,
    allows_deterministic_authoritative_correctness,
    case_requires_authoritative_verification,
    derive_case_status,
    resolve_metric_definition,
)

_DERIVED_SEVERITY = {"ERROR": 0, "FAIL": 1, "UNKNOWN": 2, "SKIPPED": 3, "PASS": 4}
_SERVER_RECOMPUTED_ASSERTION_METRICS = frozenset(
    {"StructuredAssertionPass", "AuthoritativeCorrectness"}
)
_STAGE_DET_SEVERITY = {"ERROR": 0, "FAIL": 1, "PASS": 2, "NOT_APPLICABLE": 3}
_STAGE_SEM_SEVERITY = {
    "ERROR": 0,
    "FAIL": 1,
    "UNKNOWN": 2,
    "PENDING": 3,
    "HUMAN_REQUIRED": 4,
    "SKIPPED_ERROR": 5,
    "SKIPPED_DETERMINISTIC_FAIL": 6,
    "PASS": 7,
    "NOT_APPLICABLE": 8,
}


def _six(value: Decimal) -> str:
    return str(value.quantize(Decimal(".000001"), rounding=ROUND_HALF_EVEN))


def _stats(scores, divisor: int = 1) -> dict[str, Any]:
    # For a run each input is a trial sum over the same applicable cases.
    # Divide the grand total once, even when individual trial means recur.
    values = [Decimal(v) for v in scores if v is not None]
    if not values or not divisor:
        return dict(count=0, mean=None, min=None, max=None, stddev=None)
    with localcontext() as ctx:
        ctx.prec = 50
        total = sum(values, Decimal(0))
        count = len(values)
        variance = sum(((v * count - total) ** 2 for v in values), Decimal(0)) / count
        return dict(
            count=count,
            mean=_six(total / (count * divisor)),
            min=_six(min(values) / divisor),
            max=_six(max(values) / divisor),
            stddev=_six(variance.sqrt() / (count * divisor)),
        )


def _complete_sum(scores) -> Decimal | None:
    if not scores or None in scores:
        return None
    return sum(map(Decimal, scores), Decimal(0))


def _valid_hex64(value: Any) -> str | None:
    if isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value):
        return value
    return None


def _parse_finite_decimal(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        dec = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return dec if dec.is_finite() else None


def _load_snapshot_source_map(
    db, ctx, snapshot_id: str | None, prefix: str
) -> dict[str, str]:
    if not snapshot_id:
        return {}
    out: dict[str, str] = {}
    for item in db.scalars(
        scoped(ctx, KnowledgeSnapshotItem).where(
            KnowledgeSnapshotItem.snapshot_id == snapshot_id
        )
    ):
        out[f"{prefix}{item.id}"] = item.content_text
        out[f"{prefix}{item.external_id}"] = item.content_text
    return out


def _collect_referenced_note_ids(members: dict[str, Any] | None) -> set[str]:
    note_ids: set[str] = set()
    for member in (members or {}).values():
        spec = getattr(member, "case_verification_spec_json", None)
        if not isinstance(spec, dict):
            continue
        for nref in spec.get("oracle_note_refs") or ():
            if isinstance(nref, dict):
                nid = nref.get("note_id")
                if isinstance(nid, str) and nid.strip():
                    note_ids.add(nid.strip())
    return note_ids


def _load_approved_note_source_map(
    db, ctx, project_id: str | None, members: dict[str, Any] | None
) -> dict[str, str]:
    if not project_id or not members:
        return {}
    note_ids = _collect_referenced_note_ids(members)
    if not note_ids:
        return {}
    out: dict[str, str] = {}
    notes = db.scalars(
        scoped(ctx, ProjectContextNote).where(
            ProjectContextNote.project_id == project_id,
            ProjectContextNote.id.in_(sorted(note_ids)),
        )
    )
    for note in notes:
        if (
            note.review_status != "APPROVED"
            or note.kind not in AUTHORITATIVE_NOTE_KINDS
            or is_sut_origin_note(note.body_json)
        ):
            continue
        out[f"ref:note:{note.id}@{note.content_sha256}"] = format_authoritative_note_source(note)
    return out


def load_authoritative_source_maps(
    db,
    ctx,
    kb: dict[str, Any] | None,
    *,
    project_id: str | None = None,
    members: dict[str, Any] | None = None,
) -> tuple[dict[str, str], dict[str, str]]:
    """Resolve server-verified T1/T2 KnowledgeSnapshotItem + approved oracle_note_refs into ref: and T4 into rt:."""
    ref_id = kb.get("reference_knowledge_snapshot_id") if kb else None
    rt_id = kb.get("runtime_knowledge_snapshot_id") if kb else None
    ref_sources = _load_snapshot_source_map(db, ctx, ref_id, "ref:")
    rt_sources = _load_snapshot_source_map(db, ctx, rt_id, "rt:")
    ref_sources.update(_load_approved_note_source_map(db, ctx, project_id, members))
    return ref_sources, rt_sources


_load_knowledge_source_maps = load_authoritative_source_maps


def _case_has_verified_authoritative_source(
    member: Any | None,
    knowledge_binding: dict[str, Any] | None,
    ref_sources: dict[str, str] | None = None,
) -> bool:
    spec = getattr(member, "case_verification_spec_json", None) if member is not None else None
    spec_dict = spec if isinstance(spec, dict) else None
    if ref_sources is not None:
        case_ref_sources, _, _ = resolve_case_authoritative_context(spec_dict, ref_sources)
        return bool(case_ref_sources)
    return bool(knowledge_binding and knowledge_binding.get("reference_knowledge_snapshot_id"))


def _deterministic_scores_failed_or_error(
    reported_status: str | None,
    metric_scores: dict[str, Any] | None,
    *,
    assertion_failed: bool = False,
    strict_protected: bool = False,
) -> bool:
    if assertion_failed or reported_status == "ERROR":
        return True
    for name, raw_val in (metric_scores or {}).items():
        if raw_val is None:
            continue
        defn = resolve_metric_definition(name)
        if defn is not None and defn.requires_llm:
            continue
        dec = _parse_finite_decimal(raw_val)
        if dec is None:
            return True
        if defn is None:
            continue
        if dec < defn.min_value or dec > defn.max_value:
            return True
        if defn.binary and dec < Decimal("1"):
            return True
        if strict_protected and defn.higher_is_better and dec == Decimal("0"):
            return True
    return False


def _sanitize_authoritative_semantic_score(
    scores: dict[str, Any],
    *,
    attested_authoritative: bool,
    knowledge_binding: dict[str, Any] | None,
    member: Any | None = None,
    ref_sources: dict[str, str] | None = None,
) -> bool:
    """Strip self-reported or ungrounded AuthoritativeSemanticCorrectness scores."""
    if (
        "AuthoritativeSemanticCorrectness" in scores
        and scores["AuthoritativeSemanticCorrectness"] is not None
        and not (
            attested_authoritative
            and _case_has_verified_authoritative_source(member, knowledge_binding, ref_sources)
        )
    ):
        scores.pop("AuthoritativeSemanticCorrectness", None)
        return True
    return False


def _extract_case_engine_results(
    result: dict[str, Any], evidence: dict[str, Any]
) -> tuple[dict[str, Any], str | None]:
    """Attach composite per-engine results onto evidence_json and derive worst engine status."""
    popped = result.pop("engine_results", None)
    engine_results: dict[str, Any] | None = None
    if isinstance(popped, dict) and popped:
        engine_results = popped
        updated = dict(evidence)
        updated["engine_results"] = popped
        result["evidence_json"] = updated
        evidence = updated
    else:
        raw = evidence.get("engine_results") or evidence.get("engines")
        if isinstance(raw, dict) and raw:
            engine_results = raw
    if not engine_results:
        return evidence, None
    statuses = [
        str(entry.get("status"))
        for entry in engine_results.values()
        if isinstance(entry, dict) and isinstance(entry.get("status"), str)
    ]
    if "ERROR" in statuses:
        return evidence, "ERROR"
    if "FAIL" in statuses:
        return evidence, "FAIL"
    return evidence, None


def _reduce_trial_verification_stages(samples: Any) -> tuple[str | None, str | None]:
    if not isinstance(samples, list) or not samples:
        return None, None
    dets = [
        str(s["verification_stages"]["deterministic"])
        for s in samples
        if isinstance(s, dict)
        and isinstance(s.get("verification_stages"), dict)
        and s["verification_stages"].get("deterministic")
    ]
    sems = [
        str(s["verification_stages"]["semantic"])
        for s in samples
        if isinstance(s, dict)
        and isinstance(s.get("verification_stages"), dict)
        and s["verification_stages"].get("semantic")
    ]
    det = min(dets, key=lambda v: _STAGE_DET_SEVERITY.get(v, 0)) if dets else None
    sem = min(sems, key=lambda v: _STAGE_SEM_SEVERITY.get(v, 0)) if sems else None
    return det, sem


def _has_llm_metric_score(scores: Mapping[str, Any] | None) -> bool:
    for name, val in (scores or {}).items():
        if val is None:
            continue
        defn = resolve_metric_definition(name)
        if defn is not None and defn.requires_llm:
            return True
    return False


def _resolve_case_deterministic_stage(
    *,
    eval_mode: str,
    member: Any | None,
    reduced_det: str | None,
    base_det: Any,
    reported: str,
    assertion_failed: bool,
) -> str:
    det_stage = reduced_det or base_det
    if det_stage is None:
        if (
            eval_mode == "SEMANTIC_OR_HUMAN"
            and getattr(member, "expected_output_json", None) in (None, {})
            and getattr(member, "expected_tools_json", None) is None
            and getattr(member, "expected_contexts_json", None) is None
        ):
            return "NOT_APPLICABLE"
        if reported == "ERROR":
            return "ERROR"
        if assertion_failed or reported == "FAIL":
            return "FAIL"
        return "PASS"
    if assertion_failed and det_stage == "PASS":
        return "FAIL"
    return str(det_stage)


def _resolve_case_semantic_stage(
    *,
    eval_mode: str,
    sem_verifier: str,
    det_stage: str,
    reduced_sem: str | None,
    base_sem: Any,
    scores: Mapping[str, Any] | None,
    derived: str,
) -> str:
    if eval_mode == "DETERMINISTIC_COMPONENT":
        return "NOT_APPLICABLE"
    if sem_verifier == "HUMAN_REVIEW":
        return "HUMAN_REQUIRED"
    if reduced_sem is not None:
        return reduced_sem
    if det_stage == "ERROR":
        return "SKIPPED_ERROR"
    has_llm = _has_llm_metric_score(scores)
    if eval_mode == "HYBRID" and det_stage == "FAIL" and not has_llm:
        return "SKIPPED_DETERMINISTIC_FAIL"
    if derived == "ERROR" and (has_llm or base_sem == "ERROR"):
        return "ERROR"
    if derived == "FAIL" and has_llm:
        return "FAIL"
    if derived == "UNKNOWN":
        if has_llm:
            return "UNKNOWN"
        return str(base_sem) if base_sem is not None else "PENDING"
    if has_llm and derived == "PASS":
        return "PASS"
    return str(base_sem) if base_sem is not None else "PENDING"


def _build_case_verification_stages(
    *,
    member: Any | None,
    evidence: dict[str, Any],
    scores: Mapping[str, Any] | None,
    reported: str,
    derived: str,
    assertion_failed: bool,
) -> dict[str, Any] | None:
    eval_mode = getattr(member, "evaluation_mode", None) if member is not None else None
    if eval_mode is None:
        return None
    existing = evidence.get("aof_verification_stages")
    base = dict(existing) if isinstance(existing, dict) else {}
    spec = getattr(member, "case_verification_spec_json", None)
    spec_dict = spec if isinstance(spec, dict) else {}
    sem_verifier = str(
        base.get("semantic_verifier")
        or spec_dict.get("semantic_verifier")
        or ("NONE" if eval_mode == "DETERMINISTIC_COMPONENT" else "JUDGE")
    )
    reduced_det, reduced_sem = _reduce_trial_verification_stages(evidence.get("aof_trials"))
    det_stage = _resolve_case_deterministic_stage(
        eval_mode=eval_mode,
        member=member,
        reduced_det=reduced_det,
        base_det=base.get("deterministic"),
        reported=reported,
        assertion_failed=assertion_failed,
    )
    sem_stage = _resolve_case_semantic_stage(
        eval_mode=eval_mode,
        sem_verifier=sem_verifier,
        det_stage=det_stage,
        reduced_sem=reduced_sem,
        base_sem=base.get("semantic"),
        scores=scores,
        derived=derived,
    )
    return {
        "evaluation_mode": eval_mode,
        "semantic_verifier": sem_verifier,
        "coverage_scope": base.get("coverage_scope") or spec_dict.get("coverage_scope"),
        "deterministic": det_stage,
        "semantic": sem_stage,
        "final_case_status": derived,
    }


def _record_knowledge_evaluation_metadata(
    result: dict[str, Any],
    member: Any | None,
    *,
    knowledge_binding: dict[str, Any] | None,
    ref_sources: dict[str, str] | None = None,
    attested_authoritative: bool = False,
    untrusted_auth_semantic_ignored: bool = False,
) -> bool:
    """Record knowledge evaluation provenance metadata and detect T1 vs T4 divergence."""
    evidence = result.get("evidence_json")
    ev = dict(evidence) if isinstance(evidence, dict) else {}
    scores = result.get("metric_scores_json")
    scores = scores if isinstance(scores, dict) else {}

    has_ref = _case_has_verified_authoritative_source(member, knowledge_binding, ref_sources)
    has_rt = bool(knowledge_binding and knowledge_binding.get("runtime_knowledge_snapshot_id"))
    requires_auth = case_requires_authoritative_verification(member)
    eval_mode = getattr(member, "evaluation_mode", None) if member is not None else None
    auth_det = None if eval_mode == "HYBRID" else scores.get("AuthoritativeCorrectness")
    auth_sem = scores.get("AuthoritativeSemanticCorrectness") if attested_authoritative else None
    authoritative_unverified = bool(requires_auth and auth_det is None and auth_sem is None)

    if has_ref or has_rt or authoritative_unverified or untrusted_auth_semantic_ignored:
        badges: list[str] = []
        if has_rt and not has_ref:
            badges.append("Runtime Groundedness Only")
        if untrusted_auth_semantic_ignored:
            badges.append("UNTRUSTED_AUTHORITATIVE_SEMANTIC_SCORE")
        if authoritative_unverified:
            badges.append("AUTHORITATIVE_UNVERIFIED")
        faith = scores.get("Faithfulness")
        faith_pass = faith is not None and Decimal(str(faith)) >= Decimal("0.5")
        auth_fail = (auth_det is not None and Decimal(str(auth_det)) < Decimal("1")) or (
            auth_sem is not None and Decimal(str(auth_sem)) < Decimal("0.5")
        )
        t1_vs_t4_divergence = bool(has_ref and has_rt and faith_pass and auth_fail)
        if t1_vs_t4_divergence:
            badges.append("T1_VS_T4_DIVERGENCE")
        ev["aof_knowledge_evaluation"] = {
            "reference_knowledge_snapshot_id": (knowledge_binding or {}).get(
                "reference_knowledge_snapshot_id"
            ),
            "reference_authority_tier": (knowledge_binding or {}).get(
                "reference_knowledge_authority_tier"
            ),
            "runtime_knowledge_snapshot_id": (knowledge_binding or {}).get(
                "runtime_knowledge_snapshot_id"
            ),
            "runtime_authority_tier": (knowledge_binding or {}).get(
                "runtime_knowledge_authority_tier"
            ),
            "requires_authoritative_verification": requires_auth,
            "authoritative_correctness_available": has_ref and not authoritative_unverified,
            "authoritative_verification_status": (
                "UNVERIFIED"
                if authoritative_unverified
                else (
                    "VERIFIED"
                    if (auth_det is not None or auth_sem is not None)
                    else "NOT_APPLICABLE"
                )
            ),
            "runtime_faithfulness_available": has_rt,
            "t1_vs_t4_divergence": t1_vs_t4_divergence,
            "limitation_badges": badges,
        }
        result["evidence_json"] = ev
    return authoritative_unverified


def _apply_structured_assertions(
    result: dict[str, Any],
    member: Any | None,
    *,
    knowledge_binding: dict[str, Any] | None = None,
    observed_output: Any = None,
    has_observed_output: bool = False,
) -> bool:
    """Independently verify $aof_assertions server-side (single-trial)."""
    evidence = result.get("evidence_json")
    ev = dict(evidence) if isinstance(evidence, dict) else {}
    scores = result.get("metric_scores_json")
    scores = dict(scores) if isinstance(scores, dict) else {}

    expected = getattr(member, "expected_output_json", None) if member is not None else None
    has_actual = has_observed_output or "actual_output" in ev or "aof_actual_output" in ev
    assertion_failed = False
    factual_assertion = allows_deterministic_authoritative_correctness(member)

    if is_assertion_envelope(expected) and has_actual:
        if has_observed_output:
            actual = observed_output
        else:
            actual = ev["aof_actual_output"] if "aof_actual_output" in ev else ev["actual_output"]
        eval_res = evaluate_assertions(actual, expected)
        scores["StructuredAssertionPass"] = "1.000000" if eval_res.passed else "0.000000"
        if not eval_res.passed:
            assertion_failed = True
        if (
            factual_assertion
            and knowledge_binding
            and knowledge_binding.get("reference_knowledge_snapshot_id")
        ):
            scores["AuthoritativeCorrectness"] = scores["StructuredAssertionPass"]
        ev["aof_assertions_result"] = {
            "passed": eval_res.passed,
            "total_predicates": eval_res.total_predicates,
            "passed_predicates": eval_res.passed_predicates,
            "failed_predicates": list(eval_res.failed_predicates),
            "factual_claim": factual_assertion,
        }
        result["metric_scores_json"] = scores
        result["evidence_json"] = ev
    return assertion_failed


def _reconcile_trial_verification_stages(
    sample: dict[str, Any],
    *,
    member: Any | None,
    trial_assert_failed: bool,
    det_failed_or_error: bool,
    s_scores: Mapping[str, Any],
    t_derived: str,
) -> dict[str, Any] | None:
    """Reconcile per-trial verification stages after server assertion verification."""
    eval_mode = getattr(member, "evaluation_mode", None) if member is not None else None
    raw_vs = sample.get("verification_stages")
    base = dict(raw_vs) if isinstance(raw_vs, dict) else {}
    if eval_mode is None and not base:
        return None
    spec = getattr(member, "case_verification_spec_json", None) if member is not None else None
    spec_dict = spec if isinstance(spec, dict) else {}
    sem_verifier = str(
        base.get("semantic_verifier")
        or spec_dict.get("semantic_verifier")
        or ("NONE" if eval_mode == "DETERMINISTIC_COMPONENT" else "JUDGE")
    )
    det_stage = _resolve_case_deterministic_stage(
        eval_mode=eval_mode or "DETERMINISTIC_COMPONENT",
        member=member,
        reduced_det=None,
        base_det=base.get("deterministic"),
        reported="FAIL" if det_failed_or_error else str(sample.get("status") or "PASS"),
        assertion_failed=trial_assert_failed,
    )
    sem_stage = _resolve_case_semantic_stage(
        eval_mode=eval_mode or "DETERMINISTIC_COMPONENT",
        sem_verifier=sem_verifier,
        det_stage=det_stage,
        reduced_sem=None,
        base_sem=base.get("semantic"),
        scores=s_scores,
        derived=t_derived,
    )
    return {
        **base,
        "deterministic": det_stage,
        "semantic": sem_stage,
        "final_trial_status": t_derived,
    }


def _prepare_trial_scores_and_assertions(
    sample: dict[str, Any],
    *,
    t_idx: int,
    expected: Any,
    outputs_map: Mapping[int, Any],
    factual_assertion: bool,
    knowledge_binding: dict[str, Any] | None,
) -> tuple[dict[str, Any], bool]:
    s_scores = sample.get("metric_scores_json")
    if not isinstance(s_scores, dict):
        s_scores = {}
        sample["metric_scores_json"] = s_scores
    for reserved in BACKEND_DERIVED_ONLY_METRICS:
        s_scores.pop(reserved, None)
    for derived_m in _SERVER_RECOMPUTED_ASSERTION_METRICS:
        s_scores.pop(derived_m, None)
    trial_assert_failed = False
    has_trial_out = t_idx in outputs_map or "actual_output" in sample
    if is_assertion_envelope(expected) and has_trial_out:
        t_actual = outputs_map[t_idx] if t_idx in outputs_map else sample["actual_output"]
        t_ares = evaluate_assertions(t_actual, expected)
        s_scores["StructuredAssertionPass"] = "1.000000" if t_ares.passed else "0.000000"
        if (
            factual_assertion
            and knowledge_binding
            and knowledge_binding.get("reference_knowledge_snapshot_id")
        ):
            s_scores["AuthoritativeCorrectness"] = s_scores["StructuredAssertionPass"]
        if not t_ares.passed:
            trial_assert_failed = True
    return s_scores, trial_assert_failed


def _derive_trial_samples(
    samples: list[Any],
    *,
    member: Any | None,
    obs_outputs_by_trial: dict[int, Any] | None = None,
    strict_protected: bool,
    attested_authoritative: bool,
    custom_defs: dict | None,
    ref_sources: dict[str, str] | None,
    knowledge_binding: dict[str, Any] | None = None,
) -> tuple[list[str], list[str], bool]:
    trial_derived: list[str] = []
    trial_reasons: list[str] = []
    untrusted_auth_sem_any = False
    expected = getattr(member, "expected_output_json", None) if member is not None else None
    factual_assertion = allows_deterministic_authoritative_correctness(member)
    outputs_map = obs_outputs_by_trial or {}
    for sample in samples:
        if not isinstance(sample, dict):
            continue
        t_idx = int(sample.get("trial_index") or 1)
        s_scores, trial_assert_failed = _prepare_trial_scores_and_assertions(
            sample,
            t_idx=t_idx,
            expected=expected,
            outputs_map=outputs_map,
            factual_assertion=factual_assertion,
            knowledge_binding=knowledge_binding,
        )
        untrusted_sem = _sanitize_authoritative_semantic_score(
            s_scores,
            attested_authoritative=attested_authoritative,
            knowledge_binding=knowledge_binding,
            member=member,
            ref_sources=ref_sources,
        )
        if untrusted_sem:
            untrusted_auth_sem_any = True
        det_failed_or_error = _deterministic_scores_failed_or_error(
            sample.get("status"),
            s_scores,
            assertion_failed=trial_assert_failed,
            strict_protected=strict_protected,
        )
        t_derived, t_reasons = derive_case_status(
            reported_status=sample.get("status", "ERROR"),
            metric_scores=s_scores,
            custom_definitions=custom_defs,
            member=member,
            strict_protected=strict_protected,
        )
        if untrusted_sem:
            t_reasons.append("UNTRUSTED_AUTHORITATIVE_SEMANTIC_SCORE_IGNORED")
        if trial_assert_failed and _DERIVED_SEVERITY["FAIL"] < _DERIVED_SEVERITY.get(t_derived, 99):
            t_derived = "FAIL"
            t_reasons.append("STRUCTURED_ASSERTION_FAILED")
        if (
            case_requires_authoritative_verification(member)
            and s_scores.get("AuthoritativeCorrectness") is None
            and (
                not attested_authoritative
                or s_scores.get("AuthoritativeSemanticCorrectness") is None
            )
            and t_derived == "PASS"
        ):
            t_derived = "UNKNOWN"
            t_reasons.append("AUTHORITATIVE_CORRECTNESS_UNVERIFIED")
        sample["derived_status"] = t_derived
        reconciled_vs = _reconcile_trial_verification_stages(
            sample,
            member=member,
            trial_assert_failed=trial_assert_failed,
            det_failed_or_error=det_failed_or_error,
            s_scores=s_scores,
            t_derived=t_derived,
        )
        if reconciled_vs is not None:
            sample["verification_stages"] = reconciled_vs
        trial_derived.append(t_derived)
        trial_reasons.extend(t_reasons)
    return trial_derived, trial_reasons, untrusted_auth_sem_any


def _finalize_derived_case_status(
    result: dict[str, Any],
    evidence: dict[str, Any],
    *,
    member: Any | None = None,
    reported: str,
    derived: str,
    reasons: list[str],
    assertion_failed: bool,
    authoritative_unverified: bool,
    engine_status_override: str | None = None,
) -> None:
    if engine_status_override is not None and _DERIVED_SEVERITY.get(
        engine_status_override, 0
    ) < _DERIVED_SEVERITY.get(derived, 99):
        derived = engine_status_override
        reasons.append(f"ENGINE_CASE_{engine_status_override}")
    if assertion_failed and _DERIVED_SEVERITY["FAIL"] < _DERIVED_SEVERITY.get(derived, 99):
        derived = "FAIL"
        reasons.append("STRUCTURED_ASSERTION_FAILED")
    if authoritative_unverified and derived == "PASS":
        derived = "UNKNOWN"
        reasons.append("AUTHORITATIVE_CORRECTNESS_UNVERIFIED")
    result["derived_status"] = derived
    stages = _build_case_verification_stages(
        member=member,
        evidence=evidence,
        scores=result.get("metric_scores_json"),
        reported=reported,
        derived=derived,
        assertion_failed=assertion_failed,
    )
    needs_ev_update = stages is not None or (
        bool(reasons) and (derived != reported or derived == "UNKNOWN")
    )
    if needs_ev_update:
        updated = dict(evidence)
        if stages is not None:
            updated["aof_verification_stages"] = stages
        if reasons and (derived != reported or derived == "UNKNOWN"):
            updated["aof_derived_reasons"] = sorted(set(reasons))
        result["evidence_json"] = updated


def _derive_multi_trial_case_evidence(
    result: dict[str, Any],
    samples: list[Any],
    evidence: dict[str, Any],
    *,
    member: Any | None,
    reported: Any,
    outputs_map: dict[int, Any],
    strict_protected: bool,
    auth_attested: bool,
    custom_defs: dict | None,
    ref_sources: dict[str, str] | None,
    knowledge_binding: dict[str, Any] | None,
    engine_status_override: str | None,
) -> None:
    top_had_auth_sem = (
        isinstance(result.get("metric_scores_json"), dict)
        and result["metric_scores_json"].get("AuthoritativeSemanticCorrectness") is not None
    )
    trials_had_auth_sem = any(
        isinstance(s, dict)
        and isinstance(s.get("metric_scores_json"), dict)
        and s["metric_scores_json"].get("AuthoritativeSemanticCorrectness") is not None
        for s in samples
    )
    trial_derived, trial_reasons, untrusted_sem_any = _derive_trial_samples(
        samples,
        member=member,
        obs_outputs_by_trial=outputs_map,
        strict_protected=strict_protected,
        attested_authoritative=auth_attested,
        custom_defs=custom_defs,
        ref_sources=ref_sources,
        knowledge_binding=knowledge_binding,
    )
    if top_had_auth_sem and not trials_had_auth_sem:
        untrusted_sem_any = True
    _aggregate_case_trials([result], len(samples))
    if untrusted_sem_any and "UNTRUSTED_AUTHORITATIVE_SEMANTIC_SCORE_IGNORED" not in trial_reasons:
        trial_reasons.append("UNTRUSTED_AUTHORITATIVE_SEMANTIC_SCORE_IGNORED")
    authoritative_unverified = _record_knowledge_evaluation_metadata(
        result,
        member,
        knowledge_binding=knowledge_binding,
        ref_sources=ref_sources,
        attested_authoritative=auth_attested,
        untrusted_auth_semantic_ignored=untrusted_sem_any,
    )
    raw_ev = result.get("evidence_json")
    if isinstance(raw_ev, dict):
        evidence = raw_ev
    rubric_override, rubric_reason = _verify_binary_rubric_evidence(result, evidence, member)
    raw_ev_rubric = result.get("evidence_json")
    if isinstance(raw_ev_rubric, dict):
        evidence = raw_ev_rubric
    if rubric_reason and rubric_reason not in trial_reasons:
        trial_reasons.append(rubric_reason)
    if rubric_override == "FAIL":
        for sample in samples:
            if isinstance(sample, dict) and isinstance(sample.get("metric_scores_json"), dict):
                sample["metric_scores_json"]["BinaryRubricPassRate"] = "0.000000"
    elif rubric_override == "ERROR":
        for sample in samples:
            if isinstance(sample, dict) and isinstance(sample.get("metric_scores_json"), dict):
                sample["metric_scores_json"]["BinaryRubricPassRate"] = None
    effective_override = engine_status_override
    if rubric_override == "ERROR" or (rubric_override == "FAIL" and effective_override != "ERROR"):
        effective_override = rubric_override
    if reported is None:
        return
    derived = (
        min(trial_derived, key=lambda s: _DERIVED_SEVERITY.get(s, 0)) if trial_derived else "ERROR"
    )
    _finalize_derived_case_status(
        result,
        evidence,
        member=member,
        reported=reported,
        derived=derived,
        reasons=trial_reasons,
        assertion_failed=("STRUCTURED_ASSERTION_FAILED" in trial_reasons),
        authoritative_unverified=authoritative_unverified,
        engine_status_override=effective_override,
    )


_MAX_OBSERVED_OUTPUT_CHARS = 8192


def _bound_observed_output(value: Any) -> Any:
    """Keep persisted observed output previews bounded before redaction and storage."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return (
            value[:_MAX_OBSERVED_OUTPUT_CHARS] + "... [truncated]"
            if len(value) > _MAX_OBSERVED_OUTPUT_CHARS
            else value
        )
    serialized = json.dumps(value, ensure_ascii=False, default=str)
    if len(serialized) > _MAX_OBSERVED_OUTPUT_CHARS:
        return serialized[:_MAX_OBSERVED_OUTPUT_CHARS] + "... [truncated]"
    return value


def _attach_observed_output_preview(
    result: dict[str, Any],
    evidence: dict[str, Any],
    outputs_map: Mapping[int, Any],
) -> dict[str, Any]:
    if not outputs_map or "aof_actual_output" in evidence or "actual_output" in evidence:
        return evidence
    first_trial = 1 if 1 in outputs_map else min(outputs_map)
    updated = dict(evidence)
    updated["aof_actual_output"] = _bound_observed_output(outputs_map[first_trial])
    result["evidence_json"] = updated
    return updated


def _verify_binary_rubric_evidence(
    result: dict[str, Any],
    evidence: dict[str, Any],
    member: Any | None,
) -> tuple[str | None, str | None]:
    """Independently verify required binary rubric verdicts against the dataset contract (P1-01/P1-08)."""
    if member is None:
        return None, None
    spec = getattr(member, "case_verification_spec_json", None)
    rubrics = spec.get("binary_rubrics") if isinstance(spec, Mapping) else None
    if not isinstance(rubrics, list) or not rubrics:
        return None, None
    req_ids = [
        str(r["id"])
        for r in rubrics
        if isinstance(r, Mapping) and r.get("required") is True and isinstance(r.get("id"), str)
    ]
    if not req_ids:
        return None, None
    scores = result.get("metric_scores_json")
    if not isinstance(scores, dict):
        return None, None
    if "BinaryRubricPassRate" not in scores:
        # Enforce missing required rubric verdicts whenever BinaryRubricPassRate was attempted,
        # rubric_results were emitted, or an LLM semantic metric ran on this case (P1-08).
        if "rubric_results" not in evidence and not _has_llm_metric_score(scores):
            return None, None
    raw_verdicts = evidence.get("rubric_results")
    if not isinstance(raw_verdicts, list):
        scores["BinaryRubricPassRate"] = None
        return "ERROR", "MISSING_REQUIRED_RUBRIC_VERDICT"
    by_id: dict[str, Mapping[str, Any]] = {}
    for item in raw_verdicts:
        if isinstance(item, Mapping) and isinstance(item.get("id"), str):
            by_id[item["id"]] = item
    failed_req: list[str] = []
    for rid in req_ids:
        verdict = by_id.get(rid)
        if verdict is None or type(verdict.get("passed")) is not bool:
            scores["BinaryRubricPassRate"] = None
            return "ERROR", "MISSING_REQUIRED_RUBRIC_VERDICT"
        if verdict["passed"] is False:
            failed_req.append(rid)
    if failed_req:
        prior_score = scores.get("BinaryRubricPassRate")
        summary = dict(evidence.get("rubric_summary") or {}) if isinstance(evidence.get("rubric_summary"), Mapping) else {}
        if prior_score is not None and "weighted_pass_rate" not in summary:
            summary["weighted_pass_rate"] = str(prior_score)
        summary["required_passed"] = False
        summary["failed_required_ids"] = failed_req
        evidence = dict(evidence)
        evidence["rubric_summary"] = summary
        result["evidence_json"] = evidence
        scores["BinaryRubricPassRate"] = "0.000000"
        return "FAIL", "REQUIRED_BINARY_RUBRIC_FAILED"
    return None, None


def _derive_case_evidence(
    result: dict[str, Any],
    *,
    member: Any | None = None,
    obs_outputs_by_trial: dict[int, Any] | None = None,
    strict_protected: bool = False,
    attested_authoritative: bool | None = None,
    custom_defs: dict | None = None,
    ref_sources: dict[str, str] | None = None,
    knowledge_binding: dict[str, Any] | None = None,
) -> None:
    """Derive server-authoritative case status, structured assertions, and knowledge metadata."""
    scores = result.get("metric_scores_json")
    if isinstance(scores, dict):
        for reserved in BACKEND_DERIVED_ONLY_METRICS:
            scores.pop(reserved, None)
        for derived_m in _SERVER_RECOMPUTED_ASSERTION_METRICS:
            scores.pop(derived_m, None)

    outputs_map = obs_outputs_by_trial or {}
    raw_evidence = result.get("evidence_json")
    evidence: dict[str, Any] = dict(raw_evidence) if isinstance(raw_evidence, dict) else {}
    evidence = _attach_observed_output_preview(result, evidence, outputs_map)
    evidence, engine_status_override = _extract_case_engine_results(result, evidence)
    reported = result.get("status")
    samples = evidence.get("aof_trials")
    auth_attested = strict_protected if attested_authoritative is None else attested_authoritative
    if isinstance(samples, list) and len(samples) >= 1:
        _derive_multi_trial_case_evidence(
            result,
            samples,
            evidence,
            member=member,
            reported=reported,
            outputs_map=outputs_map,
            strict_protected=strict_protected,
            auth_attested=auth_attested,
            custom_defs=custom_defs,
            ref_sources=ref_sources,
            knowledge_binding=knowledge_binding,
            engine_status_override=engine_status_override,
        )
        return

    untrusted_sem_single = False
    if isinstance(scores, dict):
        untrusted_sem_single = _sanitize_authoritative_semantic_score(
            scores,
            attested_authoritative=auth_attested,
            knowledge_binding=knowledge_binding,
            member=member,
            ref_sources=ref_sources,
        )
    assertion_failed = _apply_structured_assertions(
        result,
        member,
        knowledge_binding=knowledge_binding,
        observed_output=outputs_map.get(1),
        has_observed_output=1 in outputs_map,
    )
    raw_ev_single = result.get("evidence_json")
    if isinstance(raw_ev_single, dict):
        evidence = raw_ev_single
    authoritative_unverified = _record_knowledge_evaluation_metadata(
        result,
        member,
        knowledge_binding=knowledge_binding,
        ref_sources=ref_sources,
        attested_authoritative=auth_attested,
        untrusted_auth_semantic_ignored=untrusted_sem_single,
    )
    raw_ev_after = result.get("evidence_json")
    if isinstance(raw_ev_after, dict):
        evidence = raw_ev_after
    rubric_override, rubric_reason = _verify_binary_rubric_evidence(result, evidence, member)
    raw_ev_rubric = result.get("evidence_json")
    if isinstance(raw_ev_rubric, dict):
        evidence = raw_ev_rubric
    if reported is None:
        return
    derived, reasons = derive_case_status(
        reported_status=reported,
        metric_scores=result.get("metric_scores_json") or {},
        custom_definitions=custom_defs,
        member=member,
        strict_protected=strict_protected,
    )
    if untrusted_sem_single:
        reasons.append("UNTRUSTED_AUTHORITATIVE_SEMANTIC_SCORE_IGNORED")
    if rubric_reason:
        reasons.append(rubric_reason)
    effective_override = engine_status_override
    if rubric_override == "ERROR" or (rubric_override == "FAIL" and effective_override != "ERROR"):
        effective_override = rubric_override
    _finalize_derived_case_status(
        result,
        evidence,
        member=member,
        reported=reported,
        derived=derived,
        reasons=reasons,
        assertion_failed=assertion_failed,
        authoritative_unverified=authoritative_unverified,
        engine_status_override=effective_override,
    )


def _aggregate_case_trials(results: list[dict[str, Any]], total: int) -> None:
    for result in results:
        ev = result.get("evidence_json")
        samples = ev.get("aof_trials") if isinstance(ev, dict) else None
        if not isinstance(samples, list) or not samples:
            continue
        trial_dicts = [s for s in samples if isinstance(s, dict)]
        if not trial_dicts:
            continue
        if len(trial_dicts) == 1 and total <= 1:
            s0 = trial_dicts[0].get("metric_scores_json") or {}
            result["metric_scores_json"] = {
                k: v for k, v in s0.items() if k not in BACKEND_DERIVED_ONLY_METRICS
            }
            continue
        names: set[str] = {
            k
            for s in trial_dicts
            for k in (s.get("metric_scores_json") or {})
            if k not in BACKEND_DERIVED_ONLY_METRICS
        }
        for k, v in (result.get("metric_scores_json") or {}).items():
            if v is None and k not in BACKEND_DERIVED_ONLY_METRICS:
                names.add(k)
        stats = {
            key: _stats((s.get("metric_scores_json") or {}).get(key) for s in trial_dicts)
            for key in sorted(names)
        }
        if total > 1:
            result["trial_stats_json"] = dict(total_trials=total, metrics=stats)
        case_scores: dict[str, Any] = {}
        for key, stat in stats.items():
            if key == "AuthoritativeSemanticCorrectness" and any(
                (s.get("metric_scores_json") or {}).get(key) is None for s in trial_dicts
            ):
                case_scores[key] = None
            else:
                case_scores[key] = stat["mean"]
        result["metric_scores_json"] = case_scores
