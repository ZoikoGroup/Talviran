"""Second, independently-derived implementation of gilt_yield_shock_v1 -
validation only (FIN-001's dual-implementation gate).

It shares no calculation with implementation.py:

- prices by explicitly discounting each cash flow (gilt_price_yield_v1's
  shadow pricer), not the DMO closed form;
- turns the shock into a yield in basis points, by its own arithmetic;
- takes duration and convexity by central finite differences around the
  baseline yield, not gilt_risk_metrics_v1's closed forms.

Shared on purpose: the shock's types and the reason codes (data, not
calculation), so both implementations are tested against the same rules.

Honest limitation, as for the other specs' shadows: both implementations
were written by the same author in the same session. This catches
transcription and sign errors, not a misunderstanding shared by both.
"""

from __future__ import annotations

from decimal import Decimal, localcontext

from app.modules.calculation.specs.gilt_price_yield_v1.implementation import (
    ConventionalGiltInputs,
)
from app.modules.calculation.specs.gilt_price_yield_v1.shadow_implementation import (
    dirty_price_from_yield as cash_flow_price,
)
from app.modules.calculation.specs.gilt_yield_shock_v1.implementation import (
    INVALID_DOMAIN,
    OPERATION_ADD,
    OPERATION_MULTIPLY,
    OPERATION_SET,
    OUT_OF_RANGE,
    UNIT_AMBIGUOUS,
    UNIT_BP,
    UNIT_FACTOR,
    UNIT_PCT,
    ScenarioResult,
    ShockRejected,
    YieldShock,
)

_PRECISION = 50
_BUMP = Decimal("0.0001")  # 1 bp, for the finite differences


def _target_bp(baseline_bp: Decimal, shock: YieldShock) -> tuple[Decimal, Decimal | None]:
    """The shocked yield in basis points, and the move in bp for an add."""
    op, unit, value = shock.operation, shock.unit, shock.value
    if op == OPERATION_ADD and unit == UNIT_BP:
        return baseline_bp + value, value
    if op == OPERATION_ADD and unit == UNIT_PCT:
        return baseline_bp + value * 100, value * 100
    if op == OPERATION_SET and unit == UNIT_PCT:
        return value * 100, None
    if op == OPERATION_MULTIPLY and unit == UNIT_FACTOR:
        return baseline_bp * value, None
    raise ShockRejected(UNIT_AMBIGUOUS, f"{op} with unit {unit!r}")


def shocked_yield(baseline_yield: Decimal, shock: YieldShock, *, coupons_per_year: int) -> Decimal:
    with localcontext() as ctx:
        ctx.prec = _PRECISION
        target_bp, move_bp = _target_bp(baseline_yield * 10000, shock)
        # discount factor 1/(1 + y/f) needs y > -f (in bp: > -10000 f)
        if target_bp <= -10000 * coupons_per_year:
            raise ShockRejected(INVALID_DOMAIN, "discount factor undefined")
        if move_bp is not None and not -500 <= move_bp <= 500:
            raise ShockRejected(OUT_OF_RANGE, "move over 500 bp")
        if shock.operation == OPERATION_MULTIPLY and not (
            shock.value > 0 and shock.value <= 3
        ):
            raise ShockRejected(OUT_OF_RANGE, "factor outside (0, 3]")
        if not -100 <= target_bp <= 2000:
            raise ShockRejected(OUT_OF_RANGE, "yield outside -1%..20%")
        return target_bp / 10000


def compute_scenario(
    inputs: ConventionalGiltInputs, baseline_yield: Decimal, shock: YieldShock
) -> ScenarioResult:
    with localcontext() as ctx:
        ctx.prec = _PRECISION
        y0 = baseline_yield
        y1 = shocked_yield(y0, shock, coupons_per_year=inputs.coupons_per_year)
        p0 = cash_flow_price(inputs, y0)
        p1 = cash_flow_price(inputs, y1)
        up = cash_flow_price(inputs, y0 + _BUMP)
        down = cash_flow_price(inputs, y0 - _BUMP)

        slope = (up - down) / (2 * _BUMP)  # dP/dy
        curvature = (up - 2 * p0 + down) / (_BUMP * _BUMP)  # d2P/dy2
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
