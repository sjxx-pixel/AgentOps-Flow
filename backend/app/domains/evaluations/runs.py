"""Evaluation run persistence, unified report ingestion, metric derivation, and cache materialization.

Authoritative owner inside the `evaluations` domain for:
- Unified report ingestion across manual, scheduled self-reported, and Wire v2 attested sources.
- Metric/status derivation, citation aggregation, resource recomputation, and evidence digests.
- `EvalRun`, `EvalCaseResult`, and `EvalCallRecord` write invariants.
"""

from dataclasses import asdict, dataclass, is_dataclass
from decimal import Decimal, ROUND_HALF_EVEN, localcontext
import hashlib
from io import BytesIO
import json
from typing import Any
from fastapi.encoders import jsonable_encoder
from sqlalchemy import func, or_
from app.core.db import scoped
from app.core.errors import ServiceError
from app.schemas.evaluations import EvalCaseResultView, EvalRunView
from .dispatch import (bound_version, cache_key, evaluation_plan, execution_digest, needs_measurements,
                       profiles_for, source_query, FULL_SHA)
from app.adapters.eval import EgressDenied, UnifiedJsonEvalAdapter, decode as decode_envelope
from app.adapters.protocols import EvalBinding
from app.core.attestation import AttestationError, compute_judge_config_fingerprint
from app.core.statistics import nearest_rank_percentile
from app.core.idempotency import Acceptance, IdempotencyService
from app.core.eval_policy import UnknownModelProfile, evaluation_options, resolve_profiles
from app.domains.audit import append
from app.domains.projects import require_operator
from app.models import (
    Artifact,
    EvalCallRecord,
    EvalCase,
    EvalCaseResult,
    EvalRun,
    PipelineBlueprint,
    PipelineRun,
    QualityGatePolicy,
)
from app.models.base import utcnow
from .citations import summarize_run_citations, verify_citation_triplet
from .datasets import (case_doc, case_rows, conflict, dataset, digest, export, invalid, one,
                       page_rows, publish, record)
from .executions import (
    ACTIVE_PIPELINE_STATES,
    assert_execution_active,
    authoritative_stage_config,
    load_execution,
    verify_and_consume_execution,
)
from .metric_registry import (
    BACKEND_DERIVED_ONLY_METRICS,
    METRIC_REGISTRY_VERSION,
    applicable_case_results,
    derive_case_status,
    policy_requires_judge_calibration,
    recompute_run_resources,
    resolve_metric_definition,
)


def load_run(db, ctx, identifier: str) -> PipelineRun:
    return one(db, scoped(ctx, PipelineRun).where(PipelineRun.id == identifier))


def load_eval(db, ctx, identifier):
    return one(db, scoped(ctx, EvalRun).where(EvalRun.id == identifier))


def bind_judge_calibration(db, ctx, eval_run: EvalRun, calibration_id: str) -> None:
    """Authoritative evaluations-domain write binding a verified JudgeCalibration to an EvalRun."""
    if eval_run.workspace_id != ctx.workspace_id:
        raise invalid("EvalRun workspace mismatch")
    eval_run.judge_calibration_id = calibration_id
    db.flush()


def serialize_eval_run(row: EvalRun, plan: dict | None) -> EvalRunView:
    view = EvalRunView.model_validate(row)
    decision = (plan or {}).get("cache_decision")
    if row.cache_source_eval_run_id:
        view.cache_status = "HIT"
    elif decision in ("MISS", "BYPASS", "DISABLED"):
        view.cache_status = decision
    return view


def clean(value, redactor):
    if isinstance(value, str):
        return redactor.redact(value)
    if isinstance(value, list):
        return [clean(item, redactor) for item in value]
    if isinstance(value, dict):
        return {redactor.redact(k): clean(v, redactor) for k,v in value.items()}
    return value


def applicable_results(key, results, members, *, strict_protected: bool = False):
    return applicable_case_results(
        key, results, members, strict_protected=strict_protected
    )


def _six(value):
    return str(value.quantize(Decimal(".000001"), rounding=ROUND_HALF_EVEN))


def _stats(scores, divisor=1):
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
            count=count, mean=_six(total / (count * divisor)),
            min=_six(min(values) / divisor), max=_six(max(values) / divisor),
            stddev=_six(variance.sqrt() / (count * divisor)),
        )


def _complete_sum(scores):
    if not scores or None in scores:
        return None
    return sum(map(Decimal, scores), Decimal(0))


def _valid_hex64(value) -> str | None:
    if isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value):
        return value
    return None


_JUDGE_SEVERITY = {"ERROR": 0, "FAIL": 1, "UNKNOWN": 2, "PASS": 3}
_DERIVED_SEVERITY = {"ERROR": 0, "FAIL": 1, "UNKNOWN": 2, "SKIPPED": 3, "PASS": 4}


def _authorized_sources_for_case(
    raw_sources: Any,
    member: Any | None,
    obs_contexts: set[str],
    *,
    strict_protected: bool,
) -> dict[str, str]:
    if not isinstance(raw_sources, dict):
        return {}
    cleaned = {
        k: v for k, v in raw_sources.items() if isinstance(k, str) and isinstance(v, str)
    }
    if not strict_protected:
        return cleaned
    raw_expected = getattr(member, "expected_contexts_json", None) if member is not None else None
    expected = raw_expected if isinstance(raw_expected, list) else []
    trusted_texts = {x for x in expected if isinstance(x, str) and x.strip()} | {
        x for x in obs_contexts if isinstance(x, str) and x.strip()
    }
    raw_input = getattr(member, "input_json", None) if member is not None else None
    input_payload = raw_input if isinstance(raw_input, dict) else {}
    raw_trusted_map = input_payload.get("authorized_sources")
    trusted_map = (
        {
            k: v
            for k, v in raw_trusted_map.items()
            if isinstance(k, str) and isinstance(v, str) and v.strip()
        }
        if isinstance(raw_trusted_map, dict)
        else {}
    )
    if not trusted_texts and not trusted_map:
        return {}
    # P2R-04: Require exact source body match against server-owned dataset/input
    # authorized sources or attested independent observation contexts (never ID-only).
    return {
        k: v
        for k, v in cleaned.items()
        if v.strip() and (v in trusted_texts or trusted_map.get(k) == v)
    }


def _evaluate_judge_and_citations(
    judge_v2: Any,
    raw_sources: Any,
    member: Any | None,
    obs_contexts: set[str],
    *,
    strict_protected: bool,
    run_has_citations: bool,
) -> tuple[str | None, dict | None]:
    raw_expected = getattr(member, "expected_contexts_json", None) if member is not None else None
    has_contexts = bool(
        (isinstance(raw_expected, list) and len(raw_expected) > 0)
        or bool(obs_contexts)
    )
    if not isinstance(judge_v2, dict):
        if run_has_citations and strict_protected and has_contexts:
            return None, verify_citation_triplet(
                claims=[], authorized_sources={}, require_citations=True
            )
        return None, None
    v = judge_v2.get("verdict")
    verdict = v if v in ("PASS", "FAIL", "UNKNOWN", "ERROR") else "ERROR"
    claims = judge_v2.get("claims")
    has_claims = isinstance(claims, list) and len(claims) > 0
    has_sources = isinstance(raw_sources, dict) and len(raw_sources) > 0
    should_verify = has_claims or (
        run_has_citations and (has_contexts or has_sources)
    )
    if not should_verify:
        return verdict, None
    verified_sources = _authorized_sources_for_case(
        raw_sources, member, obs_contexts, strict_protected=strict_protected
    )
    citation_report = verify_citation_triplet(
        claims=claims if isinstance(claims, list) else [],
        authorized_sources=verified_sources,
        require_citations=True,
    )
    return verdict, citation_report


def _merge_trial_citations(reports: list[dict]) -> dict | None:
    if not reports:
        return None
    if len(reports) == 1:
        return reports[0]
    checks = [c for r in reports for c in (r.get("checks") or ())]
    reasons = [reason for r in reports for reason in (r.get("failure_reasons") or ())]
    total = 0
    zero_cit_failures = 0
    for r in reports:
        cnt = int(r.get("total_citations") or 0)
        if cnt > 0:
            total += cnt
        elif r.get("all_passed") is False:
            total += 1
            zero_cit_failures += 1
    if total == 0:
        all_passed = all(r.get("all_passed") is True for r in reports)
        return {
            "existence_passed": all_passed,
            "integrity_passed": all_passed,
            "support_passed": all_passed,
            "support_status": "SUPPORTED" if all_passed else "CONTRADICTED",
            "unverified_support_count": 0,
            "all_passed": all_passed,
            "total_citations": 0,
            "existence_rate": "0.000000" if not all_passed else None,
            "integrity_rate": "0.000000" if not all_passed else None,
            "support_rate": "0.000000" if not all_passed else None,
            "checks": [],
            "failure_reasons": reasons,
        }
    ex_ok = sum(1 for c in checks if c.get("existence_passed"))
    int_ok = sum(1 for c in checks if c.get("integrity_passed"))
    sup_ok = sum(1 for c in checks if c.get("support_passed") is True)
    sup_failed = zero_cit_failures + sum(
        1 for c in checks if c.get("support_passed") is False
    )
    sup_unverified = sum(
        1
        for c in checks
        if c.get("support_passed") is None
        and c.get("existence_passed")
        and c.get("integrity_passed")
    )
    denom = max(total, len(checks))
    # P2R-16: Compute each citation dimension independently before deriving all_passed.
    existence_passed = ex_ok == denom
    integrity_passed = int_ok == denom
    if not existence_passed or not integrity_passed or sup_failed > 0:
        support_passed: bool | None = False
        support_status = "CONTRADICTED"
    elif sup_unverified > 0:
        support_passed = None
        support_status = "UNVERIFIED"
    else:
        support_passed = sup_ok == denom
        support_status = "SUPPORTED" if support_passed else "CONTRADICTED"
    return {
        "existence_passed": existence_passed,
        "integrity_passed": integrity_passed,
        "support_passed": support_passed,
        "support_status": support_status,
        "unverified_support_count": sup_unverified,
        "all_passed": existence_passed and integrity_passed and support_passed is True,
        "total_citations": denom,
        "existence_rate": _six(Decimal(ex_ok) / Decimal(denom)),
        "integrity_rate": _six(Decimal(int_ok) / Decimal(denom)),
        "support_rate": _six(Decimal(sup_ok) / Decimal(denom)),
        "checks": checks,
        "failure_reasons": reasons,
    }


def _derive_case_evidence(
    result: dict,
    *,
    member: Any | None = None,
    obs_contexts: set[str] | None = None,
    strict_protected: bool = False,
    run_has_citations: bool = False,
    custom_defs: dict | None = None,
) -> tuple[str | None, dict | None]:
    # Strip backend-derived-only citation metrics from worker scores (F08).
    scores = result.get("metric_scores_json")
    if isinstance(scores, dict):
        for reserved in BACKEND_DERIVED_ONLY_METRICS:
            scores.pop(reserved, None)

    evidence = result.get("evidence_json")
    evidence = evidence if isinstance(evidence, dict) else {}
    ctx_set = obs_contexts or set()
    reported = result.get("status")
    samples = evidence.get("aof_trials")
    if isinstance(samples, list) and len(samples) >= 1:
        verdicts: list[str] = []
        trial_cits: list[dict] = []
        trial_derived: list[str] = []
        trial_reasons: list[str] = []
        any_trial_judge = any(isinstance(s.get("judge_v2"), dict) for s in samples if isinstance(s, dict))
        fallback_jv2 = None if any_trial_judge else evidence.get("aof_judge_v2")
        fallback_src = evidence.get("aof_authorized_sources")
        for sample in samples:
            if not isinstance(sample, dict):
                continue
            s_scores = sample.get("metric_scores_json")
            if isinstance(s_scores, dict):
                for reserved in BACKEND_DERIVED_ONLY_METRICS:
                    s_scores.pop(reserved, None)
            jv2 = sample.get("judge_v2") if any_trial_judge else fallback_jv2
            srcs = sample.get("authorized_sources") if "authorized_sources" in sample else fallback_src
            t_verdict, t_cit = _evaluate_judge_and_citations(
                jv2,
                srcs,
                member,
                ctx_set,
                strict_protected=strict_protected,
                run_has_citations=run_has_citations,
            )
            if t_verdict is not None:
                verdicts.append(t_verdict)
            if t_cit is not None:
                trial_cits.append(t_cit)
            t_derived, t_reasons = derive_case_status(
                reported_status=sample.get("status", "ERROR"),
                metric_scores=s_scores or {},
                judge_assessment_status=t_verdict,
                citation_verification=t_cit,
                custom_definitions=custom_defs,
                member=member,
                strict_protected=strict_protected,
            )
            sample["judge_assessment_status"] = t_verdict
            sample["derived_status"] = t_derived
            trial_derived.append(t_derived)
            trial_reasons.extend(t_reasons)
        top_jv2 = evidence.get("aof_judge_v2")
        if isinstance(top_jv2, dict):
            top_v = top_jv2.get("verdict")
            verdicts.append(
                top_v if top_v in ("PASS", "FAIL", "UNKNOWN", "ERROR") else "ERROR"
            )
        raw_judge_verdict = (
            min(verdicts, key=lambda v: _JUDGE_SEVERITY.get(v, 0)) if verdicts else None
        )
        citation_report = _merge_trial_citations(trial_cits)
        if reported is None:
            return raw_judge_verdict, citation_report
        if raw_judge_verdict == "ERROR":
            trial_derived.append("ERROR")
            trial_reasons.append("JUDGE_ASSESSMENT_ERROR")
        elif raw_judge_verdict == "FAIL":
            trial_derived.append("FAIL")
        elif raw_judge_verdict == "UNKNOWN":
            trial_derived.append("UNKNOWN")
        derived = (
            min(trial_derived, key=lambda s: _DERIVED_SEVERITY.get(s, 0))
            if trial_derived
            else "ERROR"
        )
        result["judge_assessment_status"] = raw_judge_verdict
        result["citation_verification_json"] = citation_report
        result["derived_status"] = derived
        if trial_reasons and derived != reported:
            updated = dict(evidence)
            updated["aof_derived_reasons"] = sorted(set(trial_reasons))
            result["evidence_json"] = updated
        return raw_judge_verdict, citation_report

    raw_judge_verdict, citation_report = _evaluate_judge_and_citations(
        evidence.get("aof_judge_v2"),
        evidence.get("aof_authorized_sources"),
        member,
        ctx_set,
        strict_protected=strict_protected,
        run_has_citations=run_has_citations,
    )
    if reported is None:
        return raw_judge_verdict, citation_report
    derived, reasons = derive_case_status(
        reported_status=reported,
        metric_scores=result.get("metric_scores_json") or {},
        judge_assessment_status=raw_judge_verdict,
        citation_verification=citation_report,
        custom_definitions=custom_defs,
        member=member,
        strict_protected=strict_protected,
    )
    result["judge_assessment_status"] = raw_judge_verdict
    result["citation_verification_json"] = citation_report
    result["derived_status"] = derived
    if reasons and derived != reported:
        updated = dict(evidence)
        updated["aof_derived_reasons"] = reasons
        result["evidence_json"] = updated
    return raw_judge_verdict, citation_report


def _run_has_citation_claims(results: list[dict]) -> bool:
    for result in results:
        ev = result.get("evidence_json")
        if not isinstance(ev, dict):
            continue
        jv2 = ev.get("aof_judge_v2")
        if isinstance(jv2, dict) and isinstance(jv2.get("claims"), list) and jv2["claims"]:
            return True
        if isinstance(ev.get("aof_authorized_sources"), dict) and ev["aof_authorized_sources"]:
            return True
        for sample in ev.get("aof_trials") or ():
            if isinstance(sample, dict):
                sj = sample.get("judge_v2")
                if isinstance(sj, dict) and isinstance(sj.get("claims"), list) and sj["claims"]:
                    return True
    return False


def _obs_contexts_by_case(observations) -> dict[str, set[str]]:
    by_case: dict[str, set[str]] = {}
    for obs in observations or ():
        ctxs = getattr(obs, "retrieved_contexts", None)
        if ctxs:
            by_case.setdefault(obs.case_key, set()).update(
                c for c in ctxs if isinstance(c, str)
            )
    return by_case


def _aggregate_case_trials(results: list[dict], total: int) -> None:
    if total <= 1:
        return
    for result in results:
        samples = result["evidence_json"]["aof_trials"]
        names = set(result["metric_scores_json"])
        for sample in samples:
            names.update(sample["metric_scores_json"])
        stats = {
            key: _stats(s["metric_scores_json"].get(key) for s in samples)
            for key in sorted(names)
            if key not in BACKEND_DERIVED_ONLY_METRICS
        }
        result["trial_stats_json"] = dict(total_trials=total, metrics=stats)
        result["metric_scores_json"] = {key: stat["mean"] for key, stat in stats.items()}


def _invalidate_judge_metrics_on_error(metrics: dict, results: list[dict]) -> None:
    """Mark Judge-dependent metrics unavailable when any Judge assessment errored (F09)."""
    if not any(r.get("judge_assessment_status") == "ERROR" for r in results):
        return
    for name in list(metrics):
        defn = resolve_metric_definition(name)
        if defn is not None and defn.requires_judge_calibration:
            metrics[name] = None


def _required_call_pairs(
    data: dict, results: list[dict], observations, call_records
) -> tuple[set[tuple[str, int]] | None, set[tuple[str, int]] | None]:
    """Compute required (case_key, trial_index) coverage sets for TARGET and JUDGE calls (P2R-06)."""
    obs_pairs = {
        (obs.case_key, int(getattr(obs, "trial_index", 1)))
        for obs in (observations or ())
        if getattr(obs, "case_key", None)
    }
    if not obs_pairs:
        return None, None
    mcfg = data.get("model_config_json")
    mcfg = mcfg if isinstance(mcfg, dict) else {}
    live_mode = mcfg.get("mode") == "live"
    has_target_call = any(
        (c.get("call_role") if isinstance(c, dict) else getattr(c, "call_role", None)) == "TARGET"
        for c in (call_records or ())
    )
    require_target = (
        obs_pairs
        if (live_mode and ("target" in mcfg or bool(mcfg.get("target_profile_id"))))
        or has_target_call
        else None
    )
    judge_pairs: set[tuple[str, int]] = set()
    if live_mode and ("judge" in mcfg or bool(mcfg.get("judge_profile_id"))):
        judge_pairs.update(obs_pairs)
    for res in results:
        ck = res.get("case_key")
        if not ck:
            continue
        ev = res.get("evidence_json")
        ev = ev if isinstance(ev, dict) else {}
        trials = ev.get("aof_trials")
        if isinstance(trials, list) and trials:
            for sample in trials:
                if isinstance(sample, dict) and isinstance(sample.get("judge_v2"), dict):
                    judge_pairs.add((ck, int(sample.get("trial_index") or 1)))
        elif isinstance(ev.get("aof_judge_v2"), dict):
            judge_pairs.add((ck, 1))
    return require_target, (judge_pairs or None)


def _recompute_strict_resources(
    data: dict, results: list[dict], call_records, observations, *, strict_protected: bool
) -> None:
    """Recompute resource totals; always clear worker self-reports and check call coverage on strict runs (F10, P2R-06)."""
    if strict_protected:
        for field in (
            "p50_latency_ms",
            "p95_latency_ms",
            "prompt_tokens",
            "completion_tokens",
            "estimated_cost_usd",
        ):
            data[field] = None
    if call_records or (strict_protected and observations):
        req_target, req_judge = (
            _required_call_pairs(data, results, observations, call_records)
            if strict_protected
            else (None, None)
        )
        recomputed = recompute_run_resources(
            [asdict(c) if not isinstance(c, dict) else c for c in call_records],
            observations,
            required_target_pairs=req_target,
            required_judge_pairs=req_judge,
        )
        for field_name, val in recomputed.items():
            data[field_name] = val
    elif observations:
        _recompute_observed_latencies(data, observations)


def aggregate(
    data,
    results,
    members,
    version,
    *,
    strict_protected: bool = False,
    call_records=(),
    observations=(),
):
    total = data["total_trials"]
    metrics = {
        k: v
        for k, v in (data["metrics_json"] or {}).items()
        if k not in BACKEND_DERIVED_ONLY_METRICS
    }
    data["metric_registry_version"] = METRIC_REGISTRY_VERSION
    env_fp = data.get("env_fingerprint_json")
    if isinstance(env_fp, dict):
        data["sut_artifact_sha256"] = _valid_hex64(env_fp.get("sut_artifact_sha256"))
        raw_jfp = env_fp.get("judge_fingerprint_sha256")
        jfp = _valid_hex64(raw_jfp)
        if raw_jfp is not None and jfp is None:
            raise ValueError("Invalid judge_fingerprint_sha256")
        if env_fp.get("aof_judge_config") is not None:
            computed_jfp = compute_judge_config_fingerprint(env_fp["aof_judge_config"])
            if jfp is not None and jfp != computed_jfp:
                raise ValueError("judge_fingerprint_sha256 mismatches aof_judge_config")
            jfp = computed_jfp
        data["judge_fingerprint_sha256"] = jfp
    else:
        data.setdefault("sut_artifact_sha256", None)
        data.setdefault("judge_fingerprint_sha256", None)

    _aggregate_case_trials(results, total)
    # P0-03: Only treat observation retrieved_contexts as authorized citation source bodies when
    # independently observed at the trusted recording boundary (fail closed if False or omitted).
    contexts_independently_observed = (
        isinstance(env_fp, dict) and env_fp.get("contexts_independently_observed") is True
    )
    obs_ctx_map = (
        _obs_contexts_by_case(observations)
        if (not strict_protected or contexts_independently_observed)
        else {}
    )
    run_has_citations = _run_has_citation_claims(results)

    raw_judge_cases = 0
    raw_judge_passes = 0
    hybrid_passes = 0
    citation_reports = []
    for result in results:
        member = members.get(result.get("case_key"))
        raw_judge_verdict, citation_report = _derive_case_evidence(
            result,
            member=member,
            obs_contexts=obs_ctx_map.get(result.get("case_key", ""), set()),
            strict_protected=strict_protected,
            run_has_citations=run_has_citations,
        )
        if citation_report is not None:
            citation_reports.append(citation_report)
        if raw_judge_verdict is not None:
            raw_judge_cases += 1
            if raw_judge_verdict == "PASS":
                raw_judge_passes += 1
            if result.get("derived_status") == "PASS":
                hybrid_passes += 1

    # A run sample is a dataset mean for one trial, not a pooled case score.
    run_stats = {}
    for key in list(metrics):
        applicable = applicable_results(
            key, results, members, strict_protected=strict_protected
        )
        if total > 1:
            values = [
                _complete_sum([c["evidence_json"]["aof_trials"][index]["metric_scores_json"].get(key)
                       for c in applicable])
                for index in range(total)
            ]
            run_stats[key] = _stats(values, len(applicable))
            metrics[key] = run_stats[key]["mean"] if None not in values else None
        else:
            value = _complete_sum([c["metric_scores_json"].get(key) for c in applicable])
            metrics[key] = _six(value / len(applicable)) if value is not None else None

    _invalidate_judge_metrics_on_error(metrics, results)

    citation_summary = summarize_run_citations(citation_reports)
    data["citation_summary_json"] = citation_summary
    if citation_summary is not None:
        for rate_key in (
            "CitationExistenceRate",
            "CitationIntegrityRate",
            "CitationSupportRate",
        ):
            metrics[rate_key] = citation_summary[rate_key]

    if raw_judge_cases > 0:
        data["raw_llm_metrics_json"] = {
            "evaluated_cases": raw_judge_cases,
            "raw_llm_pass_rate": _six(Decimal(raw_judge_passes) / Decimal(raw_judge_cases)),
            "hybrid_pass_rate": _six(Decimal(hybrid_passes) / Decimal(raw_judge_cases)),
        }
    else:
        data["raw_llm_metrics_json"] = None

    critical = [c for c in results if members[c["case_key"]].is_critical]
    count = version.critical_case_count
    passed = sum(c.get("derived_status") == "PASS" for c in critical)
    metrics["CriticalCasePassRate"] = _six(Decimal(passed) / count) if count else None
    if total > 1:
        def _trial_derived_pass(case_row: dict, idx: int) -> bool:
            sample = case_row["evidence_json"]["aof_trials"][idx]
            return sample.get("derived_status") == "PASS"

        run_stats["CriticalCasePassRate"] = _stats(
            (sum(_trial_derived_pass(c, i) for c in critical)
             for i in range(total)), count
        )
        data["trial_stats_json"] = dict(total_trials=total, metrics=run_stats)
    data["metrics_json"] = metrics

    _recompute_strict_resources(
        data, results, call_records, observations, strict_protected=strict_protected
    )


# Only these immutable, redacted fields can be reused. Review state, artifacts,
# and resource consumption belong to the original Pipeline Run.
RUN_FIELDS = ("prompt_version", "evaluator_type", "evaluator_version", "eval_config_hash",
              "model_config_json", "env_fingerprint_json", "trial_index", "total_trials",
              "metrics_json", "trial_stats_json", "status", "failure_reason",
              "metric_registry_version", "sut_artifact_sha256", "judge_fingerprint_sha256",
              "raw_llm_metrics_json", "citation_summary_json")
CASE_FIELDS = ("case_id", "input_hash", "status", "derived_status", "metric_scores_json",
               "actual_tools_json", "failure_reason", "evidence_json", "trial_stats_json",
               "citation_verification_json", "judge_assessment_status")
_EVIDENCE_CASE_FIELDS = (*CASE_FIELDS, "raw_evidence_artifact_id")
_CALL_RECORD_DIGEST_FIELDS = (
    "case_result_id",
    "trial_index",
    "call_role",
    "sequence_no",
    "model_profile_id",
    "model_name",
    "resolved_model_revision",
    "protocol",
    "status",
    "latency_ms",
    "prompt_tokens",
    "completion_tokens",
    "cost_usd",
    "request_sha256",
    "response_sha256",
    "error_code",
)


def _project(row, fields):
    return {
        field: (
            _six(val) if isinstance((val := getattr(row, field)), Decimal) else val
        )
        for field in fields
    }


project_fields = _project


def evidence_digest(row, cases, call_records=()):
    return digest(
        dict(
            version=2,
            eval_run_id=row.id,
            pipeline_run_id=row.pipeline_run_id,
            report_sha256=row.report_sha256,
            cache_key=row.cache_key_sha256,
            origin=row.origin,
            trust_level=row.trust_level,
            integrity_status=row.integrity_status,
            wire_version=getattr(row, "wire_version", 1),
            execution_id=getattr(row, "execution_id", None),
            authoritative_config_sha256=getattr(row, "authoritative_config_sha256", None),
            evidence_manifest_sha256=getattr(row, "evidence_manifest_sha256", None),
            run=_project(row, RUN_FIELDS),
            cases=[
                _project(c, _EVIDENCE_CASE_FIELDS)
                for c in sorted(cases, key=lambda c: c.case_id)
            ],
            call_records=[
                _project(r, _CALL_RECORD_DIGEST_FIELDS)
                for r in sorted(
                    call_records or (),
                    key=lambda r: (r.trial_index, r.sequence_no, r.id),
                )
            ],
        )
    )


def _verify_profiles(stage, reported, profiles, allowed, pinned, *, require_explicit: bool = False):
    expected = stage.get("model_config_json") or {}
    live = expected.get("mode") == "live"
    if live and reported.get("mode") != "live":
        raise ValueError("Scheduled live evaluation reported offline mode")
    selected = resolve_profiles(expected, profiles, allowed)
    reported_selected = (
        resolve_profiles(reported, profiles, allowed) if require_explicit else None
    )
    if not live:
        if require_explicit and (
            reported.get("mode") == "live"
            or bool(selected)
            or bool(reported_selected)
            or any(r in reported for r in ("target", "judge"))
        ):
            raise ValueError("Deterministic evaluation cannot bind live model configuration")
        return
    if require_explicit:
        if not selected:
            raise ValueError("Live evaluation requires at least one resolved model profile")
        if reported_selected != selected:
            raise ValueError("Scheduled live model role set mismatch")
        reported_roles = {r for r in ("target", "judge") if r in reported}
        if reported_roles != set(selected.keys()):
            raise ValueError("Scheduled live model role set mismatch")
    for role, profile in selected.items():
        identity = reported.get(role)
        if require_explicit:
            if (
                not isinstance(identity, dict)
                or identity.get("model") != profile.model
                or identity.get("profile_id") != profile.id
            ):
                raise ValueError("Scheduled live model identity missing or mismatched")
        identity = identity if isinstance(identity, dict) else None
        if (
            identity is None
            or (pinned and pinned.get("profile_ids", {}).get(role, profile.id) != profile.id)
            or (pinned and "model_sha256" in pinned and pinned["model_sha256"].get(role) != digest(profile.model))
            or identity.get("model", profile.model) != profile.model
            or identity.get("profile_id", profile.id) != profile.id
            or reported.get(f"{role}_profile_id", profile.id) != profile.id
        ):
            raise ValueError("Scheduled model identity mismatch")


def _clear_provenance(data: dict, default_origin: str, reasons: list[str]) -> None:
    """Reset all platform/attested provenance fields consistently on any rejection or conflict."""
    data["origin"] = default_origin
    data["trust_level"] = "UNVERIFIED"
    data["integrity_status"] = "FAILED"
    data["integrity_reasons_json"] = reasons
    data["wire_version"] = 1
    data["execution_id"] = None
    data["authoritative_config_sha256"] = None
    data["evidence_manifest_sha256"] = None
    data["verified_at"] = None
    data["sut_artifact_sha256"] = None
    data["judge_calibration_id"] = None
    data["judge_fingerprint_sha256"] = None


_RUN_REDACT_KEYS = (
    "prompt_version",
    "evaluator_type",
    "evaluator_version",
    "failure_reason",
    "model_config_json",
    "env_fingerprint_json",
    "integrity_reasons_json",
    "metrics_json",
    "trial_stats_json",
)
_CASE_REDACT_KEYS = (
    "actual_tools_json",
    "failure_reason",
    "evidence_json",
    "metric_scores_json",
    "trial_stats_json",
)


def _verify_pinned_fingerprints(report, stage: dict, pinned: dict | None) -> None:
    """Enforce explicit blueprint/plan-pinned Judge fingerprint and SUT digest during ingestion (P0-05)."""
    env_fp = (
        report.run.env_fingerprint_json
        if isinstance(report.run.env_fingerprint_json, dict)
        else {}
    )
    reported_jfp = _valid_hex64(env_fp.get("judge_fingerprint_sha256"))
    if env_fp.get("aof_judge_config") is not None:
        computed_jfp = compute_judge_config_fingerprint(env_fp["aof_judge_config"])
        if reported_jfp is not None and reported_jfp != computed_jfp:
            raise ValueError("Judge fingerprint mismatch")
        reported_jfp = computed_jfp
    raw_stage_models = stage.get("model_config_json")
    stage_models: dict[str, Any] = raw_stage_models if isinstance(raw_stage_models, dict) else {}
    expected_jfp = (
        stage.get("judge_fingerprint_sha256")
        or stage_models.get("judge_fingerprint_sha256")
        or (pinned or {}).get("judge_fingerprint_sha256")
    )
    if expected_jfp and reported_jfp != expected_jfp:
        raise ValueError("Pinned judge fingerprint mismatch")
    expected_sut = stage.get("sut_artifact_sha256") or (pinned or {}).get("sut_artifact_sha256")
    reported_sut = _valid_hex64(env_fp.get("sut_artifact_sha256"))
    if expected_sut and reported_sut != expected_sut:
        raise ValueError("Pinned SUT artifact digest mismatch")


def _validate_scheduled_bindings(
    report,
    stage: dict,
    version,
    pipeline,
    profiles,
    allow_external_llm: bool,
    pinned: dict | None,
    *,
    total_trials: int,
    expected_trial_index: int,
    require_explicit: bool,
) -> None:
    """Shared binding verification for both scheduled archive imports and direct attested submissions."""
    if (
        report.run.total_trials != total_trials
        or report.run.trial_index != expected_trial_index
        or stage.get("dataset_version_id", version.id) != version.id
    ):
        raise ValueError("Scheduled sampling or dataset mismatch")
    if stage and any(
        getattr(report.run, k) != stage[k]
        for k in ("evaluator_type", "eval_config_hash")
        if k in stage
    ):
        raise ValueError("Pinned evaluator mismatch")
    _verify_pinned_fingerprints(report, stage, pinned)
    _verify_profiles(
        stage,
        report.run.model_config_json or {},
        profiles,
        allow_external_llm,
        pinned,
        require_explicit=require_explicit,
    )
    if require_explicit:
        if not report.run.commit_sha or report.run.commit_sha != pipeline.commit_sha:
            raise ValueError("Commit mismatch")
    elif report.run.commit_sha and report.run.commit_sha != pipeline.commit_sha:
        raise ValueError("Commit mismatch")


def _encode_and_verify_artifacts(db, ctx, pipeline, report) -> tuple[dict, list[dict]]:
    data = jsonable_encoder(asdict(report.run), custom_encoder={Decimal: str})
    results = sorted(
        (jsonable_encoder(asdict(c), custom_encoder={Decimal: str}) for c in report.cases),
        key=lambda c: c["case_key"],
    )
    artifact_ids = {
        c["actual_output_artifact_id"] for c in results if c["actual_output_artifact_id"]
    }
    if artifact_ids:
        owned = db.scalars(
            scoped(ctx, Artifact).where(
                Artifact.project_id == pipeline.project_id,
                Artifact.pipeline_run_id == pipeline.id,
                Artifact.id.in_(artifact_ids),
            )
        )
        if {a.id for a in owned} != artifact_ids:
            raise ValueError("Invalid output artifact")
    return data, results


def _redact_run_payload(data: dict, redactor) -> None:
    """Redact ALL externally supplied textual metadata and metric keys BEFORE binding lookup & persistence (N02)."""
    for key in _RUN_REDACT_KEYS:
        data[key] = clean(data.get(key), redactor)


def _persist_case_results(
    db,
    ctx,
    eval_run_id: str,
    results: list[dict],
    members: dict,
    redactor,
    *,
    raw_evidence_artifacts: dict[str, str] | None = None,
) -> tuple[list[EvalCaseResult], dict[str, EvalCaseResult]]:
    case_results = []
    by_case_key: dict[str, EvalCaseResult] = {}
    for result in results:
        case_key = result.pop("case_key")
        member = members[case_key]
        for key in _CASE_REDACT_KEYS:
            if key in result:
                result[key] = clean(result[key], redactor)
        if "citation_verification_json" in result:
            result["citation_verification_json"] = clean(
                result["citation_verification_json"], redactor
            )
        raw_artifact_id = (raw_evidence_artifacts or {}).get(case_key)
        row = EvalCaseResult(
            workspace_id=ctx.workspace_id,
            eval_run_id=eval_run_id,
            case_id=member.id,
            review_status="UNREVIEWED",
            raw_evidence_artifact_id=raw_artifact_id,
            **result,
        )
        case_results.append(row)
        by_case_key[case_key] = row
    db.add_all(case_results)
    db.flush()
    return case_results, by_case_key


def _norm_dec6(val: Any) -> Decimal | None:
    if val is None or isinstance(val, bool):
        return None
    return Decimal(str(val)).quantize(Decimal("0.000001"), rounding=ROUND_HALF_EVEN)


def _persist_call_records(
    db,
    ctx,
    eval_run_id: str,
    call_records,
    case_results_by_key: dict[str, EvalCaseResult],
    redactor,
) -> list[EvalCallRecord]:
    rows: list[EvalCallRecord] = []
    for idx, rec in enumerate(call_records or ()):
        item = asdict(rec) if not isinstance(rec, dict) else dict(rec)
        case_key = item.pop("case_key", None)
        case_row = case_results_by_key.get(case_key) if case_key else None
        rows.append(
            EvalCallRecord(
                workspace_id=ctx.workspace_id,
                eval_run_id=eval_run_id,
                case_result_id=case_row.id if case_row else None,
                trial_index=item.get("trial_index", 1),
                call_role=item["call_role"],
                sequence_no=item.get("sequence_no", idx),
                model_profile_id=clean(item.get("model_profile_id"), redactor),
                model_name=clean(item.get("model_name"), redactor),
                resolved_model_revision=clean(
                    item.get("resolved_model_revision"), redactor
                ),
                protocol=clean(item.get("protocol"), redactor),
                status=item.get("status", "OK"),
                latency_ms=_norm_dec6(item.get("latency_ms")),
                prompt_tokens=item.get("prompt_tokens"),
                completion_tokens=item.get("completion_tokens"),
                cost_usd=_norm_dec6(item.get("cost_usd")),
                request_sha256=item.get("request_sha256"),
                response_sha256=item.get("response_sha256"),
                error_code=clean(item.get("error_code"), redactor),
            )
        )
    if rows:
        db.add_all(rows)
        db.flush()
    return rows


def store_observation_artifacts_outside_tx(
    ctx,
    observations,
    artifact_store,
    redactor,
) -> dict[str, tuple[Any, str]]:
    """Write immutable per-case raw observation blobs to ArtifactStore outside any DB write transaction (F22, F24).

    Returns {case_key: (ArtifactRef, opaque_filename)}.
    """
    if not artifact_store or not observations:
        return {}
    grouped: dict[str, list[dict]] = {}
    for obs in observations:
        if isinstance(obs, dict):
            raw_doc = dict(obs)
        elif is_dataclass(obs) and not isinstance(obs, type):
            raw_doc = asdict(obs)
        else:
            raise ValueError("Invalid observation record")
        doc = jsonable_encoder(raw_doc, custom_encoder={Decimal: str})
        key = raw_doc.get("case_key")
        if isinstance(key, str):
            grouped.setdefault(key, []).append(clean(doc, redactor))
    stored: dict[str, tuple[Any, str]] = {}
    for case_key, items in grouped.items():
        raw_bytes = json.dumps(items, sort_keys=True, ensure_ascii=False).encode("utf-8")
        sha = hashlib.sha256(raw_bytes).hexdigest()
        ref = artifact_store.put(ctx, BytesIO(raw_bytes), sha)
        # Opaque filename avoids leaking sensitive case_key text (F22).
        stored[case_key] = (ref, f"eval-evidence-{sha[:16]}.json")
    return stored


def pre_store_wire_v2_observations(
    ctx,
    raw_report: bytes,
    artifact_store,
    redactor,
) -> dict[str, tuple[Any, str]] | None:
    """Decode Wire v2 attested observation blobs and store redacted artifacts outside DB tx."""
    if not raw_report or redactor is None or artifact_store is None:
        return None
    try:
        decoded_env = decode_envelope(raw_report)
        env_run = decoded_env.get("run")
        if (
            decoded_env.get("schema_version") == 2
            and decoded_env.get("observations")
            and isinstance(env_run, dict)
            and env_run.get("status") == "COMPLETED"
            and isinstance(decoded_env.get("attestation"), dict)
        ):
            return store_observation_artifacts_outside_tx(
                ctx, decoded_env["observations"], artifact_store, redactor
            )
    except (ValueError, TypeError, UnicodeDecodeError, RecursionError):
        return None
    return None


def _persist_observation_artifact_rows(
    db,
    ctx,
    pipeline,
    stored_artifacts: dict[str, tuple[Any, str]],
) -> dict[str, str]:
    """Create Artifact ORM rows from pre-written ArtifactRefs inside the short DB commit tx."""
    if not stored_artifacts:
        return {}
    mapping: dict[str, str] = {}
    rows: list[tuple[str, Artifact]] = []
    for case_key, (ref, name) in stored_artifacts.items():
        art = Artifact(
            workspace_id=ctx.workspace_id,
            project_id=pipeline.project_id,
            pipeline_run_id=pipeline.id,
            name=name,
            media_type="application/json",
            storage_key=ref.storage_key,
            content_sha256=ref.sha256,
            size_bytes=ref.size_bytes,
        )
        db.add(art)
        rows.append((case_key, art))
    db.flush()
    for case_key, art in rows:
        mapping[case_key] = art.id
    return mapping


def _recompute_observed_latencies(data: dict, observations) -> None:
    if not observations:
        return
    latencies = [obs.observed_latency_ms for obs in observations]
    data["p50_latency_ms"] = nearest_rank_percentile(latencies, 50)
    data["p95_latency_ms"] = nearest_rank_percentile(latencies, 95)


@dataclass
class _IngestionState:
    pipeline: Any
    version: Any
    owner: Any
    members: dict[str, Any]
    profiles: dict[str, Any]
    stage: dict[str, Any]
    pinned: dict[str, Any] | None
    stored_obs_artifacts: dict[str, tuple[Any, str]]
    can_rollback_for_io: bool = False
    data: dict[str, Any] | None = None
    results: list[dict[str, Any]] | None = None
    sha: str | None = None
    wire_version: int = 1
    call_records: tuple[Any, ...] = ()
    attested: bool = False
    execution_id: str | None = None
    manifest_sha256: str | None = None


def _assert_no_existing_platform_run(db, ctx, pipeline_id: str, version_id: str) -> None:
    existing_platform = db.scalar(
        scoped(ctx, EvalRun).where(
            EvalRun.pipeline_run_id == pipeline_id,
            EvalRun.dataset_version_id == version_id,
            EvalRun.origin == "PLATFORM_RUNNER",
        )
    )
    if existing_platform is not None:
        raise AttestationError("EXECUTION_ALREADY_CONSUMED")


def _parse_and_validate_ingestion(
    db, ctx, state: _IngestionState, raw: bytes, binding: EvalBinding, *,
    scheduled: bool, direct_attested: bool, total_trials: int,
    expected_trial_index: int, expected_execution_id: str | None = None,
):
    """Parse report wire payload, validate source bindings, encode artifacts, and run pure aggregation."""
    if not state.version.case_count or state.version.case_count <= 0:
        raise ValueError("Dataset version has no cases")
    adapter = UnifiedJsonEvalAdapter(
        {k: digest(c.input_json) for k, c in state.members.items()},
        state.owner.allow_external_llm,
        state.profiles,
    )
    report = adapter.import_report(ctx, BytesIO(raw), binding)
    wire_version = report.schema_version
    if (direct_attested or (scheduled and state.stage.get("execution_mode") == "PLATFORM_ATTESTED")) and wire_version != 2:
        raise AttestationError("WIRE_V2_REQUIRED")

    attested = (scheduled or direct_attested) and wire_version == 2
    if attested:
        auth_exec_id = (state.pinned or {}).get("authoritative_execution_id")
        reported_exec_id = (
            expected_execution_id if expected_execution_id is not None
            else (report.attestation.execution_id if report.attestation else None)
        )
        if auth_exec_id and reported_exec_id and reported_exec_id != auth_exec_id:
            raise AttestationError("EXECUTION_ID_MISMATCH")
        _assert_no_existing_platform_run(db, ctx, state.pipeline.id, state.version.id)

    if scheduled or direct_attested:
        _validate_scheduled_bindings(
            report, state.stage, state.version, state.pipeline, state.profiles,
            state.owner.allow_external_llm, state.pinned,
            total_trials=total_trials, expected_trial_index=expected_trial_index,
            require_explicit=(wire_version == 2),
        )
    else:
        if state.stage and any(
            getattr(report.run, k) != state.stage[k]
            for k in ("evaluator_type", "eval_config_hash") if k in state.stage
        ):
            raise ValueError("Pinned evaluator mismatch")
        if state.stage:
            _verify_pinned_fingerprints(report, state.stage, None)
        if wire_version == 2:
            if not report.run.commit_sha or report.run.commit_sha != state.pipeline.commit_sha:
                raise ValueError("Commit mismatch")
        elif report.run.commit_sha and report.run.commit_sha != state.pipeline.commit_sha:
            raise ValueError("Commit mismatch")

    if attested and report.run.status != "COMPLETED":
        raise AttestationError("REPORT_STATUS_NOT_COMPLETED")

    data, results = _encode_and_verify_artifacts(db, ctx, state.pipeline, report)
    sha = digest({"schema_version": wire_version, "run": data, "cases": results})
    call_records = report.call_records if attested else ()
    observations = report.observations if attested else ()
    aggregate(
        data, results, state.members, state.version,
        strict_protected=(wire_version == 2),
        call_records=call_records, observations=observations,
    )
    state.data, state.results, state.sha = data, results, sha
    state.wire_version, state.attested, state.call_records = wire_version, attested, call_records
    return report


def _store_observations_outside_tx_if_needed(
    db, ctx, state: _IngestionState, report, *,
    artifact_store, redactor, execution_id: str | None = None,
) -> None:
    """Persist Wire v2 raw observation blobs outside any DB write transaction and safely reload rows."""
    if (
        not state.can_rollback_for_io
        or state.stored_obs_artifacts
        or artifact_store is None
        or not report.observations
        or db.dirty
        or db.new
        or db.deleted
    ):
        return
    # Close ingestion-owned read-only DB transaction before external ArtifactStore I/O.
    db.rollback()
    state.stored_obs_artifacts = store_observation_artifacts_outside_tx(
        ctx, report.observations, artifact_store, redactor
    )
    if execution_id is not None:
        execution = load_execution(db, ctx, execution_id)
        state.pipeline = load_run(db, ctx, execution.pipeline_run_id)
        if state.pipeline.status not in ACTIVE_PIPELINE_STATES:
            raise conflict("Pipeline run is not active for attested evaluation submission")
        state.version, state.owner = bound_version(
            db, ctx, state.pipeline.project_id, execution.dataset_version_id
        )
        state.members = {row.case_key: row for row in case_rows(db, ctx, state.version.id)}
        assert_execution_active(db, ctx, execution)
        _assert_no_existing_platform_run(db, ctx, state.pipeline.id, state.version.id)
        return
    state.pipeline = load_run(db, ctx, state.pipeline.id)
    state.version, state.owner = bound_version(
        db, ctx, state.pipeline.project_id, state.version.id
    )
    state.members = {row.case_key: row for row in case_rows(db, ctx, state.version.id)}
    if state.pipeline.status not in ACTIVE_PIPELINE_STATES:
        raise AttestationError("PIPELINE_NOT_ACTIVE")
    _assert_no_existing_platform_run(db, ctx, state.pipeline.id, state.version.id)


def _apply_provenance_and_consume(
    db, ctx, state: _IngestionState, report, *,
    scheduled: bool, default_origin: str, verifier_keys,
    expected_authoritative_config_sha256: str | None,
) -> None:
    """Verify/consume single-use EvalExecution on attested runs and populate orthogonal provenance fields."""
    assert state.data is not None
    if state.attested:
        exec_row, manifest_sha = verify_and_consume_execution(
            db, ctx, report,
            verifier_keys=verifier_keys,
            expected_pipeline_run_id=state.pipeline.id,
            expected_dataset_version_id=state.version.id,
            expected_authoritative_config_sha256=expected_authoritative_config_sha256,
        )
        state.data.update(
            origin="PLATFORM_RUNNER", trust_level="ATTESTED", integrity_status="VERIFIED",
            integrity_reasons_json=None, wire_version=2, execution_id=exec_row.id,
            authoritative_config_sha256=exec_row.authoritative_config_sha256,
            evidence_manifest_sha256=manifest_sha, verified_at=utcnow(),
        )
        state.execution_id, state.manifest_sha256 = exec_row.id, manifest_sha
        return

    trust_level = "SELF_REPORTED" if scheduled else "UNVERIFIED"
    integrity_status = "VERIFIED"
    integrity_reasons: list[str] | None = None
    if state.data.get("status") != "COMPLETED":
        trust_level, integrity_status = "UNVERIFIED", "FAILED"
        integrity_reasons = ["REPORT_STATUS_NOT_COMPLETED"]
    state.data.update(
        origin=default_origin, trust_level=trust_level, integrity_status=integrity_status,
        integrity_reasons_json=integrity_reasons, wire_version=state.wire_version,
        execution_id=None, authoritative_config_sha256=None,
        evidence_manifest_sha256=None, verified_at=None,
    )


def _ingest_valid_report(
    db, ctx, state: _IngestionState, raw: bytes, binding: EvalBinding, *,
    redactor, scheduled: bool, direct_attested: bool, default_origin: str,
    total_trials: int, expected_trial_index: int, verifier_keys, artifact_store,
    expected_execution_id: str | None = None,
    expected_authoritative_config_sha256: str | None = None,
) -> None:
    """Unified ingestion core: parse/validate/aggregate -> out-of-tx artifacts -> verify/consume."""
    report = _parse_and_validate_ingestion(
        db, ctx, state, raw, binding,
        scheduled=scheduled, direct_attested=direct_attested,
        total_trials=total_trials, expected_trial_index=expected_trial_index,
        expected_execution_id=expected_execution_id,
    )
    if state.attested:
        _store_observations_outside_tx_if_needed(
            db, ctx, state, report,
            artifact_store=artifact_store, redactor=redactor,
            execution_id=expected_execution_id,
        )
    _apply_provenance_and_consume(
        db, ctx, state, report,
        scheduled=scheduled, default_origin=default_origin,
        verifier_keys=verifier_keys,
        expected_authoritative_config_sha256=(
            expected_authoritative_config_sha256
            if direct_attested
            else state.pipeline.execution_spec_sha256
        ),
    )
    if scheduled or direct_attested:
        assert state.data is not None
        state.data["commit_sha"] = state.pipeline.commit_sha


def _attach_cache_evidence_if_eligible(
    db, ctx, state: _IngestionState, row: EvalRun,
    case_results: list[EvalCaseResult], persisted_calls: list[EvalCallRecord],
) -> None:
    """Attach verified cache key and evidence digest uniformly for eligible scheduled/attested runs."""
    pinned = state.pinned
    if not (
        row.status == "COMPLETED"
        and row.integrity_status == "VERIFIED"
        and state.pipeline.trigger_type != "REMEDIATION"
        and pinned
        and pinned.get("cache_decision") == "MISS"
        and pinned.get("allow_cache") is True
        and pinned.get("cache_key_sha256")
        and (state.pipeline.eval_plan_json is None or state.pipeline.eval_plan_json == pinned)
    ):
        return
    blueprint = one(
        db,
        scoped(ctx, PipelineBlueprint).where(
            PipelineBlueprint.id == state.pipeline.blueprint_id,
            PipelineBlueprint.project_id == state.pipeline.project_id,
        ),
    )
    plan = evaluation_plan(
        ctx, state.version, state.owner, state.pipeline.commit_sha, state.stage,
        state.profiles, blueprint.stage_config_json, state.pipeline.parameters_json,
        sut_artifact_sha256=row.sut_artifact_sha256,
        judge_fingerprint_sha256=row.judge_fingerprint_sha256,
    )
    if pinned["cache_key_sha256"] == plan["cache_key_sha256"]:
        row.cache_key_sha256 = plan["cache_key_sha256"]
        row.verified_evidence_sha256 = evidence_digest(row, case_results, persisted_calls)


def _persist_ingested_run(
    db, ctx, state: _IngestionState, redactor, *, allow_cache_attachment: bool,
) -> EvalRun:
    """Persist EvalRun, observation artifacts, case results, call records, cache digest, and attestation audit."""
    assert state.data is not None
    row = EvalRun(
        workspace_id=ctx.workspace_id,
        project_id=state.pipeline.project_id,
        report_sha256=state.sha,
        **state.data,
    )
    db.add(row)
    db.flush()
    raw_art_map = (
        _persist_observation_artifact_rows(db, ctx, state.pipeline, state.stored_obs_artifacts)
        if row.status == "COMPLETED" and row.integrity_status == "VERIFIED"
        else {}
    )
    case_results, by_case_key = _persist_case_results(
        db, ctx, row.id, state.results or [], state.members, redactor,
        raw_evidence_artifacts=raw_art_map,
    )
    persisted_calls = _persist_call_records(
        db, ctx, row.id, state.call_records, by_case_key, redactor
    )
    if allow_cache_attachment:
        _attach_cache_evidence_if_eligible(db, ctx, state, row, case_results, persisted_calls)
    db.flush()
    if (
        state.attested
        and row.origin == "PLATFORM_RUNNER"
        and row.trust_level == "ATTESTED"
        and state.execution_id is not None
    ):
        append(
            db, ctx, "eval_run.attest", "eval_run", row.id,
            details={
                "execution_id": state.execution_id,
                "manifest_sha256": state.manifest_sha256,
                "trust_level": row.trust_level,
            },
        )
    return row


def _build_failed_ingestion_payload(
    *, exc: Exception, raw: bytes, binding: EvalBinding, pipeline, version,
    total_trials: int, default_origin: str, evaluator_failed: bool,
    failure_override: str | None, redactor,
) -> dict[str, Any]:
    """Construct fail-closed ERROR EvalRun payload while preserving sanitized diagnostic detail."""
    att_failed = isinstance(exc, AttestationError)
    if failure_override:
        reason = failure_override
    elif isinstance(exc, EgressDenied):
        reason = "EGRESS_DENIED"
    elif att_failed:
        reason = "ATTESTATION_FAILED"
    elif not raw.strip() and not evaluator_failed:
        reason = "MISSING_REPORT"
    else:
        reason = "EVALUATOR_FAILURE"

    # Redact complete diagnostic BEFORE truncating so secrets crossing the 256-char boundary never leak.
    detail = clean(str(exc), redactor).strip()[:256]
    if att_failed or (
        reason == "EVALUATOR_FAILURE" and not evaluator_failed and not failure_override
    ):
        integrity_reasons = [reason, detail] if detail and detail != reason else [reason]
    else:
        integrity_reasons = [reason]

    data: dict[str, Any] = dict(
        pipeline_run_id=pipeline.id,
        dataset_version_id=version.id,
        trial_index=min(binding.trial_index, total_trials),
        total_trials=total_trials,
        evaluator_type="unified-json-import",
        evaluator_version="1",
        eval_config_hash=digest({"format": "unified-json", "version": 1}),
        status="ERROR",
        failure_reason=reason,
    )
    _clear_provenance(data, default_origin, integrity_reasons)
    return data


def _resolve_existing_import_run(
    db, ctx, state: _IngestionState, *, scheduled: bool, default_origin: str,
) -> EvalRun | None:
    """Handle idempotent re-imports and scheduled archive conflicts on the report binding key."""
    assert state.data is not None
    data = state.data

    def _lookup():
        return db.scalar(
            scoped(ctx, EvalRun).where(
                *(
                    getattr(EvalRun, k) == data[k]
                    for k in (
                        "pipeline_run_id", "dataset_version_id", "origin",
                        "trial_index", "evaluator_type", "eval_config_hash",
                    )
                )
            )
        )

    existing = _lookup()
    if existing is None:
        return None
    if existing.report_sha256 == state.sha and existing.failure_reason == data.get("failure_reason"):
        return existing
    if not scheduled or not existing.report_sha256:
        raise conflict("Evaluation binding already imported")
    data.update(
        evaluator_type="scheduled-archive-conflict", status="ERROR",
        failure_reason="CONFLICTING_REPORT", metrics_json={},
    )
    _clear_provenance(data, default_origin, ["CONFLICTING_REPORT"])
    conflict_row = _lookup()
    if conflict_row is not None:
        return conflict_row
    state.sha, state.results, state.stored_obs_artifacts = None, [], {}
    state.call_records, state.attested = (), False
    state.execution_id, state.manifest_sha256 = None, None
    return None


def import_report(
    db, ctx, raw, binding: EvalBinding, redactor, *, scheduled=False,
    stage=None, evaluator_failed=False, eval_plan=None,
    failure_override: str | None = None, verifier_keys=None,
    artifact_store=None, pre_stored_artifacts=None,
):
    """Ingest a manual, scheduled self-reported, or scheduled Wire v2 attested evaluation report."""
    require_operator(ctx)
    # Capture transaction cleanliness BEFORE any ORM query can autoflush caller-owned changes.
    can_rollback_for_io = not (
        db.dirty or db.new or db.deleted or db.in_nested_transaction()
    )
    pipeline = load_run(db, ctx, binding.pipeline_run_id)
    version, owner = bound_version(db, ctx, pipeline.project_id, binding.dataset_version_id)
    stage = stage or {}
    total = evaluation_options(stage)["total_trials"]
    default_origin = "REPOSITORY_RUNNER" if scheduled else "MANUAL_IMPORT"
    state = _IngestionState(
        pipeline=pipeline,
        version=version,
        owner=owner,
        members={row.case_key: row for row in case_rows(db, ctx, version.id)},
        profiles=profiles_for(db, ctx),
        stage=stage,
        pinned=pipeline.eval_plan_json if eval_plan is None else eval_plan,
        stored_obs_artifacts=dict(pre_stored_artifacts) if pre_stored_artifacts else {},
        can_rollback_for_io=can_rollback_for_io,
    )
    try:
        if scheduled and state.pipeline.status not in ACTIVE_PIPELINE_STATES:
            raise AttestationError("PIPELINE_NOT_ACTIVE")
        if failure_override:
            raise ValueError(failure_override)
        if evaluator_failed:
            raise ValueError("Evaluator failed")
        _ingest_valid_report(
            db, ctx, state, raw, binding,
            redactor=redactor, scheduled=scheduled, direct_attested=False,
            default_origin=default_origin, total_trials=total,
            expected_trial_index=stage.get("trial_index", 1),
            verifier_keys=verifier_keys, artifact_store=artifact_store,
        )
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError) as exc:
        if not scheduled and not isinstance(exc, EgressDenied):
            if isinstance(exc, UnknownModelProfile):
                raise invalid("Unknown model profile") from None
            raise invalid("Invalid evaluation report") from None
        state.data = _build_failed_ingestion_payload(
            exc=exc, raw=raw, binding=binding, pipeline=state.pipeline,
            version=state.version, total_trials=total, default_origin=default_origin,
            evaluator_failed=evaluator_failed, failure_override=failure_override,
            redactor=redactor,
        )
        state.sha, state.results, state.stored_obs_artifacts = None, [], {}
        state.call_records, state.attested = (), False
        state.execution_id, state.manifest_sha256 = None, None

    assert state.data is not None
    _redact_run_payload(state.data, redactor)
    existing = _resolve_existing_import_run(
        db, ctx, state, scheduled=scheduled, default_origin=default_origin
    )
    if existing is not None:
        return existing
    return _persist_ingested_run(
        db, ctx, state, redactor, allow_cache_attachment=scheduled
    )


def import_attested_report(
    db, ctx, execution_id: str, raw: bytes, redactor, *,
    verifier_keys, artifact_store=None, pre_stored_artifacts=None,
) -> EvalRun:
    """Strictly verify and ingest a signed Wire Protocol v2 report bound to a single-use EvalExecution."""
    require_operator(ctx)
    # Capture transaction cleanliness BEFORE any ORM query can autoflush caller-owned changes.
    can_rollback_for_io = not (
        db.dirty or db.new or db.deleted or db.in_nested_transaction()
    )
    execution = load_execution(db, ctx, execution_id)
    pipeline = load_run(db, ctx, execution.pipeline_run_id)
    if pipeline.status not in ACTIVE_PIPELINE_STATES:
        raise conflict("Pipeline run is not active for attested evaluation submission")
    version, owner = bound_version(db, ctx, pipeline.project_id, execution.dataset_version_id)
    stage, expected_auth_cfg_sha = authoritative_stage_config(
        db, ctx, pipeline, version, requested_mode="PLATFORM_ATTESTED"
    )
    state = _IngestionState(
        pipeline=pipeline,
        version=version,
        owner=owner,
        members={row.case_key: row for row in case_rows(db, ctx, version.id)},
        profiles=profiles_for(db, ctx),
        stage=stage,
        pinned=pipeline.eval_plan_json,
        stored_obs_artifacts=dict(pre_stored_artifacts) if pre_stored_artifacts else {},
        can_rollback_for_io=can_rollback_for_io,
    )
    try:
        # Check execution lifecycle/expiry BEFORE report-status checks so expired ERROR reports
        # still persist audited EXPIRED transitions.
        assert_execution_active(db, ctx, execution)
        envelope = decode_envelope(raw)
        if envelope["schema_version"] != 2:
            raise AttestationError("WIRE_V2_REQUIRED")
        if not isinstance(envelope.get("attestation"), dict) or not isinstance(
            envelope.get("run"), dict
        ):
            raise ValueError("Invalid Wire v2 envelope")
        if str(envelope["attestation"].get("execution_id", "")) != execution.id:
            raise AttestationError("EXECUTION_ID_MISMATCH")
        trial_index = envelope["run"].get("trial_index")
        if type(trial_index) is not int or trial_index < 1:
            raise ValueError("Invalid trial index")
        binding = EvalBinding(pipeline.id, version.id, trial_index)
        _ingest_valid_report(
            db, ctx, state, raw, binding,
            redactor=redactor, scheduled=True, direct_attested=True,
            default_origin="PLATFORM_RUNNER", total_trials=stage["total_trials"],
            expected_trial_index=stage.get("trial_index", 1),
            verifier_keys=verifier_keys, artifact_store=artifact_store,
            expected_execution_id=execution.id,
            expected_authoritative_config_sha256=expected_auth_cfg_sha,
        )
    except EgressDenied:
        raise invalid("EGRESS_DENIED") from None
    except AttestationError as exc:
        code = str(exc)
        if code == "EXECUTION_EXPIRED":
            db.commit()
        if code in ("EXECUTION_ALREADY_CONSUMED", "EXECUTION_REVOKED", "EXECUTION_EXPIRED"):
            raise conflict(code) from None
        raise invalid(f"Attestation rejected: {code}") from None
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        raise invalid("Invalid attested evaluation report") from None

    assert state.data is not None
    _redact_run_payload(state.data, redactor)
    return _persist_ingested_run(db, ctx, state, redactor, allow_cache_attachment=True)


def _verified_source(db, ctx, pipeline, version, owner, plan):
    if (plan.get("cache_decision") != "HIT" or plan.get("allow_cache") is not True
            or pipeline.trigger_type == "REMEDIATION"
            or not FULL_SHA.fullmatch(pipeline.commit_sha or "")
            or pipeline.commit_sha != plan.get("commit_sha")
            or (pipeline.eval_plan_json and pipeline.eval_plan_json != plan)):
        return None
    blueprint = one(db, scoped(ctx, PipelineBlueprint).where(
        PipelineBlueprint.id == pipeline.blueprint_id, PipelineBlueprint.project_id == pipeline.project_id))
    if execution_digest(blueprint.stage_config_json, pipeline.parameters_json) != plan.get("execution_sha256"):
        return None
    policy = one(db, scoped(ctx, QualityGatePolicy).where(
        QualityGatePolicy.id == pipeline.policy_id, QualityGatePolicy.project_id == pipeline.project_id))
    if policy.enabled and (
        needs_measurements(policy.rules_json)
        or (
            policy_requires_judge_calibration(policy.rules_json)
            and not plan.get("judge_fingerprint_sha256")
        )
    ):
        return None
    profiles = profiles_for(db, ctx)
    try:
        if cache_key(ctx, version, owner, plan, profiles) != plan.get("cache_key_sha256"):
            return None
        source = db.scalar(source_query(ctx, pipeline.project_id, plan).where(
            EvalRun.id == plan.get("cache_source_eval_run_id"),
            EvalRun.pipeline_run_id != pipeline.id,
            EvalRun.verified_evidence_sha256 == plan.get("cache_source_evidence_sha256"),
        ).execution_options(populate_existing=True))
        if source is None:
            return None
        resolve_profiles(source.model_config_json or {}, profiles, owner.allow_external_llm)
    except (KeyError, ValueError):
        return None
    results = list(db.scalars(scoped(ctx, EvalCaseResult).where(
        EvalCaseResult.eval_run_id == source.id).execution_options(populate_existing=True)))
    calls = list(db.scalars(scoped(ctx, EvalCallRecord).where(
        EvalCallRecord.eval_run_id == source.id).execution_options(populate_existing=True)))
    if (
        len(results) != version.case_count
        or evidence_digest(source, results, calls) != source.verified_evidence_sha256
    ):
        return None
    return source, results


def materialize_cached_run(db, ctx, pipeline_run_id, eval_plan) -> EvalRun:
    require_operator(ctx)
    pipeline = load_run(db, ctx, pipeline_run_id)
    version, owner = bound_version(db, ctx, pipeline.project_id, eval_plan["dataset_version_id"])
    verified = _verified_source(db, ctx, pipeline, version, owner, eval_plan)
    binding = dict(workspace_id=ctx.workspace_id, project_id=pipeline.project_id,
                   pipeline_run_id=pipeline.id, dataset_version_id=version.id, commit_sha=pipeline.commit_sha)
    query = scoped(ctx, EvalRun).where(EvalRun.pipeline_run_id == pipeline.id,
                                      EvalRun.dataset_version_id == version.id,
                                      EvalRun.origin == "CACHE")
    if verified is not None:
        source, results = verified
        previous = db.scalar(query.where(
            EvalRun.evaluator_type == source.evaluator_type,
            EvalRun.eval_config_hash == source.eval_config_hash,
            EvalRun.trial_index == source.trial_index,
        ))
        if previous is None:
            row = EvalRun(**binding, **_project(source, RUN_FIELDS), cache_source_eval_run_id=source.id,
                          origin="CACHE", trust_level=source.trust_level, integrity_status="VERIFIED",
                          integrity_reasons_json=None)
            db.add(row)
            db.flush()
            db.add_all([EvalCaseResult(workspace_id=ctx.workspace_id, eval_run_id=row.id,
                                       **_project(c, CASE_FIELDS), review_status="UNREVIEWED")
                        for c in results])
            db.flush()
            return row
        if previous.cache_source_eval_run_id == source.id:
            return previous

    error_hash = digest({"cache": "invalid", "pipeline_run_id": pipeline.id})
    previous = db.scalar(query.where(EvalRun.evaluator_type == "cached-evaluation",
                                     EvalRun.eval_config_hash == error_hash,
                                     EvalRun.failure_reason == "CACHE_SOURCE_INVALID",
                                     EvalRun.status == "ERROR"))
    if previous:
        return previous
    row = EvalRun(**binding, evaluator_type="cached-evaluation", evaluator_version="1",
                  eval_config_hash=error_hash, trial_index=1, total_trials=eval_plan["total_trials"],
                  status="ERROR", failure_reason="CACHE_SOURCE_INVALID",
                  origin="CACHE", trust_level="UNVERIFIED", integrity_status="FAILED",
                  integrity_reasons_json=["CACHE_SOURCE_INVALID"])
    db.add(row)
    db.flush()
    return row


def resolve_run_eval_for_gate(
    db,
    ctx,
    *,
    pipeline_run_id: str,
    eval_plan: dict | None,
    stage: dict | None,
    eval_disabled_for_run: bool,
    cache_hit: bool,
    raw_report: bytes,
    evaluator_failed: bool,
    failure_override: str | None,
    redactor,
    verifier_keys=None,
    artifact_store=None,
    pre_stored_artifacts=None,
) -> EvalRun | None:
    """Resolve a PipelineRun's authoritative EvalRun (cache, verified attested match, or report ingestion)."""
    if eval_disabled_for_run:
        return None
    if cache_hit:
        return materialize_cached_run(db, ctx, pipeline_run_id, eval_plan)
    if stage is None or not stage.get("dataset_version_id"):
        return None
    auth_exec_id = (eval_plan or {}).get("authoritative_execution_id")
    attested_q = scoped(ctx, EvalRun).where(
        EvalRun.pipeline_run_id == pipeline_run_id,
        EvalRun.dataset_version_id == stage["dataset_version_id"],
        EvalRun.origin == "PLATFORM_RUNNER",
        EvalRun.trust_level == "ATTESTED",
        EvalRun.integrity_status == "VERIFIED",
        EvalRun.execution_id.is_not(None),
    )
    if auth_exec_id:
        attested_q = attested_q.where(EvalRun.execution_id == auth_exec_id)
    attested_matches = list(db.scalars(attested_q).all())
    if len(attested_matches) == 1:
        return attested_matches[0]
    binding = EvalBinding(
        pipeline_run_id,
        stage["dataset_version_id"],
        stage.get("trial_index", 1),
    )
    if len(attested_matches) > 1:
        return import_report(
            db,
            ctx,
            b"",
            binding,
            redactor,
            scheduled=True,
            stage=stage,
            evaluator_failed=True,
            eval_plan=eval_plan,
            failure_override="AMBIGUOUS_ATTESTED_EVALUATION",
            verifier_keys=verifier_keys,
        )
    return import_report(
        db,
        ctx,
        raw_report,
        binding,
        redactor,
        scheduled=True,
        stage=stage,
        evaluator_failed=evaluator_failed,
        eval_plan=eval_plan,
        failure_override=failure_override,
        verifier_keys=verifier_keys,
        artifact_store=artifact_store,
        pre_stored_artifacts=pre_stored_artifacts,
    )


def results_query(ctx, identifier):
    return scoped(ctx, EvalCaseResult).add_columns(EvalCase).join(EvalCase,EvalCase.id == EvalCaseResult.case_id).where(
        EvalCase.workspace_id == ctx.workspace_id, EvalCaseResult.eval_run_id == identifier)


def cases(db, ctx, identifier, status, review_status, page, size):
    load_eval(db,ctx,identifier)
    query = results_query(ctx,identifier)
    if status:
        query = query.where(
            func.coalesce(EvalCaseResult.derived_status, EvalCaseResult.status) == status
        )
    if review_status:
        query = query.where(EvalCaseResult.review_status == review_status)
    def view(pair):
        result, case = pair
        return dict(case_key=case.case_key, category=case.category,is_critical=case.is_critical,result=EvalCaseResultView.model_validate(result))
    return page_rows(db,query.order_by(EvalCase.case_key),page,size,view,joined=True)


def review(db,ctx,identifier,case_id,data):
    require_operator(ctx)
    result = one(db,scoped(ctx,EvalCaseResult).where(EvalCaseResult.eval_run_id == identifier,
        or_(EvalCaseResult.case_id == case_id,EvalCaseResult.id == case_id)))
    result.review_status = data.review_status
    append(db,ctx,"eval_case_result.review","eval_case_result",result.id)
    db.commit()
    return EvalCaseResultView.model_validate(result)


def promote(db,ctx,identifier,data,key):
    require_operator(ctx)
    target = str(data.dataset_id)
    def accept():
        run = load_eval(db,ctx,identifier)
        if load_run(db, ctx, run.pipeline_run_id).trigger_type == "REMEDIATION":
            raise ServiceError(409, "VERIFICATION_ONLY", "Verification failures cannot be promoted")
        target_dataset = dataset(db, ctx, target)
        if target_dataset.project_id != run.project_id:
            raise invalid("Different project")
        _, source_dataset = bound_version(db, ctx, run.project_id, run.dataset_version_id)
        if not source_dataset.allow_external_llm and target_dataset.allow_external_llm:
            raise conflict("Cannot promote restricted cases into an external-LLM-enabled dataset")
        _, base = export(db,ctx,target,data.base_version_tag)
        merged = {case["case_key"]:case for case in base}
        ids = list(map(str,data.case_result_ids))
        effective_status = func.coalesce(EvalCaseResult.derived_status, EvalCaseResult.status)
        selected = db.execute(results_query(ctx,identifier).where(EvalCaseResult.id.in_(ids),
            effective_status.in_(("FAIL","ERROR")))).all()
        if len(selected) != len(ids):
            raise invalid("Select distinct failed cases from this run")
        for _, case in selected:
            doc = case_doc(case)
            if merged.setdefault(case.case_key,doc) != doc:
                raise conflict("Conflicting case definition")
        row, created = publish(db,ctx,target,data.version_tag,list(merged.values()))
        if not created:
            raise conflict("Version already exists")
        return Acceptance(row.id,201,record(row))
    result = IdempotencyService(db).execute(ctx,"eval_run.promote",key,f"/eval-runs/{identifier}/promote-failures",
                                            data.model_dump(mode="json"),{},accept)
    db.commit()
    return result.body
