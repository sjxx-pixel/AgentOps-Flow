"""Exact pure-Python statistical primitives for calibration and metric honesty."""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal, ROUND_HALF_EVEN, localcontext
import math

SIX_PLACES = Decimal("0.000001")
CLOPPER_PEARSON_METHOD = "CLOPPER_PEARSON_ONE_SIDED_EXACT_V1"
MAX_VERIFIED_BINOMIAL_N = 1_000_000
MIN_VERIFIED_ALPHA = Decimal("0.000000001")
MAX_VERIFIED_ALPHA = Decimal("0.5")


def quantize_six(value: Decimal) -> Decimal:
    return value.quantize(SIX_PLACES, rounding=ROUND_HALF_EVEN)


def nearest_rank_percentile(values: Sequence[Decimal], pct: int) -> str | None:
    """Compute exact nearest-rank percentile: index = ceil(pct * n / 100) - 1."""
    if not values:
        return None
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, math.ceil(pct * len(ordered) / 100) - 1))
    return str(quantize_six(ordered[idx]))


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
    """Exact one-sided (1 - alpha) Clopper-Pearson upper bound U_{1-alpha}(k, n).

    For k=0: U_{0.95}(0, 58) = 0.050341... > 0.05; U_{0.95}(0, 59) = 0.049510... <= 0.05.
    For k=0: U_{0.95}(0, 298) = 0.010002... > 0.01; U_{0.95}(0, 299) = 0.009969... <= 0.01.
    """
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
        raise ArithmeticError(
            f"Clopper-Pearson upper bound underflowed for k={k}, n={n}"
        )
    return Decimal(f"{est:.15f}")


def clopper_pearson_upper(
    k: int, n: int, alpha: Decimal = Decimal("0.05")
) -> Decimal:
    """Quantized 6-decimal representation of the exact one-sided Clopper-Pearson upper bound."""
    return quantize_six(clopper_pearson_upper_exact(k, n, alpha=alpha))


def min_zero_error_samples(
    max_fpr_upper: Decimal, alpha: Decimal = Decimal("0.05")
) -> int:
    """Smallest integer n where U_{1-alpha}(0, n) <= max_fpr_upper."""
    if max_fpr_upper <= 0 or max_fpr_upper >= 1:
        raise ValueError("max_fpr_upper must be in (0, 1)")
    with localcontext() as ctx:
        ctx.prec = 50
        # 1 - alpha^(1/n) <= p  <=>  n >= ln(alpha) / ln(1 - p)
        needed = alpha.ln() / (Decimal("1") - max_fpr_upper).ln()
        n = int(math.ceil(float(needed)))
        while n > 1 and clopper_pearson_upper_exact(0, n - 1, alpha=alpha) <= max_fpr_upper:
            n -= 1
        while clopper_pearson_upper_exact(0, n, alpha=alpha) > max_fpr_upper:
            n += 1
        return n
