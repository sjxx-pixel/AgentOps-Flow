"""Deterministic UTF-8 byte-span verification and 3-state citation outcome helper.

Preserves pure deterministic evidence checks without lexical/domain semantic rule-stacking:
1. `verify_exact_utf8_span`: verifies quoted text matches exact UTF-8 byte slice
   `source_bytes[byte_start:byte_end]` on valid UTF-8 codepoint boundaries.
2. `citation_report_outcome`: authoritative 3-state interpretation (`NONE`, `FAILED`,
   `UNVERIFIED`, `PASSED`) of a stored citation verification report.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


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
