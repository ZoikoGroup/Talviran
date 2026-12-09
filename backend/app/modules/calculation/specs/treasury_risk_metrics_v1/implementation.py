"""Production implementation: yield, Macaulay duration, modified duration,
DV01 and convexity of a fixed-coupon US Treasury Note or Bond from an
observed clean price (FedInvest end-of-day, see
market/connectors/treasury_fedinvest/).

Pricing convention: the US Treasury's own, 31 CFR Part 356 Appendix B -
the formula TreasuryDirect uses to turn an auction's high yield into its
published price. The part-period to the next coupon is discounted with
simple interest; whole periods after it compound semi-annually:

    A(y)  = sum_{k=0}^{m-1} CF_k * v^k          value at the next coupon date
    P(y)  = A(y) / (1 + (r/s) * y/2)            dirty price at settlement
    v     = 1 / (1 + y/2)

CF_k are the coupons (c/2) from the next coupon date to maturity, plus 100
at maturity; r = days settlement -> next coupon, s = days in that coupon
period (actual/actual). With one cash flow left this is the Appendix's
simple-interest final-period formula. Checked on 2026-12-08: from each
published high yield it reproduces the published price of all 92 fixed-rate
Note and Bond auctions of the past year to the price's 6 decimals (golden/
v1/corpus.json holds a sample). Gilts' DMO formula compounds the
part-period instead; the two differ by under 0.001% in yield.

Risk measures are closed-form derivatives of that same P(y), the method
gilt_risk_metrics_v1 settled on (TAL-FI-GILT-001 §5.1: analytic in
production, finite differences for validation only):

    dv^k/dy = -(k/2) v^(k+1)
    A'  = -(1/2) sum k CF_k v^(k+1)            A'' = (1/4) sum k(k+1) CF_k v^(k+2)
    D   = 1 + (r/s) y/2,  D' = (r/s)/2
    P'  = A'/D - A D'/D^2
    P'' = A''/D - 2 A' D'/D^2 + 2 A D'^2/D^3

    modified duration = -P'/P            Macaulay duration = modified * (1 + y/2)
    DV01 = modified * P * 0.0001         convexity = P''/P

DV01 is per 100 of face value, in the price's own currency (USD).
"""

import datetime as dt
from dataclasses import dataclass
from decimal import Decimal, localcontext

from app.modules.calculation.specs.gilt_price_yield_v1.schedule import timeline_for_settlement

_PRECISION = 50
COUPONS_PER_YEAR = 2
BUMP_SIZE = Decimal("0.0001")
_YIELD_LOW = Decimal("-0.05")
_YIELD_HIGH = Decimal("0.50")
_SOLVE_TOLERANCE = Decimal("1E-30")
_MAX_ITERATIONS = 400


@dataclass(frozen=True)
class TreasuryBondInputs:
    coupon_per_100: Decimal  # annual coupon, e.g. 4.375
    days_to_next_coupon: int  # r
    days_in_coupon_period: int  # s
    coupons_remaining: int  # m: next coupon date to maturity, inclusive


@dataclass(frozen=True)
class TreasuryRiskMetrics:
    yield_decimal: Decimal
    macaulay_duration: Decimal  # years
    modified_duration: Decimal  # years
    dv01: Decimal  # USD per 100 face, per 1bp
    convexity: Decimal  # years^2


def inputs_from_dates(
    *, coupon_per_100: Decimal, maturity_date: dt.date, settlement_date: dt.date
) -> TreasuryBondInputs:
    """Coupon dates count back from maturity under the US Treasury
    end-of-month rule (schedule.py)."""
    timeline = timeline_for_settlement(
        maturity_date=maturity_date, settlement_date=settlement_date, end_of_month=True
    )
    return TreasuryBondInputs(
        coupon_per_100=coupon_per_100,
        days_to_next_coupon=(timeline.next_quasi_coupon_date - settlement_date).days,
        days_in_coupon_period=(
            timeline.next_quasi_coupon_date - timeline.previous_quasi_coupon_date
        ).days,
        coupons_remaining=len(timeline.remaining_quasi_coupon_dates),
    )


def accrued_interest(inputs: TreasuryBondInputs) -> Decimal:
    """Actual/actual: the elapsed share of the current half-year coupon."""
    with localcontext() as ctx:
        ctx.prec = _PRECISION
        elapsed = inputs.days_in_coupon_period - inputs.days_to_next_coupon
        return (
            Decimal(elapsed)
            / Decimal(inputs.days_in_coupon_period)
            * inputs.coupon_per_100
            / COUPONS_PER_YEAR
        )


def _cash_flows(inputs: TreasuryBondInputs) -> list[Decimal]:
    coupon = inputs.coupon_per_100 / COUPONS_PER_YEAR
    flows = [coupon] * inputs.coupons_remaining
    flows[-1] += 100
    return flows


def _parts(inputs: TreasuryBondInputs, y: Decimal) -> tuple[Decimal, Decimal, Decimal, Decimal]:
    """A, A', A'', and D for yield y."""
    v = 1 / (1 + y / COUPONS_PER_YEAR)
    a = a1 = a2 = Decimal(0)
    for k, flow in enumerate(_cash_flows(inputs)):
        a += flow * v**k
        a1 -= Decimal(k) / 2 * flow * v ** (k + 1)
        a2 += Decimal(k * (k + 1)) / 4 * flow * v ** (k + 2)
    stub = Decimal(inputs.days_to_next_coupon) / Decimal(inputs.days_in_coupon_period)
    d = 1 + stub * y / COUPONS_PER_YEAR
    return a, a1, a2, d


def dirty_price_from_yield(inputs: TreasuryBondInputs, yield_decimal: Decimal) -> Decimal:
    with localcontext() as ctx:
        ctx.prec = _PRECISION
        a, _, _, d = _parts(inputs, yield_decimal)
        return a / d


def yield_from_price(inputs: TreasuryBondInputs, dirty_price: Decimal) -> Decimal:
    """Bisection: P(y) falls as y rises, so a wide fixed bracket is safe
    and deterministic."""
    with localcontext() as ctx:
        ctx.prec = _PRECISION
        low, high = _YIELD_LOW, _YIELD_HIGH
        if not (
            dirty_price_from_yield(inputs, high)
            <= dirty_price
            <= dirty_price_from_yield(inputs, low)
        ):
            raise ValueError(
                f"price {dirty_price} is outside the solvable range for yields "
                f"{_YIELD_LOW}..{_YIELD_HIGH}"
            )
        for _ in range(_MAX_ITERATIONS):
            mid = (low + high) / 2
            price = dirty_price_from_yield(inputs, mid)
            if abs(price - dirty_price) < _SOLVE_TOLERANCE:
                return mid
            if price > dirty_price:
                low = mid
            else:
                high = mid
        return (low + high) / 2


def compute_risk_metrics(inputs: TreasuryBondInputs, dirty_price: Decimal) -> TreasuryRiskMetrics:
    with localcontext() as ctx:
        ctx.prec = _PRECISION
        y = yield_from_price(inputs, dirty_price)
        a, a1, a2, d = _parts(inputs, y)
        d1 = Decimal(inputs.days_to_next_coupon) / Decimal(inputs.days_in_coupon_period) / 2
        price = a / d
        first = a1 / d - a * d1 / d**2
        second = a2 / d - 2 * a1 * d1 / d**2 + 2 * a * d1**2 / d**3
        modified = -first / price
        return TreasuryRiskMetrics(
            yield_decimal=y,
            macaulay_duration=modified * (1 + y / COUPONS_PER_YEAR),
            modified_duration=modified,
            dv01=modified * price * BUMP_SIZE,
            convexity=second / price,
        )
