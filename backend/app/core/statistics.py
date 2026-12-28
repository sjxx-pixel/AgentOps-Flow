"""Exact pure-Python statistical primitives for metric honesty."""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal, ROUND_HALF_EVEN
import math

SIX_PLACES = Decimal("0.000001")


def quantize_six(value: Decimal) -> Decimal:
    return value.quantize(SIX_PLACES, rounding=ROUND_HALF_EVEN)


def nearest_rank_percentile(values: Sequence[Decimal], pct: int) -> str | None:
    """Compute exact nearest-rank percentile: index = ceil(pct * n / 100) - 1."""
    if not values:
        return None
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, math.ceil(pct * len(ordered) / 100) - 1))
    return str(quantize_six(ordered[idx]))
