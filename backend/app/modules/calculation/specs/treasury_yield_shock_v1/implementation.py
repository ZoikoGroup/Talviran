"""Production implementation of treasury_yield_shock_v1: reprice a
fixed-coupon US Treasury Note or Bond after a typed shock to its yield
(TAL-GAP-002 §8 INT-03.3).

Method, nothing new: the baseline and the scenario are both priced with
treasury_risk_metrics_v1's golden-approved Appendix B dirty-price formula
(dirty_price_from_yield) on the SAME inputs (coupon, coupon schedule,
settlement), at the baseline yield and at the shocked yield. The exact
repricing is the result. Beside it, labelled as approximations, the
first-order (modified duration) and second-order (duration + convexity)
estimates from treasury_risk_metrics_v1's closed-form measures at the
baseline yield, with their error against the exact repricing.

The shock and its checks are gilt_yield_shock_v1's, unchanged
(shocked_yield: UNIT_AMBIGUOUS, then INVALID_DOMAIN, then OUT_OF_RANGE),
with two coupons a year. The Appendix B formula's part-period factor
1 + (r/s) y/2 stays positive whenever 1 + y/2 does, since r <= s, so the
same domain check covers both of its discount factors.

Scope: Notes and Bonds only - treasury_risk_metrics_v1's own scope. TIPS,
FRNs and Bills are not extended to. All arithmetic runs at 50 significant
digits.
"""

from __future__ import annotations

from decimal import Decimal, localcontext

from app.modules.calculation.specs.gilt_yield_shock_v1.implementation import (
    ScenarioResult,
    YieldShock,
    shocked_yield,
)
from app.modules.calculation.specs.treasury_risk_metrics_v1.implementation import (
    COUPONS_PER_YEAR,
    TreasuryBondInputs,
    compute_risk_metrics,
    dirty_price_from_yield,
)

_PRECISION = 50


def compute_scenario(
    inputs: TreasuryBondInputs, baseline_yield: Decimal, shock: YieldShock
) -> ScenarioResult:
    with localcontext() as ctx:
        ctx.prec = _PRECISION
        y1 = shocked_yield(baseline_yield, shock, coupons_per_year=COUPONS_PER_YEAR)
        p0 = dirty_price_from_yield(inputs, baseline_yield)
        p1 = dirty_price_from_yield(inputs, y1)
        change = p1 - p0

        # The closed-form measures at the baseline: compute_risk_metrics
        # solves the yield back from p0 (to 1e-30), so they are taken at
        # the baseline yield itself.
        metrics = compute_risk_metrics(inputs, p0)
        dy = y1 - baseline_yield
        first = -metrics.modified_duration * p0 * dy
        second = first + metrics.convexity * p0 * dy * dy / 2

        return ScenarioResult(
            baseline_yield=baseline_yield,
            scenario_yield=y1,
            baseline_dirty_price=p0,
            scenario_dirty_price=p1,
            absolute_change=change,
            relative_change_pct=change / p0 * 100,
            duration_estimate=first,
            duration_convexity_estimate=second,
            duration_estimate_error=first - change,
            duration_convexity_estimate_error=second - change,
        )
