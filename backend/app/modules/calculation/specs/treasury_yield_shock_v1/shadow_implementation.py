"""Second, independently-derived implementation of treasury_yield_shock_v1 -
validation only (FIN-001's dual-implementation gate).

It shares no calculation with implementation.py:

- prices by summing each cash flow's present value (treasury_risk_
  metrics_v1's shadow pricer), not the production A(y)/D(y) form;
- turns the shock into a yield in basis points (gilt_yield_shock_v1's
  shadow arithmetic), not production's decimal arithmetic;
- takes duration and convexity by central finite differences around the
  baseline yield, not closed-form derivatives.

Shared on purpose: the shock's types and reason codes (data, not
calculation), so both implementations are tested against the same rules.

Honest limitation, as for the other specs' shadows: both implementations
were written by the same author in the same session.
"""

from __future__ import annotations

from decimal import Decimal, localcontext

from app.modules.calculation.specs.gilt_yield_shock_v1.implementation import (
    ScenarioResult,
    YieldShock,
)
from app.modules.calculation.specs.gilt_yield_shock_v1.shadow_implementation import (
    shocked_yield,
)
from app.modules.calculation.specs.treasury_risk_metrics_v1.implementation import (
    TreasuryBondInputs,
)
from app.modules.calculation.specs.treasury_risk_metrics_v1.shadow_implementation import (
    dirty_price_from_yield as cash_flow_price,
)

_PRECISION = 50
_BUMP = Decimal("0.0001")  # 1 bp, for the finite differences


def compute_scenario(
    inputs: TreasuryBondInputs, baseline_yield: Decimal, shock: YieldShock
) -> ScenarioResult:
    with localcontext() as ctx:
        ctx.prec = _PRECISION
        y0 = baseline_yield
        y1 = shocked_yield(y0, shock, coupons_per_year=2)
        p0 = cash_flow_price(inputs, y0)
        p1 = cash_flow_price(inputs, y1)
        up = cash_flow_price(inputs, y0 + _BUMP)
        down = cash_flow_price(inputs, y0 - _BUMP)

        slope = (up - down) / (2 * _BUMP)
        curvature = (up - 2 * p0 + down) / (_BUMP * _BUMP)
        dy = y1 - y0
        exact = p1 - p0
        first = slope * dy
        second = first + curvature * dy * dy / 2
        return ScenarioResult(
            baseline_yield=y0,
            scenario_yield=y1,
            baseline_dirty_price=p0,
            scenario_dirty_price=p1,
            absolute_change=exact,
            relative_change_pct=exact * 100 / p0,
            duration_estimate=first,
            duration_convexity_estimate=second,
            duration_estimate_error=first - exact,
            duration_convexity_estimate_error=second - exact,
        )
