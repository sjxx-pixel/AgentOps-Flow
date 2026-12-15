"""Independent programmatic Citation Verification Triplet (Existence, Integrity, Conclusion Support).

Strictly enforces ADR-0008 and AGENTS.md §9 (zero lexical/domain semantic rule-stacking):
1. Citation Existence (100% deterministic): cited source_id must exist in the immutable
   authorized source bundle.
2. Citation Integrity (100% deterministic): quoted text must match exact UTF-8 byte span
   source_bytes[byte_start:byte_end] on valid UTF-8 codepoint boundaries.
3. Structured Factual Assertions (100% deterministic): explicit structured fields
   (expected_claim_value != observed_claim_value) deterministically contradict support.
4. Citation Conclusion Support (3-state: True=SUPPORTED, False=CONTRADICTED, None=UNVERIFIED):
   - Default deterministic support returns True ONLY for normalized verbatim equivalence
     (collapsing whitespace and folding case only; preserving every punctuation mark,
     operator, decimal point, single character, hyphen, negation, conjunction, and scope
     qualifier intact).
   - Non-verbatim natural-language claims NEVER guess PASS or hard FAIL via lexical heuristics;
     unless a governed independent EntailmentChecker decides True/False, they return
     None (UNVERIFIED / CONCLUSION_SUPPORT_REQUIRES_INDEPENDENT_VERIFICATION), which maps
     to UNKNOWN in downstream gates (Fail Closed -> human review / INSUFFICIENT_EVIDENCE).
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_EVEN
import re
from typing import Any, Callable, Mapping, Protocol, Sequence

_SIX = Decimal("0.000001")
_WHITESPACE_RE = re.compile(r"\s+")


class EntailmentChecker(Protocol):
    """Independent verifier deciding whether a verified exact quote supports a claim conclusion."""

    def __call__(self, claim_statement: str, verified_quote: str) -> tuple[bool | None, str]: ...


@dataclass(frozen=True)
class CitationCheckOutcome:
    claim_id: str
    source_id: str
    existence_passed: bool
    integrity_passed: bool
    support_passed: bool | None
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "claim_id": self.claim_id,
            "source_id": self.source_id,
            "existence_passed": self.existence_passed,
            "integrity_passed": self.integrity_passed,
            "support_passed": self.support_passed,
            "reason": self.reason,
        }


def _normalize_verbatim(text: str) -> str:
    """Fold case and collapse whitespace only; preserve every punctuation and operator intact."""
    return _WHITESPACE_RE.sub(" ", text.strip()).casefold()


def deterministic_conclusion_support_checker(
    claim_statement: str, verified_quote: str
) -> tuple[bool | None, str]:
    """Honest 3-state deterministic conclusion support check (zero lexical rule-stacking).

    Returns:
    - (False, "EMPTY_CLAIM_OR_QUOTE") when claim or quote is empty.
    - (True, "VERBATIM_SUPPORTED") strictly when normalized verbatim text matches.
    - (None, "CONCLUSION_SUPPORT_REQUIRES_INDEPENDENT_VERIFICATION") for any non-verbatim
      natural-language statement, deferring semantic entailment to an independent verifier
      or human review (UNKNOWN) rather than guessing with keyword/regex heuristics.
    """
    claim = claim_statement.strip()
    quote = verified_quote.strip()
    if not claim or not quote:
        return False, "EMPTY_CLAIM_OR_QUOTE"
    if _normalize_verbatim(claim) == _normalize_verbatim(quote):
        return True, "VERBATIM_SUPPORTED"
    return None, "CONCLUSION_SUPPORT_REQUIRES_INDEPENDENT_VERIFICATION"


def verify_exact_utf8_span(
    source_text: str, byte_start: Any, byte_end: Any, quote: Any
) -> tuple[bool, str]:
    """Verify quote equals exact UTF-8 byte slice source_bytes[byte_start:byte_end]."""
    if (
        type(byte_start) is not int
        or type(byte_end) is not int
        or not isinstance(quote, str)
    ):
        return False, "INVALID_SPAN_TYPES"
    source_bytes = source_text.encode("utf-8")
    if byte_start < 0 or byte_end <= byte_start or byte_end > len(source_bytes):
        return False, "SPAN_OUT_OF_BOUNDS"
    span_bytes = source_bytes[byte_start:byte_end]
    try:
        span_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return False, "INVALID_UTF8_BOUNDARY"
    if span_bytes != quote.encode("utf-8"):
        return False, "EXACT_BYTE_MISMATCH"
    return True, "EXACT_BYTE_MATCH"


def _rate_str(ok: int, total: int) -> str:
    return str((Decimal(ok) / Decimal(total)).quantize(_SIX, rounding=ROUND_HALF_EVEN))


def _check_single_citation(
    *,
    claim_id: str,
    statement: str,
    claim: Mapping[str, Any],
    cit: Any,
    authorized_sources: Mapping[str, str],
    checker: Callable[[str, str], tuple[bool | None, str]],
) -> tuple[CitationCheckOutcome, str | None]:
    if not isinstance(cit, Mapping):
        return (
            CitationCheckOutcome(claim_id, "", False, False, False, "MALFORMED_CITATION"),
            f"{claim_id}:MALFORMED_CITATION",
        )
    source_id = str(cit.get("source_id") or "")
    if not source_id or source_id not in authorized_sources:
        return (
            CitationCheckOutcome(claim_id, source_id, False, False, False, "SOURCE_NOT_FOUND"),
            f"{claim_id}:SOURCE_NOT_FOUND:{source_id}",
        )
    source_text = authorized_sources[source_id]
    if not isinstance(source_text, str):
        return (
            CitationCheckOutcome(
                claim_id, source_id, False, False, False, "INVALID_SOURCE_CONTENT"
            ),
            f"{claim_id}:INVALID_SOURCE_CONTENT:{source_id}",
        )
    integrity_ok, integrity_reason = verify_exact_utf8_span(
        source_text, cit.get("byte_start"), cit.get("byte_end"), cit.get("quote")
    )
    if not integrity_ok:
        return (
            CitationCheckOutcome(claim_id, source_id, True, False, False, integrity_reason),
            f"{claim_id}:{integrity_reason}",
        )
    expected_val = claim.get("expected_claim_value")
    observed_val = claim.get("observed_claim_value")
    if expected_val is not None and observed_val is not None and expected_val != observed_val:
        return (
            CitationCheckOutcome(
                claim_id, source_id, True, True, False, "TRUE_QUOTE_WRONG_CONCLUSION"
            ),
            f"{claim_id}:TRUE_QUOTE_WRONG_CONCLUSION",
        )
    support_ok, support_reason = checker(statement, str(cit["quote"]))
    normalized_support: bool | None = None if support_ok is None else bool(support_ok)
    outcome = CitationCheckOutcome(
        claim_id=claim_id,
        source_id=source_id,
        existence_passed=True,
        integrity_passed=True,
        support_passed=normalized_support,
        reason=support_reason,
    )
    issue = None if normalized_support is True else f"{claim_id}:{support_reason}"
    return outcome, issue


def _empty_triplet_report(require_citations: bool, reason: str) -> dict[str, Any]:
    if require_citations:
        return {
            "existence_passed": False,
            "integrity_passed": False,
            "support_passed": False,
            "support_status": "CONTRADICTED",
            "unverified_support_count": 0,
            "all_passed": False,
            "total_citations": 0,
            "existence_rate": "0.000000",
            "integrity_rate": "0.000000",
            "support_rate": "0.000000",
            "checks": [],
            "failure_reasons": [reason],
        }
    return {
        "existence_passed": True,
        "integrity_passed": True,
        "support_passed": True,
        "support_status": "SUPPORTED",
        "unverified_support_count": 0,
        "all_passed": True,
        "total_citations": 0,
        "existence_rate": None,
        "integrity_rate": None,
        "support_rate": None,
        "checks": [],
        "failure_reasons": [],
    }


def _aggregate_checks(
    checks: Sequence[CitationCheckOutcome], failure_reasons: list[str]
) -> dict[str, Any]:
    total = len(checks)
    ex_ok = sum(1 for c in checks if c.existence_passed)
    int_ok = sum(1 for c in checks if c.integrity_passed)
    sup_ok = sum(1 for c in checks if c.support_passed is True)
    sup_failed = sum(1 for c in checks if c.support_passed is False)
    sup_unverified = sum(1 for c in checks if c.support_passed is None)

    existence_passed = ex_ok == total
    integrity_passed = int_ok == total
    if not existence_passed or not integrity_passed or sup_failed > 0:
        support_passed: bool | None = False
        support_status = "CONTRADICTED"
    elif sup_unverified > 0:
        support_passed = None
        support_status = "UNVERIFIED"
    else:
        support_passed = True
        support_status = "SUPPORTED"

    return {
        "existence_passed": existence_passed,
        "integrity_passed": integrity_passed,
        "support_passed": support_passed,
        "support_status": support_status,
        "unverified_support_count": sup_unverified,
        "all_passed": existence_passed and integrity_passed and support_passed is True,
        "total_citations": total,
        "existence_rate": _rate_str(ex_ok, total),
        "integrity_rate": _rate_str(int_ok, total),
        "support_rate": _rate_str(sup_ok, total),
        "checks": [c.to_dict() for c in checks],
        "failure_reasons": failure_reasons,
    }


def verify_citation_triplet(
    *,
    claims: Sequence[Mapping[str, Any]],
    authorized_sources: Mapping[str, str],
    entailment_checker: Callable[[str, str], tuple[bool | None, str]] | None = None,
    require_citations: bool = True,
) -> dict[str, Any]:
    """Independently verify all 3 citation dimensions for every claim.

    Ignores any Judge-supplied self-certification fields (such as 'supported' or 'verified').
    """
    if not claims:
        return _empty_triplet_report(require_citations, "NO_CLAIMS_PROVIDED")

    checker = entailment_checker or deterministic_conclusion_support_checker
    checks: list[CitationCheckOutcome] = []
    failure_reasons: list[str] = []

    for idx, claim in enumerate(claims):
        claim_id = f"claim-{idx + 1}"
        if not isinstance(claim, Mapping):
            checks.append(
                CitationCheckOutcome(claim_id, "", False, False, False, "MALFORMED_CLAIM")
            )
            failure_reasons.append(f"{claim_id}:MALFORMED_CLAIM")
            continue
        claim_id = str(claim.get("claim_id") or claim_id)
        statement = str(claim.get("statement") or "")
        citations = claim.get("citations")
        if not isinstance(citations, list) or not citations:
            if require_citations:
                checks.append(
                    CitationCheckOutcome(
                        claim_id, "", False, False, False, "MISSING_CITATION_FOR_CLAIM"
                    )
                )
                failure_reasons.append(f"{claim_id}:MISSING_CITATION_FOR_CLAIM")
            continue
        for cit in citations:
            outcome, issue = _check_single_citation(
                claim_id=claim_id,
                statement=statement,
                claim=claim,
                cit=cit,
                authorized_sources=authorized_sources,
                checker=checker,
            )
            checks.append(outcome)
            if issue is not None:
                failure_reasons.append(issue)

    if not checks:
        return _empty_triplet_report(require_citations, "NO_CITATIONS_VERIFIED")
    return _aggregate_checks(checks, failure_reasons)


def summarize_run_citations(
    case_citation_reports: Sequence[Mapping[str, Any] | None],
) -> dict[str, Any] | None:
    """Aggregate per-case Citation Triplet verification reports into run-level rates (F08).

    Includes both reports with verified citations and failed zero-citation reports so omitting
    citations on unfavorable cases never shrinks the denominator. Unverified support outcomes
    (support_passed is None) never count as passed and are surfaced via unverified_support_count.
    """
    reports = [
        r
        for r in case_citation_reports
        if isinstance(r, Mapping)
        and (int(r.get("total_citations") or 0) > 0 or r.get("all_passed") is False)
    ]
    if not reports:
        return None
    total_citations = 0
    ex_count = 0
    int_count = 0
    sup_count = 0
    sup_unverified = 0
    for r in reports:
        count = int(r.get("total_citations") or 0)
        if count <= 0:
            total_citations += 1
            continue
        total_citations += count
        for check in r.get("checks") or ():
            if not isinstance(check, Mapping):
                continue
            ex_ok = bool(check.get("existence_passed"))
            int_ok = bool(check.get("integrity_passed"))
            if ex_ok:
                ex_count += 1
            if int_ok:
                int_count += 1
            sup_val = check.get("support_passed")
            if sup_val is True:
                sup_count += 1
            elif sup_val is None and ex_ok and int_ok:
                sup_unverified += 1

    return {
        "cases_with_citations": len(reports),
        "total_citations": total_citations,
        "CitationExistenceRate": _rate_str(ex_count, total_citations),
        "CitationIntegrityRate": _rate_str(int_count, total_citations),
        "CitationSupportRate": _rate_str(sup_count, total_citations),
        "unverified_support_count": sup_unverified,
        "all_passed": ex_count == total_citations
        and int_count == total_citations
        and sup_count == total_citations,
    }


def citation_report_outcome(citation_verification: Mapping[str, Any] | None) -> str:
    """Authoritative 3-state interpretation of a stored citation verification report.

    Returns one of:
    - "NONE": no citation verification report is present.
    - "FAILED": existence, integrity, support, or overall check deterministically failed.
    - "UNVERIFIED": no deterministic failure, citations exist, and support is None (UNKNOWN).
    - "PASSED": all present citation checks passed.
    """
    if not isinstance(citation_verification, Mapping):
        return "NONE"
    support_val = citation_verification.get("support_passed")
    hard_failed = (
        citation_verification.get("existence_passed") is False
        or citation_verification.get("integrity_passed") is False
        or support_val is False
        or (citation_verification.get("all_passed") is False and support_val is not None)
    )
    if hard_failed:
        return "FAILED"
    if support_val is None and int(citation_verification.get("total_citations") or 0) > 0:
        return "UNVERIFIED"
    return "PASSED"
