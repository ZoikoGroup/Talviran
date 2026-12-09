"""Second implementation of treasury_risk_metrics_v1, for validation only
(FIN-001's dual-implementation gate; TAL-FI-GILT-001 §5.1: finite
differences validate, they are not the production path).

Shares no calculation code with implementation.py: the price is summed
from per-cash-flow present values written out afresh (each discounted to
the next coupon date, then the part-period with simple interest), the
yield is solved by secant iteration rather than bisection, and every risk
measure is a central finite difference of that price function rather than
a derivative worked out by hand. A wrong sign, off-by-one or wrong
time-weighting in either shows up as a disagreement.

Honest limitation, as for the gilt specs' shadows: both were written by
the same author in one session.
"""

from decimal import Decimal, localcontext

from app.modules.calculation.specs.treasury_risk_metrics_v1.implementation import (
    BUMP_SIZE,
    TreasuryBondInputs,
    TreasuryRiskMetrics,
)

_PRECISION = 50


def dirty_price_from_yield(inputs: TreasuryBondInputs, yield_decimal: Decimal) -> Decimal:
    with localcontext() as ctx:
        ctx.prec = _PRECISION
        half_coupon = inputs.coupon_per_100 / 2
        per_period = 1 + yield_decimal / 2
        at_next_coupon = Decimal(0)
        for period in range(inputs.coupons_remaining):
            amount = half_coupon + (100 if period == inputs.coupons_remaining - 1 else 0)
            at_next_coupon += amount / per_period**period
        fraction = Decimal(inputs.days_to_next_coupon) / Decimal(inputs.days_in_coupon_period)
        return at_next_coupon / (1 + fraction * yield_decimal / 2)


def yield_from_price(inputs: TreasuryBondInputs, dirty_price: Decimal) -> Decimal:
    with localcontext() as ctx:
        ctx.prec = _PRECISION
        y0, y1 = Decimal("0.03"), Decimal("0.06")
        f0 = dirty_price_from_yield(inputs, y0) - dirty_price
        for _ in range(200):
            f1 = dirty_price_from_yield(inputs, y1) - dirty_price
            if f1 == 0 or f1 == f0:
                return y1
            y0, y1, f0 = y1, y1 - f1 * (y1 - y0) / (f1 - f0), f1
            if abs(y1 - y0) < Decimal("1E-35"):
                return y1
        raise ValueError(f"secant solve did not converge for price {dirty_price}")


def compute_risk_metrics(inputs: TreasuryBondInputs, dirty_price: Decimal) -> TreasuryRiskMetrics:
    with localcontext() as ctx:
        ctx.prec = _PRECISION
        y = yield_from_price(inputs, dirty_price)
        price = dirty_price_from_yield(inputs, y)
        down = dirty_price_from_yield(inputs, y - BUMP_SIZE)
        up = dirty_price_from_yield(inputs, y + BUMP_SIZE)
        slope = (up - down) / (2 * BUMP_SIZE)
        curvature = (up - 2 * price + down) / BUMP_SIZE**2
        modified = -slope / price
        return TreasuryRiskMetrics(
            yield_decimal=y,
            macaulay_duration=modified * (1 + y / 2),
            modified_duration=modified,
            dv01=(down - up) / 2,
            convexity=curvature / price,
        )
