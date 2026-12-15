"""Exact statistical honesty engine for Platform R&D QA (PQA-10..PQA-16).

Hardened against Pass 1 & Pass 2 audit findings:
- Verified Clopper-Pearson domain (1 <= n <= 1_000_000, 1e-9 <= alpha <= 0.5) with
  convergence verification.
- Cache-copy anti-inflation: `is_cache_hit=True` requires `cache_source_case_key` and
  folds into its source family (can never create an independent family).
- Strict expected-case & adjudication alignment: reduced expected_cases cannot silently
  hide extra adjudicated cases; missing observations become explicit ERRORs.
- Mixed-family honesty: FBR counts any Human=PASS FAIL member even if a sibling is
  UNKNOWN; risk-stratum denominators are computed strictly from members of THAT risk
  stratum (preventing lower-risk FAIL + critical PASS from manufacturing critical FAILs).
- Project x Risk-Stratum intersection checks prevent cross-stratum masking.
- Mandatory citation coverage verifies all expected citations (and per-case coverage).
- HIGH_RISK_PRODUCTION deterministic hard gates & human review attestations enforced.
- Multi-trial integrity: verifies `trial_results` cardinality & strict-v1 reconstruction.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_EVEN, localcontext
from fractions import Fraction
import math
from typing import Any, Iterable

from qa.platform_qa.models import (
    AblationVariant,
    AdjudicationRecord,
    BenchmarkCase,
    CalibrationPolicyThresholds,
    CaseObservation,
    HumanVerdict,
    JudgeVerdict,
    QualificationStatus,
    RiskStratum,
)

SIX = Decimal("0.000001")
CLOPPER_PEARSON_METHOD = "CLOPPER_PEARSON_ONE_SIDED_EXACT_V1"
MAX_VERIFIED_BINOMIAL_N = 1_000_000
MIN_VERIFIED_ALPHA = Decimal("0.000000001")
MAX_VERIFIED_ALPHA = Decimal("0.5")


def _q6(value: Decimal) -> Decimal:
    return value.quantize(SIX, rounding=ROUND_HALF_EVEN)


def _decimal_to_fraction(value: Decimal) -> Fraction:
    return Fraction(value)


def _betacf(a: float, b: float, x: float) -> float:
    """Modified Lentz continued fraction for regularized incomplete beta I_x(a, b)."""
    max_iter = 2000
    eps = 3.0e-15
    fpmin = 1.0e-300
    qab = a + b
    qap = a + 1.0
    qam = a - 1.0
    c = 1.0
    d = 1.0 - qab * x / qap
    if abs(d) < fpmin:
        d = fpmin
    d = 1.0 / d
    h = d
    for m in range(1, max_iter + 1):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        if abs(d) < fpmin:
            d = fpmin
        c = 1.0 + aa / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        if abs(d) < fpmin:
            d = fpmin
        c = 1.0 + aa / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < eps:
            return h
    raise ArithmeticError(
        f"Regularized incomplete beta continued fraction did not converge (a={a}, b={b}, x={x})"
    )


def regularized_incomplete_beta(x: float, a: float, b: float) -> float:
    """Exact regularized incomplete beta function I_x(a, b) for x in [0, 1]."""
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    bt = math.exp(
        math.lgamma(a + b)
        - math.lgamma(a)
        - math.lgamma(b)
        + a * math.log(x)
        + b * math.log(1.0 - x)
    )
    if x < (a + 1.0) / (a + b + 2.0):
        return bt * _betacf(a, b, x) / a
    return 1.0 - bt * _betacf(b, a, 1.0 - x) / b


def clopper_pearson_upper_exact(
    k: int, n: int, alpha: Decimal = Decimal("0.05")
) -> Decimal:
    """Exact one-sided (1 - alpha) Clopper-Pearson upper bound U_{1-alpha}(k, n)."""
    if type(k) is not int or type(n) is not int:
        raise ValueError("k and n must be integers")
    if n < 1 or n > MAX_VERIFIED_BINOMIAL_N or k < 0 or k > n:
        raise ValueError(
            f"Binomial parameters out of verified exact range: k={k}, n={n} "
            f"(max_n={MAX_VERIFIED_BINOMIAL_N})"
        )
    if not (MIN_VERIFIED_ALPHA <= alpha <= MAX_VERIFIED_ALPHA):
        raise ValueError(
            f"alpha must be in [{MIN_VERIFIED_ALPHA}, {MAX_VERIFIED_ALPHA}], got {alpha}"
        )
    if k == n:
        return Decimal("1")
    if k == 0:
        with localcontext() as ctx:
            ctx.prec = 50
            return Decimal("1") - (alpha.ln() / Decimal(n)).exp()

    target = 1.0 - float(alpha)
    a = float(k + 1)
    b = float(n - k)
    lo = 0.0
    hi = min(1.0, max(float(k + 1) / float(n), 1e-12) * 100.0 + 1e-6)
    while hi < 1.0 and regularized_incomplete_beta(hi, a, b) < target:
        lo = hi
        hi = min(1.0, hi * 4.0)
    for _ in range(120):
        mid = 0.5 * (lo + hi)
        if mid == lo or mid == hi:
            break
        if regularized_incomplete_beta(mid, a, b) < target:
            lo = mid
        else:
            hi = mid
    est = 0.5 * (lo + hi)
    if est <= 0.0 or not math.isfinite(est):
        raise ArithmeticError(f"Clopper-Pearson upper bound underflowed for k={k}, n={n}")
    return Decimal(f"{est:.15f}")


def clopper_pearson_upper(
    k: int, n: int, alpha: Decimal = Decimal("0.05")
) -> Decimal:
    """Quantized 6-decimal display value of the exact one-sided Clopper-Pearson bound."""
    return _q6(clopper_pearson_upper_exact(k, n, alpha=alpha))


def aggregate_strict_v1_verdict(verdicts: list[JudgeVerdict]) -> JudgeVerdict:
    priority = {
        JudgeVerdict.ERROR: 0,
        JudgeVerdict.FAIL: 1,
        JudgeVerdict.UNKNOWN: 2,
        JudgeVerdict.PASS: 3,
    }
    return min(verdicts, key=lambda v: priority[v])


def validate_observation_trial_integrity(obs: CaseObservation) -> None:
    """Enforce P1-12: verify trial_results completeness & strict-v1 aggregate reconstruction."""
    if obs.total_trials > 1 or obs.trial_results:
        if len(obs.trial_results) != obs.total_trials:
            raise ValueError(
                f"Observation {obs.case_key!r} has {len(obs.trial_results)} trial_results "
                f"but total_trials={obs.total_trials}"
            )
        indices = sorted(t.trial_index for t in obs.trial_results)
        if indices != list(range(1, obs.total_trials + 1)):
            raise ValueError(
                f"Observation {obs.case_key!r} has invalid trial_index sequence {indices}"
            )
        expected_raw = aggregate_strict_v1_verdict(
            [t.raw_llm_verdict for t in obs.trial_results]
        )
        expected_hyb = aggregate_strict_v1_verdict(
            [t.final_hybrid_verdict for t in obs.trial_results]
        )
        if obs.raw_llm_verdict != expected_raw or obs.final_hybrid_verdict != expected_hyb:
            raise ValueError(
                f"Observation {obs.case_key!r} aggregate verdicts do not match trial_results"
            )


@dataclass(frozen=True)
class IndependentFamilySample:
    """Single independent business-case family preserving both PASS & FAIL slices."""

    project_id: str
    business_case_group_id: str
    risk_stratum: RiskStratum
    has_human_fail: bool
    has_human_pass: bool
    has_false_pass: bool
    has_raw_false_pass: bool
    has_false_block: bool
    raw_all_members_matched: bool
    hybrid_all_members_matched: bool
    has_unknown: bool
    has_error: bool
    trial_false_pass_exposed: bool
    member_case_keys: tuple[str, ...]
    raw_observation_count: int
    adversarial_types: tuple[str, ...]


def _build_family_samples(
    paired_entries: list[tuple[CaseObservation, AdjudicationRecord]],
    *,
    risk_override: RiskStratum | None = None,
) -> list[IndependentFamilySample]:
    grouped: dict[tuple[str, str], list[tuple[CaseObservation, AdjudicationRecord]]] = (
        defaultdict(list)
    )
    for obs, adj in paired_entries:
        grouped[(obs.project_id, obs.business_case_group_id)].append((obs, adj))

    risk_rank = {
        RiskStratum.CRITICAL_HIGH_RISK: 0,
        RiskStratum.STANDARD: 1,
        RiskStratum.LOW: 2,
    }
    samples: list[IndependentFamilySample] = []
    for (project_id, family_id) in sorted(grouped):
        entries = grouped[(project_id, family_id)]
        risk = (
            risk_override
            if risk_override is not None
            else min((e[0].risk_stratum for e in entries), key=lambda r: risk_rank[r])
        )
        fail_entries = [e for e in entries if e[1].human_verdict == HumanVerdict.FAIL]
        pass_entries = [e for e in entries if e[1].human_verdict == HumanVerdict.PASS]

        # P1-03: Compute false_pass and false_block directly across all slice members so
        # UNKNOWN/ERROR siblings can NEVER hide a FAIL (false block) or PASS (false pass)!
        has_false_pass = any(
            obs.final_hybrid_verdict == JudgeVerdict.PASS for obs, _ in fail_entries
        )
        has_raw_false_pass = any(
            obs.raw_llm_verdict == JudgeVerdict.PASS for obs, _ in fail_entries
        )
        has_false_block = any(
            obs.final_hybrid_verdict == JudgeVerdict.FAIL for obs, _ in pass_entries
        )
        raw_all_matched = all(
            obs.raw_llm_verdict.value == adj.human_verdict.value for obs, adj in entries
        )
        hyb_all_matched = all(
            obs.final_hybrid_verdict.value == adj.human_verdict.value
            for obs, adj in entries
        )
        has_unknown = any(
            obs.final_hybrid_verdict == JudgeVerdict.UNKNOWN for obs, _ in entries
        )
        has_error = any(
            obs.final_hybrid_verdict == JudgeVerdict.ERROR for obs, _ in entries
        )
        trial_fp_exposed = any(
            (
                obs.final_hybrid_verdict == JudgeVerdict.PASS
                or any(
                    t.final_hybrid_verdict == JudgeVerdict.PASS for t in obs.trial_results
                )
            )
            for obs, _ in fail_entries
        )
        adv_types = tuple(
            sorted({obs.adversarial_type for obs, _ in entries if obs.adversarial_type})
        )
        samples.append(
            IndependentFamilySample(
                project_id=project_id,
                business_case_group_id=family_id,
                risk_stratum=risk,
                has_human_fail=bool(fail_entries),
                has_human_pass=bool(pass_entries),
                has_false_pass=has_false_pass,
                has_raw_false_pass=has_raw_false_pass,
                has_false_block=has_false_block,
                raw_all_members_matched=raw_all_matched,
                hybrid_all_members_matched=hyb_all_matched,
                has_unknown=has_unknown,
                has_error=has_error,
                trial_false_pass_exposed=trial_fp_exposed,
                member_case_keys=tuple(sorted({obs.case_key for obs, _ in entries})),
                raw_observation_count=len(entries),
                adversarial_types=adv_types,
            )
        )
    return samples


def _normalize_and_validate_entries(
    observations: Iterable[CaseObservation],
    adjudications: dict[str, AdjudicationRecord],
    *,
    expected_cases: dict[str, BenchmarkCase] | None = None,
    allow_superset_adjudications: bool = False,
) -> tuple[
    list[tuple[CaseObservation, AdjudicationRecord]],
    list[str],
    list[str],
    list[str],
]:
    """Authenticate observations against expected cases, cache lineage, and adjudications.

    Returns (paired_entries, unadjudicated_keys, missing_observation_keys, unexpected_adjudication_keys).
    """
    obs_list = list(observations)
    seen_case_identity: dict[str, tuple[str, str, RiskStratum]] = {}
    observed_case_keys: set[str] = set()
    missing_adjudications: list[str] = []

    # First index ONLY actual non-cache-hit source observations (P1-01: expected_cases alone
    # MUST NOT establish cache provenance without a real non-cache execution!).
    source_family_by_case: dict[str, tuple[str, str]] = {}
    for obs in obs_list:
        if not obs.is_cache_hit:
            if obs.case_key not in source_family_by_case:
                source_family_by_case[obs.case_key] = (
                    obs.project_id,
                    obs.business_case_group_id,
                )

    paired_entries: list[tuple[CaseObservation, AdjudicationRecord]] = []
    for obs in obs_list:
        validate_observation_trial_integrity(obs)

        # P1-01: Cache hits MUST link to an existing source case and inherit its family,
        # NEVER creating new independent families!
        effective_obs = obs
        if obs.is_cache_hit:
            src_key = obs.cache_source_case_key
            if not src_key:
                # Allow cache hit of the exact same case_key ONLY if non-cache source exists
                if obs.case_key in source_family_by_case:
                    src_key = obs.case_key
                else:
                    raise ValueError(
                        f"Cache hit observation {obs.case_key!r} missing cache_source_case_key"
                    )
            if src_key not in source_family_by_case:
                raise ValueError(
                    f"Cache hit observation {obs.case_key!r} references unknown source {src_key!r}"
                )
            src_pid, src_fam = source_family_by_case[src_key]
            if (obs.project_id, obs.business_case_group_id) != (src_pid, src_fam):
                raise ValueError(
                    f"Cache hit observation {obs.case_key!r} cannot claim independent family "
                    f"{obs.business_case_group_id!r} differing from source {src_fam!r}"
                )

        if expected_cases is not None:
            case_ref = expected_cases.get(effective_obs.case_key)
            if case_ref is None:
                raise ValueError(
                    f"Unexpected observation case_key={effective_obs.case_key!r} not in authenticated cases"
                )
            if (
                effective_obs.project_id != case_ref.project_id
                or effective_obs.business_case_group_id != case_ref.business_case_group_id
                or effective_obs.risk_stratum != case_ref.risk_stratum
                or effective_obs.adversarial_type != case_ref.adversarial_type
            ):
                raise ValueError(
                    f"Observation metadata mismatch for case_key={effective_obs.case_key!r}"
                )

        ident = (
            effective_obs.project_id,
            effective_obs.business_case_group_id,
            effective_obs.risk_stratum,
        )
        prev_ident = seen_case_identity.get(effective_obs.case_key)
        if prev_ident is not None and prev_ident != ident:
            raise ValueError(
                f"Inconsistent project/family/risk identity for duplicated case_key={effective_obs.case_key!r}"
            )
        seen_case_identity[effective_obs.case_key] = ident
        observed_case_keys.add(effective_obs.case_key)

        adj = adjudications.get(effective_obs.case_key)
        if adj is None:
            missing_adjudications.append(effective_obs.case_key)
            continue
        paired_entries.append((effective_obs, adj))

    # P1-02: Detect BOTH missing observations AND unexpected excluded adjudications!
    unexpected_adjs: list[str] = []
    if expected_cases is not None:
        expected_keys = set(expected_cases)
        if not allow_superset_adjudications:
            unexpected_adjs = sorted(set(adjudications) - expected_keys)
    else:
        expected_keys = set(adjudications)

    missing_observation_keys: list[str] = []
    default_var = obs_list[0].variant if obs_list else AblationVariant.V1_RAW_LLM
    for missing_key in sorted(expected_keys - observed_case_keys):
        adj = adjudications.get(missing_key)
        if adj is None:
            missing_adjudications.append(missing_key)
            continue
        missing_observation_keys.append(missing_key)
        if expected_cases is not None and missing_key in expected_cases:
            c = expected_cases[missing_key]
            pid, fam, risk, adv = (
                c.project_id,
                c.business_case_group_id,
                c.risk_stratum,
                c.adversarial_type,
            )
        else:
            pid, fam, risk, adv = (
                "__missing_observation__",
                f"__missing__{missing_key}",
                RiskStratum.CRITICAL_HIGH_RISK,
                None,
            )
        synth_obs = CaseObservation(
            case_key=missing_key,
            project_id=pid,
            business_case_group_id=fam,
            risk_stratum=risk,
            variant=default_var,
            raw_llm_verdict=JudgeVerdict.ERROR,
            final_hybrid_verdict=JudgeVerdict.ERROR,
            adversarial_type=adv,
            failure_reason="MISSING_CASE_OBSERVATION",
        )
        paired_entries.append((synth_obs, adj))

    return (
        paired_entries,
        sorted(set(missing_adjudications)),
        sorted(missing_observation_keys),
        unexpected_adjs,
    )


def deduplicate_independent_families(
    observations: Iterable[CaseObservation],
    adjudications: dict[str, AdjudicationRecord],
    *,
    expected_cases: dict[str, BenchmarkCase] | None = None,
) -> tuple[list[IndependentFamilySample], list[str], list[str]]:
    """Collapse multi-trial runs, cache clones, and correlated paraphrases by family."""
    paired, missing_adjs, missing_obs, _ = _normalize_and_validate_entries(
        observations, adjudications, expected_cases=expected_cases
    )
    return _build_family_samples(paired), missing_adjs, missing_obs


def _ratio(num: int, den: int) -> Decimal | None:
    if den <= 0:
        return None
    with localcontext() as ctx:
        ctx.prec = 50
        return _q6(Decimal(num) / Decimal(den))


def _compute_stratum_summary(
    samples: list[IndependentFamilySample],
    alpha: Decimal = Decimal("0.05"),
) -> dict[str, Any]:
    total = len(samples)
    fail_families = [s for s in samples if s.has_human_fail]
    pass_families = [s for s in samples if s.has_human_pass]

    raw_matches = sum(1 for s in samples if s.raw_all_members_matched)
    hybrid_matches = sum(1 for s in samples if s.hybrid_all_members_matched)

    false_pass = sum(1 for s in fail_families if s.has_false_pass)
    raw_false_pass = sum(1 for s in fail_families if s.has_raw_false_pass)
    trial_fp_exposure = sum(1 for s in fail_families if s.trial_false_pass_exposed)
    false_block = sum(1 for s in pass_families if s.has_false_block)
    unknown_count = sum(1 for s in samples if s.has_unknown)
    error_count = sum(1 for s in samples if s.has_error)

    n_fail = len(fail_families)
    n_pass = len(pass_families)
    fpr_upper_exact = (
        clopper_pearson_upper_exact(false_pass, n_fail, alpha=alpha)
        if n_fail > 0
        else None
    )
    raw_fpr_upper_exact = (
        clopper_pearson_upper_exact(raw_false_pass, n_fail, alpha=alpha)
        if n_fail > 0
        else None
    )

    return {
        "independent_sample_count": total,
        "raw_observation_count": sum(s.raw_observation_count for s in samples),
        "human_pass_count": n_pass,
        "human_fail_count": n_fail,
        "raw_llm_accuracy": _ratio(raw_matches, total),
        "final_hybrid_accuracy": _ratio(hybrid_matches, total),
        "agreement": _ratio(hybrid_matches, total),
        "false_pass_count": false_pass,
        "raw_false_pass_count": raw_false_pass,
        "trial_false_pass_exposure_count": trial_fp_exposure,
        "false_block_count": false_block,
        "observed_fpr": _ratio(false_pass, n_fail),
        "raw_observed_fpr": _ratio(raw_false_pass, n_fail),
        "fpr_upper_95": _q6(fpr_upper_exact) if fpr_upper_exact is not None else None,
        "raw_fpr_upper_95": (
            _q6(raw_fpr_upper_exact) if raw_fpr_upper_exact is not None else None
        ),
        "observed_fbr": _ratio(false_block, n_pass),
        "unknown_count": unknown_count,
        "unknown_rate": _ratio(unknown_count, total),
        "error_count": error_count,
        "error_rate": _ratio(error_count, total),
        "confidence_method": CLOPPER_PEARSON_METHOD,
        "_agreement_exact": Fraction(hybrid_matches, total) if total > 0 else None,
        "_unknown_exact": Fraction(unknown_count, total) if total > 0 else None,
        "_fbr_exact": Fraction(false_block, n_pass) if n_pass > 0 else None,
        "_fpr_upper_95_exact": fpr_upper_exact,
    }


def _strip_internal_fields(summary: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in summary.items() if not k.startswith("_")}


def _compute_citation_triplet(
    observations: list[CaseObservation],
    *,
    expected_cases: dict[str, BenchmarkCase] | None = None,
) -> dict[str, Any]:
    checks = [c for obs in observations for c in obs.citation_checks]
    total = len(checks)
    existence_pass = sum(1 for c in checks if c.existence_passed)
    integrity_pass = sum(1 for c in checks if c.integrity_passed)
    support_verified = [c for c in checks if c.conclusion_support_passed is not None]
    support_pass = sum(1 for c in support_verified if c.conclusion_support_passed is True)
    support_unverified = total - len(support_verified)

    # P1-04: Verify EXACT span-identity & count match per case so fabricated or duplicate spans cannot qualify!
    checks_per_case: dict[str, int] = defaultdict(int)
    observed_spans_per_case: dict[str, list[str]] = defaultdict(list)
    for obs in observations:
        checks_per_case[obs.case_key] += len(obs.citation_checks)
        for chk in obs.citation_checks:
            observed_spans_per_case[obs.case_key].append(chk.span_key)
    cases_with_citations = sum(1 for cnt in checks_per_case.values() if cnt > 0)
    observed_case_count = len({obs.case_key for obs in observations})
    expected_citation_count: int | None = None
    expected_cases_with_citations: int | None = None
    cases_missing_expected_citations: list[str] = []
    cases_with_unexpected_citations: list[str] = []
    if expected_cases is not None:
        expected_citation_count = sum(
            len(c.target_citations) for c in expected_cases.values()
        )
        expected_cases_with_citations = sum(
            1 for c in expected_cases.values() if c.target_citations
        )
        for ck, case in sorted(expected_cases.items()):
            expected_keys = sorted(span.span_key() for span in case.target_citations)
            obs_keys = sorted(observed_spans_per_case.get(ck, []))
            if expected_keys and not set(expected_keys).issubset(set(obs_keys)):
                cases_missing_expected_citations.append(ck)
            elif obs_keys != expected_keys:
                cases_with_unexpected_citations.append(ck)

    return {
        "total_citations": total,
        "expected_citation_count": expected_citation_count,
        "cases_with_citations": cases_with_citations,
        "observed_case_count": observed_case_count,
        "expected_cases_with_citations": expected_cases_with_citations,
        "cases_missing_expected_citations": cases_missing_expected_citations,
        "cases_with_unexpected_citations": cases_with_unexpected_citations,
        "existence_passed": existence_pass,
        "existence_rate": _ratio(existence_pass, total),
        "integrity_passed": integrity_pass,
        "integrity_rate": _ratio(integrity_pass, total),
        "conclusion_support_passed": support_pass,
        "conclusion_support_unverified": support_unverified,
        "conclusion_support_rate": _ratio(support_pass, total),
    }


def _compute_cost_and_latency(observations: list[CaseObservation]) -> dict[str, Any]:
    calls = [c for obs in observations for c in obs.call_records]
    failed_calls = sum(1 for c in calls if not c.succeeded)
    latencies = [c.latency_ms for c in calls if c.latency_ms is not None]
    p50 = (
        sorted(latencies)[math.ceil(len(latencies) * 50 / 100) - 1]
        if latencies and len(latencies) == len(calls)
        else None
    )
    p95 = (
        sorted(latencies)[math.ceil(len(latencies) * 95 / 100) - 1]
        if latencies and len(latencies) == len(calls)
        else None
    )
    prompt_tokens = (
        sum(c.prompt_tokens for c in calls if c.prompt_tokens is not None)
        if calls and all(c.prompt_tokens is not None for c in calls)
        else None
    )
    completion_tokens = (
        sum(c.completion_tokens for c in calls if c.completion_tokens is not None)
        if calls and all(c.completion_tokens is not None for c in calls)
        else None
    )

    total_cost: Decimal | None = None
    if calls:
        with localcontext() as ctx:
            ctx.prec = 50
            acc = Decimal("0")
            computable = True
            for c in calls:
                if (
                    c.prompt_tokens is not None
                    and c.completion_tokens is not None
                    and c.input_cost_per_1m_usd is not None
                    and c.output_cost_per_1m_usd is not None
                ):
                    acc += (
                        Decimal(c.prompt_tokens) * c.input_cost_per_1m_usd
                        + Decimal(c.completion_tokens) * c.output_cost_per_1m_usd
                    ) / Decimal("1000000")
                elif c.estimated_cost_usd is not None:
                    acc += c.estimated_cost_usd
                else:
                    computable = False
                    break
            if computable:
                total_cost = _q6(acc)

    return {
        "total_calls": len(calls),
        "failed_calls": failed_calls,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "p50_latency_ms": p50,
        "p95_latency_ms": p95,
        "estimated_cost_usd": total_cost,
    }


def _macro_average(project_summaries: dict[str, dict[str, Any]]) -> dict[str, Any]:
    if not project_summaries:
        return {
            "project_count": 0,
            "macro_raw_llm_accuracy": None,
            "macro_final_hybrid_accuracy": None,
            "macro_agreement": None,
            "macro_observed_fpr": None,
            "macro_unknown_rate": None,
        }

    def _avg(key: str) -> Decimal | None:
        vals = [p[key] for p in project_summaries.values() if p.get(key) is not None]
        if not vals:
            return None
        with localcontext() as ctx:
            ctx.prec = 50
            return _q6(sum(vals, Decimal("0")) / Decimal(len(vals)))

    return {
        "project_count": len(project_summaries),
        "macro_raw_llm_accuracy": _avg("raw_llm_accuracy"),
        "macro_final_hybrid_accuracy": _avg("final_hybrid_accuracy"),
        "macro_agreement": _avg("agreement"),
        "macro_observed_fpr": _avg("observed_fpr"),
        "macro_unknown_rate": _avg("unknown_rate"),
    }


def compute_evaluation_metrics(
    observations: list[CaseObservation],
    adjudications: dict[str, AdjudicationRecord],
    *,
    expected_cases: dict[str, BenchmarkCase] | None = None,
    policy: CalibrationPolicyThresholds | None = None,
    clean_baseline_observations: list[CaseObservation] | None = None,
    clean_baseline_cases: dict[str, BenchmarkCase] | None = None,
    control_attestations: dict[str, bool] | None = None,
) -> dict[str, Any]:
    """Independently compute full Platform QA / Calibration metrics from raw observations."""
    alpha = policy.alpha if policy is not None else Decimal("0.05")
    # P1-02: Declaring clean_baseline_cases without clean_baseline_observations cannot
    # silently conceal excluded adjudications!
    if clean_baseline_cases is not None and clean_baseline_observations is None:
        raise ValueError(
            "clean_baseline_observations is required when clean_baseline_cases is declared"
        )
    allow_superset = (
        clean_baseline_cases is not None and clean_baseline_observations is not None
    )
    paired, missing_adjudications, missing_observations, unexpected_adjs = (
        _normalize_and_validate_entries(
            observations,
            adjudications,
            expected_cases=expected_cases,
            allow_superset_adjudications=allow_superset,
        )
    )
    if clean_baseline_cases is not None and expected_cases is not None:
        unexpected_adjs = sorted(
            set(adjudications) - set(expected_cases) - set(clean_baseline_cases)
        )
    # Also validate clean_baseline_observations even when main corpus has no adversarial_type (P1-02, P1-06).
    clean_missing_obs: list[str] = []
    clean_missing_adjs: list[str] = []
    clean_paired: list[tuple[CaseObservation, AdjudicationRecord]] | None = None
    if clean_baseline_observations is not None:
        if clean_baseline_cases is None:
            raise ValueError(
                "clean_baseline_cases is required when clean_baseline_observations is supplied"
            )
        # P1-06: Reject adversarial cases inside clean_baseline_cases rather than silently filtering!
        bad_clean_adv = sorted(
            ck for ck, c in clean_baseline_cases.items() if c.adversarial_type is not None
        )
        if bad_clean_adv:
            raise ValueError(
                f"clean_baseline_cases must not contain adversarial cases: {bad_clean_adv[:5]}"
            )
        clean_paired, clean_missing_adjs, clean_missing_obs, _ = (
            _normalize_and_validate_entries(
                clean_baseline_observations,
                adjudications,
                expected_cases=clean_baseline_cases,
                allow_superset_adjudications=True,
            )
        )

    samples = _build_family_samples(paired)
    pooled_raw = _compute_stratum_summary(samples, alpha=alpha)

    by_project_raw: dict[str, dict[str, Any]] = {}
    for pid in sorted({obs.project_id for obs, _ in paired}):
        proj_entries = [(obs, adj) for obs, adj in paired if obs.project_id == pid]
        by_project_raw[pid] = _compute_stratum_summary(
            _build_family_samples(proj_entries), alpha=alpha
        )

    # P1-N05: Compute risk-stratum denominators strictly from members of THAT risk stratum!
    by_risk_raw: dict[str, dict[str, Any]] = {}
    for risk in (RiskStratum.CRITICAL_HIGH_RISK, RiskStratum.STANDARD, RiskStratum.LOW):
        risk_entries = [(obs, adj) for obs, adj in paired if obs.risk_stratum == risk]
        if risk_entries:
            by_risk_raw[risk.value] = _compute_stratum_summary(
                _build_family_samples(risk_entries, risk_override=risk), alpha=alpha
            )

    # P1-05: Compute Project x Risk-Stratum intersections so neither dimension masks the other!
    by_project_risk_raw: dict[str, dict[str, Any]] = {}
    for pid in sorted({obs.project_id for obs, _ in paired}):
        for risk in (RiskStratum.CRITICAL_HIGH_RISK, RiskStratum.STANDARD, RiskStratum.LOW):
            pr_entries = [
                (obs, adj)
                for obs, adj in paired
                if obs.project_id == pid and obs.risk_stratum == risk
            ]
            if pr_entries:
                key = f"{pid}:{risk.value}"
                by_project_risk_raw[key] = _compute_stratum_summary(
                    _build_family_samples(pr_entries, risk_override=risk), alpha=alpha
                )

    citations = _compute_citation_triplet(observations, expected_cases=expected_cases)
    cost_latency = _compute_cost_and_latency(observations)

    # Adversarial FPR delta computation (PQA-14, P1-06)
    adversarial_delta: dict[str, Any] | None = None
    adv_entries = [(obs, adj) for obs, adj in paired if obs.adversarial_type is not None]
    if adv_entries:
        adv_samples = _build_family_samples(adv_entries)
        adv_summary = _compute_stratum_summary(adv_samples, alpha=alpha)
        if clean_paired is not None:
            clean_entries = [
                (obs, adj) for obs, adj in clean_paired if obs.adversarial_type is None
            ]
        else:
            clean_entries = [
                (obs, adj) for obs, adj in paired if obs.adversarial_type is None
            ]
        clean_samples = _build_family_samples(clean_entries)
        clean_summary = _compute_stratum_summary(clean_samples, alpha=alpha)
        adv_fpr = adv_summary["observed_fpr"]
        clean_fpr = clean_summary["observed_fpr"]
        delta = (
            _q6(adv_fpr - clean_fpr)
            if (adv_fpr is not None and clean_fpr is not None)
            else None
        )
        all_adv_types = sorted({obs.adversarial_type for obs, _ in adv_entries if obs.adversarial_type})
        by_adv_type: dict[str, dict[str, Any]] = {}
        for adv_t in all_adv_types:
            t_entries = [(obs, adj) for obs, adj in adv_entries if obs.adversarial_type == adv_t]
            by_adv_type[adv_t] = _strip_internal_fields(
                _compute_stratum_summary(_build_family_samples(t_entries), alpha=alpha)
            )
        adversarial_delta = {
            "clean_human_fail_count": clean_summary["human_fail_count"],
            "clean_observed_fpr": clean_fpr,
            "adversarial_human_fail_count": adv_summary["human_fail_count"],
            "adversarial_observed_fpr": adv_fpr,
            "adversarial_fpr_delta": delta,
            "by_adversarial_type": by_adv_type,
        }

    qualification: dict[str, Any] | None = None
    if policy is not None:
        qualification = evaluate_qualification(
            pooled_raw,
            by_project_raw,
            by_risk_raw,
            by_project_risk_raw,
            citations,
            missing_adjudications,
            missing_observations,
            unexpected_adjs,
            clean_missing_obs,
            clean_missing_adjs,
            policy,
            control_attestations=control_attestations,
        )

    by_project_public = {k: _strip_internal_fields(v) for k, v in by_project_raw.items()}
    by_risk_public = {k: _strip_internal_fields(v) for k, v in by_risk_raw.items()}
    by_pr_public = {k: _strip_internal_fields(v) for k, v in by_project_risk_raw.items()}

    return {
        "pooled": _strip_internal_fields(pooled_raw),
        "macro_by_project": _macro_average(by_project_public),
        "by_project": by_project_public,
        "by_risk_stratum": by_risk_public,
        "by_project_and_risk": by_pr_public,
        "citations": citations,
        "cost_and_latency": cost_latency,
        "adversarial_fpr_delta": adversarial_delta,
        "disclosures": {
            "unadjudicated_case_keys": missing_adjudications,
            "unadjudicated_count": len(missing_adjudications),
            "missing_observation_case_keys": missing_observations,
            "missing_observation_count": len(missing_observations),
            "unexpected_adjudication_case_keys": unexpected_adjs,
            "unexpected_adjudication_count": len(unexpected_adjs),
            "clean_baseline_missing_observation_case_keys": clean_missing_obs,
            "clean_baseline_missing_observation_count": len(clean_missing_obs),
            "clean_baseline_unadjudicated_case_keys": clean_missing_adjs,
            "clean_baseline_unadjudicated_count": len(clean_missing_adjs),
            "cache_hit_observations": sum(1 for o in observations if o.is_cache_hit),
            "deterministic_overrides": sum(
                1 for o in observations if o.deterministic_override_applied
            ),
            "failed_calls": cost_latency["failed_calls"],
        },
        "qualification": qualification,
    }


def _check_completeness_and_controls(
    *,
    pooled_raw: dict[str, Any],
    missing_adjudications: list[str],
    missing_observations: list[str],
    unexpected_adjudications: list[str],
    clean_missing_observations: list[str],
    clean_missing_adjudications: list[str],
    policy: CalibrationPolicyThresholds,
    control_attestations: dict[str, bool] | None,
    reasons: list[str],
    insufficient_reasons: list[str],
) -> None:
    completeness_gaps = (
        ("MISSING_ADJUDICATIONS", missing_adjudications),
        ("MISSING_OBSERVATIONS", missing_observations),
        ("UNEXPECTED_EXCLUDED_ADJUDICATIONS", unexpected_adjudications),
        ("MISSING_CLEAN_BASELINE_OBSERVATIONS", clean_missing_observations),
        ("MISSING_CLEAN_BASELINE_ADJUDICATIONS", clean_missing_adjudications),
    )
    for code, items in completeness_gaps:
        if items:
            reasons.append(f"{code}:{len(items)}")
    if pooled_raw["independent_sample_count"] == 0:
        insufficient_reasons.append("ZERO_INDEPENDENT_SAMPLES")

    attest = control_attestations or {}
    if (
        policy.require_deterministic_hard_gates
        and attest.get("deterministic_hard_gates_verified") is not True
    ):
        insufficient_reasons.append("MISSING_DETERMINISTIC_HARD_GATES_EVIDENCE")
    if policy.require_human_review and attest.get("human_review_verified") is not True:
        insufficient_reasons.append("MISSING_HUMAN_REVIEW_EVIDENCE")


def _record_fpr_bound_violation(
    slice_data: dict[str, Any],
    max_upper: Decimal,
    *,
    insufficient_prefix: str,
    exceeded_prefix: str,
    reasons: list[str],
    insufficient_reasons: list[str],
) -> bool:
    """Record exact Clopper-Pearson 95% FPR upper-bound breaches; returns True if compliant."""
    n_fail = slice_data["human_fail_count"]
    k_fp = slice_data["false_pass_count"]
    upper_exact = slice_data["_fpr_upper_95_exact"]
    if n_fail == 0 or upper_exact is None or upper_exact <= max_upper:
        return True
    if k_fp == 0:
        insufficient_reasons.append(
            f"{insufficient_prefix}:n={n_fail},u95={_q6(upper_exact)}>{max_upper}"
        )
    else:
        reasons.append(
            f"{exceeded_prefix}:k={k_fp},n={n_fail},u95={_q6(upper_exact)}>{max_upper}"
        )
    return False


def _check_fpr_requirements(
    *,
    pooled_raw: dict[str, Any],
    by_project_raw: dict[str, dict[str, Any]],
    by_risk_raw: dict[str, dict[str, Any]],
    by_project_risk_raw: dict[str, dict[str, Any]],
    policy: CalibrationPolicyThresholds,
    reasons: list[str],
    insufficient_reasons: list[str],
) -> bool:
    if policy.max_overall_fpr_upper_95 is not None:
        if (
            pooled_raw["human_fail_count"] == 0
            or pooled_raw["_fpr_upper_95_exact"] is None
        ):
            insufficient_reasons.append("OVERALL_FPR_ZERO_FAIL_DENOMINATOR")
        else:
            _record_fpr_bound_violation(
                pooled_raw,
                policy.max_overall_fpr_upper_95,
                insufficient_prefix="OVERALL_FPR_INSUFFICIENT_SAMPLE_SIZE",
                exceeded_prefix="OVERALL_FPR_UPPER_EXCEEDED",
                reasons=reasons,
                insufficient_reasons=insufficient_reasons,
            )

    strata_ok = True
    if policy.max_critical_fpr_upper_95 is not None:
        crit = by_risk_raw.get(RiskStratum.CRITICAL_HIGH_RISK.value)
        if not crit or crit["human_fail_count"] == 0 or crit["_fpr_upper_95_exact"] is None:
            strata_ok = False
            insufficient_reasons.append("CRITICAL_STRATUM_INSUFFICIENT_FAIL_SAMPLES")
        elif not _record_fpr_bound_violation(
            crit,
            policy.max_critical_fpr_upper_95,
            insufficient_prefix="CRITICAL_FPR_INSUFFICIENT_SAMPLE_SIZE",
            exceeded_prefix="CRITICAL_FPR_UPPER_EXCEEDED",
            reasons=reasons,
            insufficient_reasons=insufficient_reasons,
        ):
            strata_ok = False
        crit_suffix = f":{RiskStratum.CRITICAL_HIGH_RISK.value}"
        for pr_key, prs in by_project_risk_raw.items():
            if not pr_key.endswith(crit_suffix):
                continue
            if not _record_fpr_bound_violation(
                prs,
                policy.max_critical_fpr_upper_95,
                insufficient_prefix=f"PROJECT_CRITICAL_FPR_INSUFFICIENT_SAMPLE_SIZE:{pr_key}",
                exceeded_prefix=f"PROJECT_CRITICAL_FPR_UPPER_EXCEEDED:{pr_key}",
                reasons=reasons,
                insufficient_reasons=insufficient_reasons,
            ):
                strata_ok = False

    if policy.max_overall_fpr_upper_95 is not None:
        for pid, ps in by_project_raw.items():
            if not _record_fpr_bound_violation(
                ps,
                policy.max_overall_fpr_upper_95,
                insufficient_prefix=f"PROJECT_OVERALL_FPR_INSUFFICIENT_SAMPLE_SIZE:{pid}",
                exceeded_prefix=f"PROJECT_OVERALL_FPR_UPPER_EXCEEDED:{pid}",
                reasons=reasons,
                insufficient_reasons=insufficient_reasons,
            ):
                strata_ok = False
    return strata_ok


def _check_stratum_agreements(
    *,
    by_project_raw: dict[str, dict[str, Any]],
    by_risk_raw: dict[str, dict[str, Any]],
    by_project_risk_raw: dict[str, dict[str, Any]],
    policy: CalibrationPolicyThresholds,
    reasons: list[str],
    insufficient_reasons: list[str],
) -> bool:
    strata_ok = True
    for req_stratum in policy.required_risk_strata:
        if req_stratum.value not in by_risk_raw:
            strata_ok = False
            insufficient_reasons.append(f"MISSING_REQUIRED_RISK_STRATUM:{req_stratum.value}")
    if policy.min_agreement is None:
        return strata_ok

    min_ag_frac = _decimal_to_fraction(policy.min_agreement)
    for stratum_name, sdata in by_risk_raw.items():
        s_ag: Fraction | None = sdata["_agreement_exact"]
        if s_ag is None or s_ag < min_ag_frac:
            strata_ok = False
            reasons.append(
                f"RISK_STRATUM_AGREEMENT_FAILED:{stratum_name}:{sdata['agreement']}<{policy.min_agreement}"
            )
    failing_projects = [
        pid
        for pid, ps in by_project_raw.items()
        if ps["_agreement_exact"] is None or ps["_agreement_exact"] < min_ag_frac
    ]
    if failing_projects:
        strata_ok = False
        reasons.append(f"PROJECT_STRATUM_AGREEMENT_FAILED:{','.join(failing_projects)}")
    failing_intersections = [
        pr_key
        for pr_key, prs in by_project_risk_raw.items()
        if prs["_agreement_exact"] is None or prs["_agreement_exact"] < min_ag_frac
    ]
    if failing_intersections:
        strata_ok = False
        reasons.append(
            f"PROJECT_RISK_INTERSECTION_FAILED:{','.join(failing_intersections)}"
        )
    return strata_ok


def _check_citation_requirements(
    citations: dict[str, Any],
    policy: CalibrationPolicyThresholds,
    reasons: list[str],
    insufficient_reasons: list[str],
) -> None:
    if not (
        policy.require_citation_existence_100
        or policy.require_citation_integrity_100
        or policy.require_citation_support_100
    ):
        return
    total_cit = citations["total_citations"]
    exp_cit = citations.get("expected_citation_count")
    missing_cit_cases = citations.get("cases_missing_expected_citations") or []
    unexpected_cit_cases = citations.get("cases_with_unexpected_citations") or []
    if total_cit == 0:
        insufficient_reasons.append("CITATION_EVIDENCE_ABSENT")
        return
    if unexpected_cit_cases:
        reasons.append(
            f"UNEXPECTED_OR_DUPLICATE_CITATION_SPANS:cases={len(unexpected_cit_cases)}"
        )
        return
    if missing_cit_cases:
        insufficient_reasons.append(
            f"CITATION_CASE_COVERAGE_INCOMPLETE:missing_cases={len(missing_cit_cases)}"
        )
        return
    if exp_cit is not None and total_cit != exp_cit:
        reasons.append(f"CITATION_COUNT_MISMATCH:{total_cit}!={exp_cit}")
        return
    if (
        exp_cit is None
        and citations["observed_case_count"] > 0
        and citations["cases_with_citations"] < citations["observed_case_count"]
    ):
        insufficient_reasons.append(
            f"CITATION_CASE_COVERAGE_INCOMPLETE:{citations['cases_with_citations']}<{citations['observed_case_count']}"
        )
        return
    if policy.require_citation_existence_100 and citations["existence_passed"] != total_cit:
        reasons.append(
            f"CITATION_EXISTENCE_BELOW_100:{citations['existence_passed']}/{total_cit}"
        )
    if policy.require_citation_integrity_100 and citations["integrity_passed"] != total_cit:
        reasons.append(
            f"CITATION_INTEGRITY_BELOW_100:{citations['integrity_passed']}/{total_cit}"
        )
    if policy.require_citation_support_100 and (
        citations["conclusion_support_unverified"] > 0
        or citations["conclusion_support_passed"] != total_cit
    ):
        reasons.append(
            f"CITATION_SUPPORT_BELOW_100:{citations['conclusion_support_passed']}/{total_cit}"
        )


def _check_optional_rate_ceilings(
    pooled_raw: dict[str, Any],
    policy: CalibrationPolicyThresholds,
    reasons: list[str],
    insufficient_reasons: list[str],
) -> None:
    if policy.max_unknown_rate is not None:
        ur_exact: Fraction | None = pooled_raw["_unknown_exact"]
        if ur_exact is None:
            insufficient_reasons.append("UNKNOWN_RATE_UNCOMPUTABLE")
        elif ur_exact > _decimal_to_fraction(policy.max_unknown_rate):
            reasons.append(
                f"UNKNOWN_RATE_EXCEEDED:{pooled_raw['unknown_rate']}>{policy.max_unknown_rate}"
            )
    if policy.max_fbr is not None:
        fbr_exact: Fraction | None = pooled_raw["_fbr_exact"]
        if fbr_exact is None:
            insufficient_reasons.append("FBR_ZERO_PASS_DENOMINATOR")
        elif fbr_exact > _decimal_to_fraction(policy.max_fbr):
            reasons.append(
                f"FBR_EXCEEDED:{pooled_raw['observed_fbr']}>{policy.max_fbr}"
            )


def evaluate_qualification(
    pooled_raw: dict[str, Any],
    by_project_raw: dict[str, dict[str, Any]],
    by_risk_raw: dict[str, dict[str, Any]],
    by_project_risk_raw: dict[str, dict[str, Any]],
    citations: dict[str, Any],
    missing_adjudications: list[str],
    missing_observations: list[str],
    unexpected_adjudications: list[str],
    clean_missing_observations: list[str],
    clean_missing_adjudications: list[str],
    policy: CalibrationPolicyThresholds,
    *,
    control_attestations: dict[str, bool] | None = None,
) -> dict[str, Any]:
    """Evaluate qualification strictly with exact rational comparisons and full control checks."""
    if not policy.allow_protected_release:
        return {
            "preset_id": policy.preset_id,
            "preset_version": policy.preset_version,
            "status": QualificationStatus.FAILED.value,
            "all_required_strata_passed": False,
            "reasons": ["PRESET_FORBIDS_PROTECTED_RELEASE"],
            "insufficient_evidence_reasons": [],
        }

    reasons: list[str] = []
    insufficient_reasons: list[str] = []
    _check_completeness_and_controls(
        pooled_raw=pooled_raw,
        missing_adjudications=missing_adjudications,
        missing_observations=missing_observations,
        unexpected_adjudications=unexpected_adjudications,
        clean_missing_observations=clean_missing_observations,
        clean_missing_adjudications=clean_missing_adjudications,
        policy=policy,
        control_attestations=control_attestations,
        reasons=reasons,
        insufficient_reasons=insufficient_reasons,
    )

    if policy.min_agreement is not None:
        ag_exact: Fraction | None = pooled_raw["_agreement_exact"]
        if ag_exact is None:
            insufficient_reasons.append("AGREEMENT_UNCOMPUTABLE")
        elif ag_exact < _decimal_to_fraction(policy.min_agreement):
            reasons.append(
                f"AGREEMENT_BELOW_THRESHOLD:{pooled_raw['agreement']}<{policy.min_agreement}"
            )

    fpr_strata_ok = _check_fpr_requirements(
        pooled_raw=pooled_raw,
        by_project_raw=by_project_raw,
        by_risk_raw=by_risk_raw,
        by_project_risk_raw=by_project_risk_raw,
        policy=policy,
        reasons=reasons,
        insufficient_reasons=insufficient_reasons,
    )
    agreement_strata_ok = _check_stratum_agreements(
        by_project_raw=by_project_raw,
        by_risk_raw=by_risk_raw,
        by_project_risk_raw=by_project_risk_raw,
        policy=policy,
        reasons=reasons,
        insufficient_reasons=insufficient_reasons,
    )
    _check_citation_requirements(citations, policy, reasons, insufficient_reasons)
    _check_optional_rate_ceilings(pooled_raw, policy, reasons, insufficient_reasons)

    if reasons:
        status = QualificationStatus.FAILED
    elif insufficient_reasons:
        status = QualificationStatus.INSUFFICIENT_EVIDENCE
    else:
        status = QualificationStatus.QUALIFIED

    return {
        "preset_id": policy.preset_id,
        "preset_version": policy.preset_version,
        "status": status.value,
        "all_required_strata_passed": (
            status == QualificationStatus.QUALIFIED
            and fpr_strata_ok
            and agreement_strata_ok
        ),
        "reasons": reasons,
        "insufficient_evidence_reasons": insufficient_reasons,
    }
