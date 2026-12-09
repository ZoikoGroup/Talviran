"""Conventional-gilt yield, duration, DV01 and convexity from Talvrin's own
curve-based model price (gilt_price_from_curve_v1) - a MODEL ESTIMATE, not
a market figure, and always labelled so.

Why it exists: gilt_risk_metrics_v1 computes the same measures from an
observed Tradeweb close, and Talvrin has no licence to use that commercially
(decided 2026-12-08; see the Tradeweb licensing note). Until a licence
exists, this spec gives gilts duration and DV01 from the one gilt price
Talvrin may use - the model price off the BoE curve. When a licence
arrives, gilt_risk_metrics_v1 takes over and only the price source changes.

Method, nothing new: the model clean price plus accrued interest is turned
into a yield with the DMO price/yield formula (gilt_price_yield_v1), and
the measures are gilt_risk_metrics_v1's closed-form derivatives at that
yield. Settlement is the curve date, cum-dividend - the same assumption the
model price itself makes (gilt_price_from_curve_v1 prices every cash flow
including the next coupon), so price and measures describe the same bond.

Exactness check (golden test): on a flat curve at rate y, the model price
equals the DMO price at yield y, so every measure here must equal
gilt_risk_metrics_v1's at y.
"""

import datetime as dt
from dataclasses import dataclass
from decimal import Decimal, localcontext

from app.modules.calculation.specs.gilt_price_yield_v1.implementation import (
    ConventionalGiltInputs,
    accrued_interest,
    yield_from_price,
)
from app.modules.calculation.specs.gilt_price_yield_v1.schedule import (
    standard_inputs_from_dates,
)
from app.modules.calculation.specs.gilt_risk_metrics_v1.implementation import (
    RiskMetrics,
    compute_risk_metrics,
)

_PRECISION = 50


@dataclass(frozen=True)
class ModelRiskMetrics:
    inputs: ConventionalGiltInputs
    accrued_interest: Decimal
    dirty_price: Decimal
    yield_decimal: Decimal
    metrics: RiskMetrics


def inputs_and_accrued(
    *, coupon_per_100: Decimal, maturity_date: dt.date, settlement_date: dt.date
) -> tuple[ConventionalGiltInputs, Decimal]:
    inputs = standard_inputs_from_dates(
        coupon_per_100=coupon_per_100, maturity_date=maturity_date, settlement_date=settlement_date
    )
    accrued = accrued_interest(
        next_cash_flow=inputs.next_cash_flow,
        days_since_previous_quasi_coupon=(
            inputs.days_in_quasi_coupon_period - inputs.days_to_next_quasi_coupon
        ),
        days_in_quasi_coupon_period=inputs.days_in_quasi_coupon_period,
        settled_on_or_before_ex_dividend=True,
    )
    return inputs, accrued


def compute_model_risk_metrics(
    *,
    coupon_per_100: Decimal,
    maturity_date: dt.date,
    settlement_date: dt.date,
    model_clean_price: Decimal,
) -> ModelRiskMetrics:
    with localcontext() as ctx:
        ctx.prec = _PRECISION
        inputs, accrued = inputs_and_accrued(
            coupon_per_100=coupon_per_100,
            maturity_date=maturity_date,
            settlement_date=settlement_date,
        )
        dirty = model_clean_price + accrued
        y = yield_from_price(inputs, dirty)
        return ModelRiskMetrics(
            inputs=inputs,
            accrued_interest=accrued,
            dirty_price=dirty,
            yield_decimal=y,
            metrics=compute_risk_metrics(inputs, y),
        )
