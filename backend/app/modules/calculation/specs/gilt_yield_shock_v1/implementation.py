"""Production implementation of gilt_yield_shock_v1: reprice a conventional
gilt after a typed shock to its yield (TAL-GAP-002 §8 INT-03.3).

Method, nothing new: the baseline and the scenario are both priced with
gilt_price_yield_v1's golden-approved DMO dirty-price formula
(dirty_price_from_yield) on the SAME instrument inputs (coupon, schedule,
settlement), at the baseline yield and at the shocked yield. The exact
repricing is the result. Beside it, and labelled as approximations, the
first-order (modified duration) and second-order (duration + convexity)
estimates from gilt_risk_metrics_v1's closed-form measures at the baseline
yield, with their error against the exact repricing (§8 "Production
scope": "Duration/convexity approximations are separately labeled and
compared with exact repricing").

A shock is typed (§8 shocks[]): an operation, a value and its unit, each
checked before anything is priced, in this order:

1. UNIT_AMBIGUOUS - the unit must fit the operation: add takes "bp" or
   "pct", set takes "pct", multiply takes "x". A bare "1" is refused,
   never guessed as 1 bp, 1% or 100%.
2. INVALID_DOMAIN - the shocked yield must keep the formula's discount
   factor 1/(1 + y/f) defined and positive (y/f > -1).
3. OUT_OF_RANGE - the shock and the shocked yield must stay inside the
   spec's domain of validity (ALLOWED_* below): this is a tool for
   plausible rate moves, not for pricing at any number.

Scope: conventional gilts, regular settlements - exactly gilt_price_yield_
v1's own scope. Index-linked, callable or derivative instruments are not
extended to (§8). All arithmetic runs at 50 significant digits.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, localcontext

from app.modules.calculation.specs.gilt_price_yield_v1.implementation import (
    ConventionalGiltInputs,
    dirty_price_from_yield,
)
from app.modules.calculation.specs.gilt_risk_metrics_v1.implementation import (
    compute_risk_metrics,
)

_PRECISION = 50

OPERATION_ADD = "add"
OPERATION_SET = "set"
OPERATION_MULTIPLY = "multiply"
UNIT_BP = "bp"
UNIT_PCT = "pct"
UNIT_FACTOR = "x"

#: Which units each operation accepts. Anything else is UNIT_AMBIGUOUS.
UNITS_BY_OPERATION: dict[str, frozenset[str]] = {
    OPERATION_ADD: frozenset({UNIT_BP, UNIT_PCT}),
    OPERATION_SET: frozenset({UNIT_PCT}),
    OPERATION_MULTIPLY: frozenset({UNIT_FACTOR}),
}

#: Domain of validity. A move of more than 500 bp, a yield outside -1% to
#: 20%, or a factor outside (0, 3] is OUT_OF_RANGE.
ALLOWED_ADD_MAGNITUDE = Decimal("0.05")
ALLOWED_YIELD_MIN = Decimal("-0.01")
ALLOWED_YIELD_MAX = Decimal("0.20")
ALLOWED_FACTOR_MAX = Decimal("3")

UNIT_AMBIGUOUS = "UNIT_AMBIGUOUS"
INVALID_DOMAIN = "INVALID_DOMAIN"
OUT_OF_RANGE = "OUT_OF_RANGE"


class ShockRejected(ValueError):
    def __init__(self, reason_code: str, detail: str) -> None:
        super().__init__(f"{reason_code}: {detail}")
        self.reason_code = reason_code
        self.detail = detail


@dataclass(frozen=True)
class YieldShock:
    operation: str
    value: Decimal
    unit: str | None


@dataclass(frozen=True)
class ScenarioResult:
    baseline_yield: Decimal  # decimal, e.g. 0.045
    scenario_yield: Decimal
    baseline_dirty_price: Decimal
    scenario_dirty_price: Decimal
    absolute_change: Decimal  # scenario - baseline, per 100 nominal
    relative_change_pct: Decimal  # absolute / baseline * 100
    duration_estimate: Decimal  # first-order estimate of the change
    duration_convexity_estimate: Decimal  # second-order estimate of the change
    duration_estimate_error: Decimal  # estimate - exact change
    duration_convexity_estimate_error: Decimal


def shocked_yield(baseline_yield: Decimal, shock: YieldShock, *, coupons_per_year: int) -> Decimal:
    """The yield after the shock, or ShockRejected (module docstring)."""
    with localcontext() as ctx:
        ctx.prec = _PRECISION
        allowed = UNITS_BY_OPERATION.get(shock.operation)
        if allowed is None:
            raise ShockRejected(UNIT_AMBIGUOUS, f"unknown operation {shock.operation!r}")
        if shock.unit not in allowed:
            raise ShockRejected(
                UNIT_AMBIGUOUS,
                f"{shock.operation} needs a unit of {', '.join(sorted(allowed))}; "
                f"got {shock.unit or 'none'}",
            )

        if shock.operation == OPERATION_ADD:
            move = shock.value / (10000 if shock.unit == UNIT_BP else 100)
            target = baseline_yield + move
        elif shock.operation == OPERATION_SET:
            move = None
            target = shock.value / 100
        else:
            move = None
            target = baseline_yield * shock.value

        if 1 + target / coupons_per_year <= 0:
            raise ShockRejected(
                INVALID_DOMAIN,
                "the shocked yield leaves the price formula's discount factor undefined",
            )
        if move is not None and abs(move) > ALLOWED_ADD_MAGNITUDE:
            raise ShockRejected(OUT_OF_RANGE, "a yield move may be at most 500 bp either way")
        if shock.operation == OPERATION_MULTIPLY and not 0 < shock.value <= ALLOWED_FACTOR_MAX:
            raise ShockRejected(OUT_OF_RANGE, "a yield factor must be above 0 and at most 3")
        if not ALLOWED_YIELD_MIN <= target <= ALLOWED_YIELD_MAX:
            raise ShockRejected(OUT_OF_RANGE, "the shocked yield must be between -1% and 20%")
        return target


def compute_scenario(
    inputs: ConventionalGiltInputs, baseline_yield: Decimal, shock: YieldShock
) -> ScenarioResult:
    with localcontext() as ctx:
        ctx.prec = _PRECISION
        y1 = shocked_yield(baseline_yield, shock, coupons_per_year=inputs.coupons_per_year)
        p0 = dirty_price_from_yield(inputs, baseline_yield)
        p1 = dirty_price_from_yield(inputs, y1)
        change = p1 - p0

        metrics = compute_risk_metrics(inputs, baseline_yield)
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
