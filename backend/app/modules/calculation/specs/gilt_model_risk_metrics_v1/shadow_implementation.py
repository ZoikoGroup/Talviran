"""Validation-only second path for gilt_model_risk_metrics_v1: solves the
yield by secant iteration against gilt_price_yield_v1's independent shadow
price formula, then takes gilt_risk_metrics_v1's finite-difference shadow
measures. Shares no solver or derivative code with implementation.py.
Same honest limitation as the other gilt shadows: one author, one session.
"""

import datetime as dt
from decimal import Decimal, localcontext

from app.modules.calculation.specs.gilt_model_risk_metrics_v1.implementation import (
    inputs_and_accrued,
)
from app.modules.calculation.specs.gilt_price_yield_v1.shadow_implementation import (
    dirty_price_from_yield,
)
from app.modules.calculation.specs.gilt_risk_metrics_v1.implementation import RiskMetrics
from app.modules.calculation.specs.gilt_risk_metrics_v1.shadow_implementation import (
    compute_risk_metrics,
)

_PRECISION = 50


def compute_model_risk_metrics(
    *,
    coupon_per_100: Decimal,
    maturity_date: dt.date,
    settlement_date: dt.date,
    model_clean_price: Decimal,
) -> tuple[Decimal, RiskMetrics]:
    """(yield, measures)."""
    with localcontext() as ctx:
        ctx.prec = _PRECISION
        inputs, accrued = inputs_and_accrued(
            coupon_per_100=coupon_per_100,
            maturity_date=maturity_date,
            settlement_date=settlement_date,
        )
        target = model_clean_price + accrued
        y0, y1 = Decimal("0.02"), Decimal("0.07")
        f0 = dirty_price_from_yield(inputs, y0) - target
        for _ in range(200):
            f1 = dirty_price_from_yield(inputs, y1) - target
            if f1 == 0 or f1 == f0:
                break
            y0, y1, f0 = y1, y1 - f1 * (y1 - y0) / (f1 - f0), f1
            if abs(y1 - y0) < Decimal("1E-35"):
                break
        return y1, compute_risk_metrics(inputs, y1)
