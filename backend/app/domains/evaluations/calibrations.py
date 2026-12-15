"""Versioned 3-preset Project-level Judge Calibration with exact Clopper-Pearson bounds.

Strictly enforces ADR-0008's 10 calibration & statistical honesty invariants:
- Exact FPR = #(Human=FAIL, Judge=PASS) / #(Human=FAIL) with exact one-sided 95% Clopper-Pearson upper bound.
- Insufficient denominators yield INSUFFICIENT_EVIDENCE (never PASS just because k=0).
- Family-level deduplication (business_case_group_id): multi-trial samples & cache copies never inflate n.
- Raw LLM Agreement and final Hybrid Agreement recorded separately.
- 6-tuple fingerprint binding with automatic invalidation on drift.
- Platform-level QA certificates can never grant customer project release authority.
"""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN
from typing import Any, Mapping, Sequence

from app.core.attestation import (
    compute_judge_fingerprint as compute_judge_fingerprint,
    verify_six_tuple_judge_config,
)
from app.core.errors import ServiceError, forbidden
from app.core.statistics import (
    CLOPPER_PEARSON_METHOD,
    clopper_pearson_upper,
    clopper_pearson_upper_exact,
    min_zero_error_samples,
    quantize_six,
)
from app.core.db import scoped
from app.domains.audit import append
from app.domains.evaluations.metric_registry import resolve_metric_definition
from app.domains.projects import load_project
from app.models import (
    EvalCallRecord,
    EvalCase,
    EvalCaseResult,
    EvalDataset,
    EvalDatasetVersion,
    EvalRun,
    JudgeCalibration,
)
from app.models.base import utcnow
from .datasets import case_rows, conflict, invalid, one, page_rows

CALIBRATION_PRESET_VERSION = "v1"
RISK_TIERS = ("DEV_EXPLORATORY", "STANDARD_PRODUCTION", "HIGH_RISK_PRODUCTION")
_RISK_RANK = {
    "DEV_EXPLORATORY": 0,
    "STANDARD_PRODUCTION": 1,
    "HIGH_RISK_PRODUCTION": 2,
}
_SIX = Decimal("0.000001")

CALIBRATION_PRESETS_V1: dict[str, dict[str, Any]] = {
    "DEV_EXPLORATORY": {
        "preset_version": CALIBRATION_PRESET_VERSION,
        "risk_tier": "DEV_EXPLORATORY",
        "allows_protected_release": False,
        "require_calibration": False,
        "require_deterministic_hard_gate": False,
        "require_human_review": False,
        "min_agreement": None,
        "max_fpr_ci95_upper": None,
        "max_critical_fpr_ci95_upper": None,
        "min_citation_rate": None,
        "max_fbr": None,
        "max_unknown_rate": None,
        "min_confidence": "0.700000",
        "max_trial_stddev": "0.250000",
    },
    "STANDARD_PRODUCTION": {
        "preset_version": CALIBRATION_PRESET_VERSION,
        "risk_tier": "STANDARD_PRODUCTION",
        "allows_protected_release": True,
        "require_calibration": True,
        "require_deterministic_hard_gate": False,
        "require_human_review": False,
        "min_agreement": "0.900000",
        "max_fpr_ci95_upper": "0.050000",
        "max_critical_fpr_ci95_upper": "0.010000",
        "min_citation_rate": "1.000000",
        "max_fbr": "0.200000",
        "max_unknown_rate": "0.100000",
        "min_confidence": "0.750000",
        "max_trial_stddev": "0.150000",
    },
    "HIGH_RISK_PRODUCTION": {
        "preset_version": CALIBRATION_PRESET_VERSION,
        "risk_tier": "HIGH_RISK_PRODUCTION",
        "allows_protected_release": True,
        "require_calibration": True,
        "require_deterministic_hard_gate": True,
        "require_human_review": True,
        "min_agreement": "0.950000",
        "max_fpr_ci95_upper": "0.020000",
        "max_critical_fpr_ci95_upper": "0.005000",
        "min_citation_rate": "1.000000",
        "max_fbr": "0.150000",
        "max_unknown_rate": "0.050000",
        "min_confidence": "0.850000",
        "max_trial_stddev": "0.100000",
    },
}

_OVERRIDEABLE_DECIMAL_FIELDS = (
    "min_agreement",
    "max_fpr_ci95_upper",
    "max_critical_fpr_ci95_upper",
    "min_citation_rate",
    "max_fbr",
    "max_unknown_rate",
    "min_confidence",
    "max_trial_stddev",
)


def _dec(
    value: Any,
    *,
    field_name: str,
    allow_none: bool = False,
    min_val: Decimal = Decimal("0"),
    max_val: Decimal = Decimal("1"),
) -> Decimal | None:
    if value is None:
        if allow_none:
            return None
        raise invalid(f"{field_name} is required")
    if isinstance(value, bool):
        raise invalid(f"{field_name} must be a decimal number")
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise invalid(f"Invalid decimal for {field_name}") from None
    if not parsed.is_finite() or parsed < min_val or parsed > max_val:
        raise invalid(f"{field_name} must be between {min_val} and {max_val}")
    return quantize_six(parsed)


def resolve_calibration_preset(
    risk_tier: str,
    overrides: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Return an immutable versioned preset snapshot with optional validated enterprise overrides."""
    if risk_tier not in CALIBRATION_PRESETS_V1:
        raise invalid(f"Unsupported risk_tier: {risk_tier}")
    snapshot = deepcopy(CALIBRATION_PRESETS_V1[risk_tier])
    if not overrides:
        return snapshot

    allowed_keys = set(_OVERRIDEABLE_DECIMAL_FIELDS) | {
        "preset_version",
        "risk_tier",
        "allows_protected_release",
        "require_calibration",
        "require_deterministic_hard_gate",
        "require_human_review",
    }
    unknown = set(overrides.keys()) - allowed_keys
    if unknown:
        raise invalid(f"Unknown calibration preset override fields: {sorted(unknown)}")

    for field in _OVERRIDEABLE_DECIMAL_FIELDS:
        if field in overrides:
            is_fpr = field in ("max_fpr_ci95_upper", "max_critical_fpr_ci95_upper")
            val = _dec(
                overrides[field],
                field_name=field,
                allow_none=(risk_tier == "DEV_EXPLORATORY"),
                min_val=Decimal("0.000100") if is_fpr else Decimal("0"),
                max_val=Decimal("0.500000") if is_fpr else Decimal("1"),
            )
            snapshot[field] = str(val) if val is not None else None

    # Non-weakening invariant for DEV_EXPLORATORY / HIGH_RISK_PRODUCTION
    if risk_tier == "DEV_EXPLORATORY":
        snapshot["allows_protected_release"] = False
    elif risk_tier == "HIGH_RISK_PRODUCTION":
        snapshot["require_deterministic_hard_gate"] = True
        snapshot["require_human_review"] = True
        snapshot["require_calibration"] = True
    elif risk_tier == "STANDARD_PRODUCTION":
        snapshot["require_calibration"] = True
    return snapshot


def _require_human_admin(ctx) -> None:
    if ctx.role != "admin" or ctx.principal.machine:
        raise forbidden()


def _group_independent_families(
    adjudications: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, list[Mapping[str, Any]]], int]:
    families: dict[str, list[Mapping[str, Any]]] = {}
    ignored_cache_copies = 0
    for item in adjudications:
        if item.get("is_cache_copy"):
            ignored_cache_copies += 1
            continue
        group_id = (item.get("business_case_group_id") or item["case_key"]).strip()
        families.setdefault(group_id, []).append(item)
    return families, ignored_cache_copies


def _tally_citations(
    members: Sequence[Mapping[str, Any]],
) -> tuple[int, int, int, int, int, int, int]:
    """Return (ex_t, ex_p, int_t, int_p, sup_t, sup_p, sup_unverified) for one family."""
    totals = [0, 0, 0, 0]
    for idx, key in enumerate(("citation_existence_passed", "citation_integrity_passed")):
        vals = [m.get(key) for m in members if m.get(key) is not None]
        if vals:
            totals[idx * 2] = 1
            totals[idx * 2 + 1] = 1 if all(bool(v) for v in vals) else 0

    cit_members = [
        m
        for m in members
        if m.get("citation_existence_passed") is not None
        or m.get("citation_integrity_passed") is not None
        or m.get("citation_support_passed") is not None
    ]
    sup_t = sup_p = sup_unv = 0
    if cit_members:
        sup_vals = [m.get("citation_support_passed") for m in cit_members]
        if any(v is False for v in sup_vals):
            sup_t, sup_p = 1, 0
        elif any(v is None for v in sup_vals):
            sup_unv = 1
        else:
            sup_t, sup_p = 1, 1
    return (totals[0], totals[1], totals[2], totals[3], sup_t, sup_p, sup_unv)


def _derive_case_family(case: EvalCase) -> str:
    """Derive canonical independent family ID solely from server-owned EvalCase metadata."""
    tags = case.tags_json if isinstance(case.tags_json, list) else []
    for tag in tags:
        if isinstance(tag, str) and tag.startswith("family:"):
            family = tag[len("family:"):].strip()
            if family:
                return family
    if isinstance(case.input_json, Mapping):
        raw_group = case.input_json.get("business_case_group_id")
        if isinstance(raw_group, str) and raw_group.strip():
            return raw_group.strip()
    return case.case_key


def _extract_result_verdicts(
    result: EvalCaseResult,
    *,
    require_judge_assessment: bool = False,
    require_grounded_citations: bool = False,
) -> tuple[str, str, bool | None, bool | None, bool | None, bool]:
    """Derive raw Judge verdict, hybrid verdict, citation flags, and cache flag from EvalCaseResult."""
    evidence = result.evidence_json if isinstance(result.evidence_json, Mapping) else {}
    jv2 = evidence.get("aof_judge_v2") if isinstance(evidence.get("aof_judge_v2"), Mapping) else None
    raw_v = jv2.get("verdict") if isinstance(jv2, Mapping) else None
    if raw_v not in ("PASS", "FAIL", "UNKNOWN", "ERROR"):
        raw_v = (
            result.judge_assessment_status
            if result.judge_assessment_status in ("PASS", "FAIL", "UNKNOWN", "ERROR")
            else None
        )
    if raw_v is None:
        if require_judge_assessment:
            raise invalid("Production calibration source run lacks Judge v2 assessment")
        raw_v = "ERROR"
    hybrid_v = result.derived_status if result.derived_status in ("PASS", "FAIL", "UNKNOWN", "ERROR") else None
    if hybrid_v is None:
        hybrid_v = result.status if result.status in ("PASS", "FAIL", "ERROR") else raw_v

    cit = (
        result.citation_verification_json
        if isinstance(result.citation_verification_json, Mapping)
        else None
    )
    cit_ex: bool | None = None
    cit_int: bool | None = None
    cit_sup: bool | None = None
    if cit is not None:
        total = int(cit.get("total_citations") or 0)
        if total > 0:
            def _cit_flag(key: str, *, allow_none: bool = False) -> bool | None:
                val = cit.get(key)
                if val is None:
                    return None if allow_none else False
                if isinstance(val, bool):
                    return val
                return int(val) == total

            cit_ex = _cit_flag("existence_passed")
            cit_int = _cit_flag("integrity_passed")
            cit_sup = _cit_flag("support_passed", allow_none=True)
        elif cit.get("all_passed") is False:
            cit_ex, cit_int, cit_sup = False, False, False
    elif require_grounded_citations:
        cit_ex, cit_int, cit_sup = False, False, False

    is_cache = bool(
        evidence.get("cache_hit") is True or evidence.get("aof_cache_copy") is True
    )
    return raw_v, hybrid_v, cit_ex, cit_int, cit_sup, is_cache


def _build_authoritative_adjudications(
    db,
    ctx,
    *,
    dataset_version_id: str,
    risk_tier: str,
    source_eval_run: EvalRun | None,
    payload_adjudications: Sequence[Any],
    require_citations: bool = False,
) -> list[dict[str, Any]]:
    """Bind human adjudications to server-owned EvalCases (+ full population & per-case Judge provenance for prod)."""
    cases_by_key = {row.case_key: row for row in case_rows(db, ctx, dataset_version_id)}
    if not cases_by_key:
        raise invalid("Calibration dataset version has no cases")

    is_production = risk_tier != "DEV_EXPLORATORY"
    results_by_case_id: dict[str, EvalCaseResult] = {}
    ok_judge_case_result_ids: set[str] = set()
    if source_eval_run is not None:
        results_by_case_id = {
            row.case_id: row
            for row in db.scalars(
                scoped(ctx, EvalCaseResult).where(
                    EvalCaseResult.eval_run_id == source_eval_run.id
                )
            )
        }
        judge_calls = list(
            db.scalars(
                scoped(ctx, EvalCallRecord).where(
                    EvalCallRecord.eval_run_id == source_eval_run.id,
                    EvalCallRecord.call_role == "JUDGE",
                    EvalCallRecord.status == "OK",
                )
            )
        )
        ok_judge_case_result_ids = {
            rec.case_result_id for rec in judge_calls if rec.case_result_id is not None
        }

    any_grounded_case = any(
        isinstance(c.expected_contexts_json, list) and len(c.expected_contexts_json) > 0
        for c in cases_by_key.values()
    )
    seen_keys: set[str] = set()
    rows: list[dict[str, Any]] = []
    for item in payload_adjudications:
        key = item.case_key
        if key in seen_keys:
            raise invalid(f"Duplicate calibration case_key: {key}")
        seen_keys.add(key)
        case = cases_by_key.get(key)
        if case is None:
            raise invalid(f"Unknown calibration case_key: {key}")
        family_id = _derive_case_family(case)
        is_crit = bool(case.is_critical)
        has_grounded_ctx = bool(
            isinstance(case.expected_contexts_json, list)
            and len(case.expected_contexts_json) > 0
        )

        if source_eval_run is not None:
            case_res = results_by_case_id.get(case.id)
            if case_res is None:
                raise invalid(f"Source eval run lacks result for case_key: {key}")
            # P2R-01: Production calibration strictly requires per-case bound OK JUDGE call provenance.
            if is_production and case_res.id not in ok_judge_case_result_ids:
                raise conflict(
                    f"Production calibration source run lacks per-case OK JUDGE call provenance for case_key: {key}"
                )
            raw_v, hyb_v, cit_ex, cit_int, cit_sup, is_cache = _extract_result_verdicts(
                case_res,
                require_judge_assessment=is_production,
                require_grounded_citations=(is_production and require_citations and has_grounded_ctx),
            )
            cit_json = (
                case_res.citation_verification_json
                if isinstance(case_res.citation_verification_json, Mapping)
                else None
            )
            has_citations = bool(
                cit_json is not None and int(cit_json.get("total_citations") or 0) > 0
            )
        else:
            if item.raw_judge_verdict is None or item.hybrid_judge_verdict is None:
                raise invalid(
                    "raw_judge_verdict and hybrid_judge_verdict are required when source_eval_run_id is omitted"
                )
            raw_v = item.raw_judge_verdict
            hyb_v = item.hybrid_judge_verdict
            cit_ex = item.citation_existence_passed
            cit_int = item.citation_integrity_passed
            cit_sup = item.citation_support_passed
            is_cache = bool(item.is_cache_copy)
            has_citations = cit_ex is not None and cit_int is not None

        rows.append(
            {
                "case_key": key,
                "business_case_group_id": family_id,
                "is_critical": is_crit,
                "is_grounded": has_grounded_ctx or (not any_grounded_case),
                "has_citations": has_citations,
                "human_verdict": item.human_verdict,
                "raw_judge_verdict": raw_v,
                "hybrid_judge_verdict": hyb_v,
                "citation_existence_passed": cit_ex,
                "citation_integrity_passed": cit_int,
                "citation_support_passed": cit_sup,
                "is_cache_copy": is_cache,
            }
        )
    # P2R-01: Prevent selective omission of unfavorable cases from the calibration dataset!
    if is_production and seen_keys != set(cases_by_key.keys()):
        missing_count = len(set(cases_by_key.keys()) - seen_keys)
        raise invalid(
            f"Production calibration must adjudicate all {len(cases_by_key)} cases in dataset version (missing {missing_count})"
        )
    return rows


def _verify_source_eval_run_for_calibration(
    db,
    ctx,
    *,
    project_id: str,
    dataset_version_id: str,
    risk_tier: str,
    source_eval_run_id: str | None,
    judge_model: str,
    resolved_model_revision: str,
    fingerprint: str,
) -> EvalRun | None:
    if source_eval_run_id is None:
        if risk_tier != "DEV_EXPLORATORY":
            raise invalid(
                "Production Judge calibration requires a verified source_eval_run_id"
            )
        return None
    src = one(
        db,
        scoped(ctx, EvalRun).where(
            EvalRun.id == str(source_eval_run_id),
            EvalRun.project_id == project_id,
        ),
    )
    if (
        src.origin in ("CACHE", "MANUAL_IMPORT")
        or src.cache_source_eval_run_id is not None
        or src.status != "COMPLETED"
        or src.integrity_status != "VERIFIED"
    ):
        raise conflict(
            "Calibration source eval run must be a completed verified non-cache run"
        )
    if src.dataset_version_id != dataset_version_id:
        raise invalid(
            "Calibration source eval run dataset_version_id does not match calibration_dataset_version_id"
        )
    if risk_tier != "DEV_EXPLORATORY":
        if (
            src.origin != "PLATFORM_RUNNER"
            or src.trust_level != "ATTESTED"
            or getattr(src, "wire_version", 1) < 2
        ):
            raise conflict(
                "Production calibration source eval run must be an attested Wire v2 PLATFORM_RUNNER run"
            )
        if src.judge_fingerprint_sha256 != fingerprint:
            raise conflict(
                "Calibration source eval run judge_fingerprint_sha256 must match calibration fingerprint"
            )
        if not verify_six_tuple_judge_config(
            src.env_fingerprint_json,
            expected_fingerprint=fingerprint,
            expected_model=judge_model,
            expected_revision=resolved_model_revision,
        ):
            raise conflict(
                "Production calibration source eval run requires valid 6-component aof_judge_config matching fingerprint"
            )
        judge_calls = list(
            db.scalars(
                scoped(ctx, EvalCallRecord).where(
                    EvalCallRecord.eval_run_id == src.id,
                    EvalCallRecord.call_role == "JUDGE",
                )
            )
        )
        if not judge_calls or not any(rec.status == "OK" for rec in judge_calls):
            raise conflict(
                "Production calibration source eval run requires OK JUDGE call records"
            )
        for rec in judge_calls:
            if (
                rec.model_name != judge_model.strip()
                or rec.resolved_model_revision != resolved_model_revision.strip()
            ):
                raise conflict(
                    "Calibration source eval run JUDGE call records mismatch judge_model or resolved_model_revision"
                )
    return src


def _evaluate_family_members(members: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Compute paired member outcomes first, then aggregate conservatively at family level (F28)."""
    has_human_fail = any(m["human_verdict"] == "FAIL" for m in members)
    has_human_pass = any(m["human_verdict"] == "PASS" for m in members)
    raw_all_agree = all(m["raw_judge_verdict"] == m["human_verdict"] for m in members)
    hybrid_all_agree = all(
        m["hybrid_judge_verdict"] == m["human_verdict"] for m in members
    )
    has_unknown = any(m["hybrid_judge_verdict"] == "UNKNOWN" for m in members)
    has_false_pass = any(
        m["human_verdict"] == "FAIL" and m["hybrid_judge_verdict"] == "PASS"
        for m in members
    )
    has_false_block = any(
        m["human_verdict"] == "PASS" and m["hybrid_judge_verdict"] == "FAIL"
        for m in members
    )
    crit_fail_members = [
        m for m in members if m.get("is_critical") and m["human_verdict"] == "FAIL"
    ]
    return {
        "has_human_fail": has_human_fail,
        "has_human_pass": has_human_pass,
        "raw_agree": raw_all_agree,
        "hybrid_agree": hybrid_all_agree,
        "has_unknown": has_unknown,
        "has_false_pass": has_false_pass,
        "has_false_block": has_false_block,
        "has_crit_fail": bool(crit_fail_members),
        "has_crit_false_pass": any(
            m["hybrid_judge_verdict"] == "PASS" for m in crit_fail_members
        ),
    }


def _aggregate_family_stats(
    adjudications: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Deduplicate by business_case_group_id and compute exact paired family-level confusion & citation stats."""
    families, ignored_cache_copies = _group_independent_families(adjudications)
    independent_family_count = len(families)
    counts = {
        "human_fail": 0,
        "false_pass": 0,
        "human_pass": 0,
        "false_block": 0,
        "crit_human_fail": 0,
        "crit_false_pass": 0,
        "unknown": 0,
        "raw_agree": 0,
        "hybrid_agree": 0,
        "cit_ex_total": 0,
        "cit_ex_pass": 0,
        "cit_int_total": 0,
        "cit_int_pass": 0,
        "cit_sup_total": 0,
        "cit_sup_pass": 0,
        "cit_sup_unverified": 0,
        "cit_required_families": 0,
        "cit_missing_cases": 0,
    }

    for members in families.values():
        fam = _evaluate_family_members(members)
        counts["unknown"] += int(fam["has_unknown"])
        counts["raw_agree"] += int(fam["raw_agree"])
        counts["hybrid_agree"] += int(fam["hybrid_agree"])
        if fam["has_human_fail"]:
            counts["human_fail"] += 1
            counts["false_pass"] += int(fam["has_false_pass"])
        if fam["has_human_pass"]:
            counts["human_pass"] += 1
            counts["false_block"] += int(fam["has_false_block"])
        if fam["has_crit_fail"]:
            counts["crit_human_fail"] += 1
            counts["crit_false_pass"] += int(fam["has_crit_false_pass"])
        if any(m.get("is_grounded", True) for m in members):
            counts["cit_required_families"] += 1
        # P1-01: Track per-case missing/zero citations BEFORE family deduplication so cited siblings
        # in the same business-case family can never conceal an uncited or zero-citation case.
        counts["cit_missing_cases"] += sum(
            1
            for m in members
            if m.get("is_grounded", True)
            and (
                m.get("has_citations") is False
                or m.get("citation_existence_passed") is None
                or m.get("citation_integrity_passed") is None
            )
        )

        ex_t, ex_p, int_t, int_p, sup_t, sup_p, sup_u = _tally_citations(members)
        counts["cit_ex_total"] += ex_t
        counts["cit_ex_pass"] += ex_p
        counts["cit_int_total"] += int_t
        counts["cit_int_pass"] += int_p
        counts["cit_sup_total"] += sup_t
        counts["cit_sup_pass"] += sup_p
        counts["cit_sup_unverified"] += sup_u

    def _ratio(num: int, den: int) -> Decimal | None:
        if den <= 0:
            return None
        return (Decimal(num) / Decimal(den)).quantize(_SIX, rounding=ROUND_HALF_EVEN)

    hf, fp = counts["human_fail"], counts["false_pass"]
    chf, cfp = counts["crit_human_fail"], counts["crit_false_pass"]
    return {
        "independent_family_count": independent_family_count,
        "ignored_cache_copies": ignored_cache_copies,
        "raw_sample_count": len(adjudications),
        "human_fail_count": hf,
        "false_pass_count": fp,
        "human_pass_count": counts["human_pass"],
        "false_block_count": counts["false_block"],
        "critical_human_fail_count": chf,
        "critical_false_pass_count": cfp,
        "unknown_count": counts["unknown"],
        "raw_llm_agreement": _ratio(counts["raw_agree"], independent_family_count),
        "hybrid_agreement": _ratio(counts["hybrid_agree"], independent_family_count),
        "observed_fpr": _ratio(fp, hf),
        "fpr_ci95_upper_exact": (
            clopper_pearson_upper_exact(fp, hf) if hf > 0 else None
        ),
        "fpr_ci95_upper": clopper_pearson_upper(fp, hf) if hf > 0 else None,
        "critical_observed_fpr": _ratio(cfp, chf),
        "critical_fpr_ci95_upper_exact": (
            clopper_pearson_upper_exact(cfp, chf) if chf > 0 else None
        ),
        "critical_fpr_ci95_upper": clopper_pearson_upper(cfp, chf) if chf > 0 else None,
        "observed_fbr": _ratio(counts["false_block"], counts["human_pass"]),
        "unknown_rate": _ratio(counts["unknown"], independent_family_count),
        "citation_existence_rate": _ratio(
            counts["cit_ex_pass"], counts["cit_ex_total"]
        ),
        "citation_integrity_rate": _ratio(
            counts["cit_int_pass"], counts["cit_int_total"]
        ),
        "citation_support_rate": _ratio(
            counts["cit_sup_pass"], counts["cit_sup_total"]
        ),
        "citation_counts": {
            "existence": {
                "passed": counts["cit_ex_pass"],
                "total": counts["cit_ex_total"],
            },
            "integrity": {
                "passed": counts["cit_int_pass"],
                "total": counts["cit_int_total"],
            },
            "support": {
                "passed": counts["cit_sup_pass"],
                "total": counts["cit_sup_total"],
                "unverified": counts["cit_sup_unverified"],
            },
            "required_families": counts["cit_required_families"],
            "missing_cases": counts["cit_missing_cases"],
        },
    }


def _opt_dec(preset: Mapping[str, Any], key: str) -> Decimal | None:
    return Decimal(str(preset[key])) if preset.get(key) is not None else None


def _check_fpr_stratum(
    *,
    label: str,
    max_fpr: Decimal | None,
    n_count: int,
    exact_upper: Decimal | None,
    display_upper: Decimal | None,
    reasons: list[str],
) -> tuple[bool, bool]:
    if max_fpr is None:
        return False, False
    min_n = min_zero_error_samples(max_fpr)
    if n_count < min_n:
        reasons.append(f"INSUFFICIENT_{label}_SAMPLES:{n_count}<{min_n}")
        return True, False
    if exact_upper is None or exact_upper > max_fpr:
        reasons.append(f"{label}_CI95_UPPER_EXCEEDED:{display_upper}>{max_fpr}")
        return False, True
    return False, False


def _check_citation_bounds(
    min_cit: Decimal | None, stats: Mapping[str, Any], reasons: list[str]
) -> tuple[bool, bool]:
    if min_cit is None:
        return False, False
    insufficient = False
    failed = False
    for label, key in (
        ("CITATION_EXISTENCE", "citation_existence_rate"),
        ("CITATION_INTEGRITY", "citation_integrity_rate"),
        ("CITATION_SUPPORT", "citation_support_rate"),
    ):
        rate = stats[key]
        if rate is None:
            insufficient = True
            reasons.append(f"{label}_EVIDENCE_MISSING")
        elif rate < min_cit:
            failed = True
            reasons.append(f"{label}_BELOW_THRESHOLD:{rate}<{min_cit}")
    cit_counts = stats.get("citation_counts")
    if isinstance(cit_counts, Mapping):
        sup_unverified = int((cit_counts.get("support") or {}).get("unverified") or 0)
        if sup_unverified > 0:
            insufficient = True
            reasons.append(f"CITATION_SUPPORT_UNVERIFIED:{sup_unverified}")
        req_fams = int(cit_counts.get("required_families") or 0)
        ex_total = int((cit_counts.get("existence") or {}).get("total") or 0)
        if req_fams > 0 and ex_total < req_fams:
            insufficient = True
            reasons.append(f"CITATION_COVERAGE_INSUFFICIENT:{ex_total}<{req_fams}")
        missing_cases = int(cit_counts.get("missing_cases") or 0)
        if missing_cases > 0:
            insufficient = True
            reasons.append(f"CITATION_CASE_COVERAGE_MISSING:{missing_cases}")
    return insufficient, failed


def _classify_calibration(
    risk_tier: str, preset: Mapping[str, Any], stats: Mapping[str, Any]
) -> tuple[str, list[str]]:
    """Determine qualification status strictly from exact statistics and versioned preset."""
    if stats["independent_family_count"] == 0:
        return "INSUFFICIENT_EVIDENCE", ["NO_INDEPENDENT_FAMILIES"]
    if risk_tier == "DEV_EXPLORATORY":
        return "QUALIFIED", ["EXPLORATORY_ONLY_NO_PROTECTED_RELEASE_AUTHORITY"]

    reasons: list[str] = []
    ins1, fail1 = _check_fpr_stratum(
        label="HUMAN_FAIL",
        max_fpr=_opt_dec(preset, "max_fpr_ci95_upper"),
        n_count=stats["human_fail_count"],
        exact_upper=stats["fpr_ci95_upper_exact"],
        display_upper=stats["fpr_ci95_upper"],
        reasons=reasons,
    )
    ins2, fail2 = _check_fpr_stratum(
        label="CRITICAL_HUMAN_FAIL",
        max_fpr=_opt_dec(preset, "max_critical_fpr_ci95_upper"),
        n_count=stats["critical_human_fail_count"],
        exact_upper=stats["critical_fpr_ci95_upper_exact"],
        display_upper=stats["critical_fpr_ci95_upper"],
        reasons=reasons,
    )
    ins3, fail3 = _check_citation_bounds(
        _opt_dec(preset, "min_citation_rate"), stats, reasons
    )
    insufficient = ins1 or ins2 or ins3
    failed = fail1 or fail2 or fail3

    min_agreement = _opt_dec(preset, "min_agreement")
    if min_agreement is not None and (
        stats["hybrid_agreement"] is None or stats["hybrid_agreement"] < min_agreement
    ):
        failed = True
        reasons.append(
            f"AGREEMENT_BELOW_THRESHOLD:{stats['hybrid_agreement']}<{min_agreement}"
        )

    max_fbr = _opt_dec(preset, "max_fbr")
    if max_fbr is not None and stats["observed_fbr"] is not None and stats["observed_fbr"] > max_fbr:
        failed = True
        reasons.append(f"FBR_EXCEEDED:{stats['observed_fbr']}>{max_fbr}")

    max_unk = _opt_dec(preset, "max_unknown_rate")
    if max_unk is not None and stats["unknown_rate"] is not None and stats["unknown_rate"] > max_unk:
        failed = True
        reasons.append(f"UNKNOWN_RATE_EXCEEDED:{stats['unknown_rate']}>{max_unk}")

    if failed:
        return "FAILED", reasons
    if insufficient:
        return "INSUFFICIENT_EVIDENCE", reasons
    return "QUALIFIED", reasons


def create_judge_calibration(db, ctx, project_id: str, payload) -> JudgeCalibration:
    """Create and programmatically score a Project-level JudgeCalibration record."""
    _require_human_admin(ctx)
    project = load_project(db, ctx, project_id)
    if getattr(payload, "platform_qa_certificate", None) is not None:
        raise ServiceError(
            422,
            "VALIDATION_ERROR",
            "Platform-level QA certificates cannot directly qualify customer project Judges",
        )

    dataset_version = one(
        db,
        scoped(ctx, EvalDatasetVersion).where(
            EvalDatasetVersion.id == str(payload.calibration_dataset_version_id)
        ),
    )
    # Verify dataset belongs to this project
    one(
        db,
        scoped(ctx, EvalDataset).where(
            EvalDataset.id == dataset_version.dataset_id,
            EvalDataset.project_id == project.id,
        ),
    )

    preset = resolve_calibration_preset(
        payload.risk_tier, payload.preset_overrides
    )
    fingerprint = compute_judge_fingerprint(
        judge_model=payload.judge_model,
        resolved_model_revision=payload.resolved_model_revision,
        scoring_prompt_sha256=payload.scoring_prompt_sha256,
        rubric_sha256=payload.rubric_sha256,
        sampling_decoding_params_sha256=payload.sampling_decoding_params_sha256,
        calibration_dataset_version_id=dataset_version.id,
        evidence_dependency_sha256=payload.evidence_dependency_sha256,
    )
    source_eval_run = _verify_source_eval_run_for_calibration(
        db,
        ctx,
        project_id=project.id,
        dataset_version_id=dataset_version.id,
        risk_tier=payload.risk_tier,
        source_eval_run_id=(
            str(payload.source_eval_run_id)
            if payload.source_eval_run_id is not None
            else None
        ),
        judge_model=payload.judge_model,
        resolved_model_revision=payload.resolved_model_revision,
        fingerprint=fingerprint,
    )
    source_eval_run_id = source_eval_run.id if source_eval_run is not None else None
    authoritative_samples = _build_authoritative_adjudications(
        db,
        ctx,
        dataset_version_id=dataset_version.id,
        risk_tier=payload.risk_tier,
        source_eval_run=source_eval_run,
        payload_adjudications=payload.adjudications,
        require_citations=(preset.get("min_citation_rate") is not None),
    )
    stats = _aggregate_family_stats(authoritative_samples)
    status, reasons = _classify_calibration(payload.risk_tier, preset, stats)

    expires_at: datetime | None = None
    if payload.valid_days is not None:
        expires_at = utcnow() + timedelta(days=payload.valid_days)

    row = JudgeCalibration(
        workspace_id=ctx.workspace_id,
        project_id=project.id,
        risk_tier=payload.risk_tier,
        preset_version=CALIBRATION_PRESET_VERSION,
        preset_snapshot_json=preset,
        status=status,
        judge_model=payload.judge_model.strip(),
        resolved_model_revision=payload.resolved_model_revision.strip(),
        scoring_prompt_sha256=payload.scoring_prompt_sha256.lower(),
        rubric_sha256=payload.rubric_sha256.lower(),
        sampling_decoding_params_sha256=payload.sampling_decoding_params_sha256.lower(),
        calibration_dataset_version_id=dataset_version.id,
        evidence_dependency_sha256=(
            payload.evidence_dependency_sha256.lower()
            if payload.evidence_dependency_sha256
            else None
        ),
        fingerprint_sha256=fingerprint,
        independent_family_count=stats["independent_family_count"],
        human_fail_count=stats["human_fail_count"],
        false_pass_count=stats["false_pass_count"],
        human_pass_count=stats["human_pass_count"],
        false_block_count=stats["false_block_count"],
        critical_human_fail_count=stats["critical_human_fail_count"],
        critical_false_pass_count=stats["critical_false_pass_count"],
        unknown_count=stats["unknown_count"],
        raw_llm_agreement=stats["raw_llm_agreement"],
        hybrid_agreement=stats["hybrid_agreement"],
        observed_fpr=stats["observed_fpr"],
        fpr_ci95_upper=stats["fpr_ci95_upper"],
        critical_observed_fpr=stats["critical_observed_fpr"],
        critical_fpr_ci95_upper=stats["critical_fpr_ci95_upper"],
        observed_fbr=stats["observed_fbr"],
        citation_existence_rate=stats["citation_existence_rate"],
        citation_integrity_rate=stats["citation_integrity_rate"],
        citation_support_rate=stats["citation_support_rate"],
        stats_method_version=CLOPPER_PEARSON_METHOD,
        details_json={
            "reasons": reasons,
            "raw_sample_count": stats["raw_sample_count"],
            "ignored_cache_copies": stats["ignored_cache_copies"],
            "unknown_rate": str(stats["unknown_rate"])
            if stats["unknown_rate"] is not None
            else None,
            "citation_counts": stats["citation_counts"],
        },
        source_eval_run_id=source_eval_run_id,
        expires_at=expires_at,
        calibrated_by=ctx.principal.id,
    )
    db.add(row)
    db.flush()
    append(
        db,
        ctx,
        "judge_calibration.create",
        "judge_calibration",
        row.id,
        details={
            "project_id": project.id,
            "risk_tier": row.risk_tier,
            "status": row.status,
            "fingerprint_sha256": row.fingerprint_sha256,
            "independent_family_count": row.independent_family_count,
        },
    )
    return row


def list_judge_calibrations(db, ctx, project_id: str, page: int, size: int, view_fn):
    load_project(db, ctx, project_id)
    query = (
        scoped(ctx, JudgeCalibration)
        .where(JudgeCalibration.project_id == project_id)
        .order_by(JudgeCalibration.created_at.desc(), JudgeCalibration.id.desc())
    )
    return page_rows(db, query, page, size, view_fn)


def load_judge_calibration(db, ctx, identifier: str) -> JudgeCalibration:
    return one(
        db, scoped(ctx, JudgeCalibration).where(JudgeCalibration.id == identifier)
    )


def invalidate_judge_calibration(
    db, ctx, identifier: str, reason: str, expected_version: int, redactor=None
) -> JudgeCalibration:
    _require_human_admin(ctx)
    row = load_judge_calibration(db, ctx, identifier)
    if row.version_no != expected_version:
        raise ServiceError(409, "STALE_VERSION", "Judge calibration version mismatch")
    cleaned = reason.strip()
    if redactor is not None:
        cleaned = redactor.redact(cleaned)
    row.status = "INVALIDATED"
    row.invalidated_reason = cleaned
    append(
        db,
        ctx,
        "judge_calibration.invalidate",
        "judge_calibration",
        row.id,
        details={"reason": row.invalidated_reason},
    )
    db.flush()
    return row


def _reconstruct_calibration_stats(cal: JudgeCalibration) -> dict[str, Any]:
    """Rebuild exact sufficient statistics from persisted JudgeCalibration columns (F02)."""
    n_fam = int(cal.independent_family_count or 0)
    hf = int(cal.human_fail_count or 0)
    fp = int(cal.false_pass_count or 0)
    chf = int(cal.critical_human_fail_count or 0)
    cfp = int(cal.critical_false_pass_count or 0)
    unk = int(cal.unknown_count or 0)
    unk_rate = (
        (Decimal(unk) / Decimal(n_fam)).quantize(_SIX, rounding=ROUND_HALF_EVEN)
        if n_fam > 0
        else None
    )
    return {
        "independent_family_count": n_fam,
        "human_fail_count": hf,
        "false_pass_count": fp,
        "critical_human_fail_count": chf,
        "critical_false_pass_count": cfp,
        "unknown_count": unk,
        "hybrid_agreement": (
            Decimal(str(cal.hybrid_agreement))
            if cal.hybrid_agreement is not None
            else None
        ),
        "fpr_ci95_upper_exact": (
            clopper_pearson_upper_exact(fp, hf) if hf > 0 else None
        ),
        "fpr_ci95_upper": clopper_pearson_upper(fp, hf) if hf > 0 else None,
        "critical_fpr_ci95_upper_exact": (
            clopper_pearson_upper_exact(cfp, chf) if chf > 0 else None
        ),
        "critical_fpr_ci95_upper": (
            clopper_pearson_upper(cfp, chf) if chf > 0 else None
        ),
        "observed_fbr": (
            Decimal(str(cal.observed_fbr)) if cal.observed_fbr is not None else None
        ),
        "unknown_rate": unk_rate,
        "citation_existence_rate": (
            Decimal(str(cal.citation_existence_rate))
            if cal.citation_existence_rate is not None
            else None
        ),
        "citation_integrity_rate": (
            Decimal(str(cal.citation_integrity_rate))
            if cal.citation_integrity_rate is not None
            else None
        ),
        "citation_support_rate": (
            Decimal(str(cal.citation_support_rate))
            if cal.citation_support_rate is not None
            else None
        ),
        "citation_counts": (
            cal.details_json.get("citation_counts")
            if isinstance(cal.details_json, Mapping)
            else None
        ),
    }


def _verify_eval_run_judge_identity(
    db, ctx, cal: JudgeCalibration, eval_run: EvalRun | None
) -> str | None:
    """Confirm eval_run's 6-component Judge config and JUDGE call records match calibration (P2R-02, P2R-09)."""
    if eval_run is None:
        return None
    if not verify_six_tuple_judge_config(
        eval_run.env_fingerprint_json,
        expected_fingerprint=cal.fingerprint_sha256,
        expected_model=cal.judge_model,
        expected_revision=cal.resolved_model_revision,
    ):
        return "JUDGE_CALIBRATION_INVALIDATED"

    mcfg = (
        eval_run.model_config_json
        if isinstance(eval_run.model_config_json, Mapping)
        else {}
    )
    if mcfg.get("mode") == "deterministic":
        return "JUDGE_CALIBRATION_INVALIDATED"
    judge_raw = mcfg.get("judge")
    judge_entry: Mapping[str, Any] = judge_raw if isinstance(judge_raw, Mapping) else {}
    reported_model = judge_entry.get("model") or judge_entry.get("model_name")
    if reported_model and str(reported_model).strip() != cal.judge_model:
        return "JUDGE_CALIBRATION_INVALIDATED"
    reported_rev = judge_entry.get("resolved_model_revision")
    if reported_rev and str(reported_rev).strip() != cal.resolved_model_revision:
        return "JUDGE_CALIBRATION_INVALIDATED"

    # P2R-09: For verified CACHE copies, resolve immutable JUDGE call records from source eval run.
    call_owner_id = eval_run.id
    if eval_run.origin == "CACHE":
        if not eval_run.cache_source_eval_run_id:
            return "JUDGE_CALIBRATION_INVALIDATED"
        call_owner_id = eval_run.cache_source_eval_run_id

    judge_calls = list(
        db.scalars(
            scoped(ctx, EvalCallRecord).where(
                EvalCallRecord.eval_run_id == call_owner_id,
                EvalCallRecord.call_role == "JUDGE",
            )
        )
    )
    for rec in judge_calls:
        if (
            rec.model_name != cal.judge_model
            or rec.resolved_model_revision != cal.resolved_model_revision
        ):
            return "JUDGE_CALIBRATION_INVALIDATED"
    metrics = eval_run.metrics_json if isinstance(eval_run.metrics_json, Mapping) else {}
    has_judge_metric = any(
        v is not None
        and (defn := resolve_metric_definition(k)) is not None
        and defn.requires_judge_calibration
        for k, v in metrics.items()
    )
    if has_judge_metric and not any(rec.status == "OK" for rec in judge_calls):
        return "JUDGE_CALIBRATION_INVALIDATED"
    return None


def verify_judge_calibration_for_gate(
    db,
    ctx,
    *,
    project_id: str,
    required_risk_tier: str,
    judge_fingerprint_sha256: str | None,
    policy_preset: Mapping[str, Any] | None = None,
    eval_run: EvalRun | None = None,
) -> tuple[JudgeCalibration | None, str | None]:
    """Verify an active, non-expired QUALIFIED Project-level JudgeCalibration matching fingerprint & policy.

    Re-evaluates persisted sufficient statistics against the consuming policy's effective preset (F02)
    and verifies the eval run's recorded Judge model/revision identity (F03).
    """
    if required_risk_tier == "DEV_EXPLORATORY":
        return None, None
    if not judge_fingerprint_sha256:
        return None, "JUDGE_CALIBRATION_REQUIRED"

    effective_preset = resolve_calibration_preset(required_risk_tier, policy_preset)
    now = utcnow()
    candidates = list(
        db.scalars(
            scoped(ctx, JudgeCalibration)
            .where(
                JudgeCalibration.project_id == project_id,
                JudgeCalibration.fingerprint_sha256 == judge_fingerprint_sha256,
            )
            .order_by(JudgeCalibration.created_at.desc(), JudgeCalibration.id.desc())
        )
    )
    for cal in candidates:
        if _RISK_RANK.get(cal.risk_tier, -1) < _RISK_RANK.get(required_risk_tier, 99):
            continue
        if cal.status == "QUALIFIED":
            if cal.expires_at is not None and cal.expires_at <= now:
                cal.status = "EXPIRED"
                db.flush()
                return None, "JUDGE_CALIBRATION_EXPIRED"
            recheck, _ = _classify_calibration(
                required_risk_tier,
                effective_preset,
                _reconstruct_calibration_stats(cal),
            )
            if recheck == "INSUFFICIENT_EVIDENCE":
                return None, "JUDGE_CALIBRATION_INSUFFICIENT_EVIDENCE"
            if recheck != "QUALIFIED":
                return None, "JUDGE_CALIBRATION_FAILED"
            identity_err = _verify_eval_run_judge_identity(db, ctx, cal, eval_run)
            if identity_err is not None:
                return None, identity_err
            return cal, None
        if cal.status == "INVALIDATED":
            return None, "JUDGE_CALIBRATION_INVALIDATED"
        if cal.status == "EXPIRED":
            return None, "JUDGE_CALIBRATION_EXPIRED"
        if cal.status == "INSUFFICIENT_EVIDENCE":
            return None, "JUDGE_CALIBRATION_INSUFFICIENT_EVIDENCE"
        if cal.status == "FAILED":
            return None, "JUDGE_CALIBRATION_FAILED"

    other_qualified = db.scalar(
        scoped(ctx, JudgeCalibration).where(
            JudgeCalibration.project_id == project_id,
            JudgeCalibration.status == "QUALIFIED",
            JudgeCalibration.fingerprint_sha256 != judge_fingerprint_sha256,
        )
    )
    if other_qualified is not None:
        return None, "JUDGE_CALIBRATION_INVALIDATED"
    return None, "JUDGE_CALIBRATION_REQUIRED"
