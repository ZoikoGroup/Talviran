"""Runs gilt_yield_shock_v1 for one gilt and one typed shock, and stores the
result as a SCENARIO CalculationResult (plan item 2.2, TAL-GAP-002 §8).

Baseline (§8 baseline_ref): the gilt's newest ACTIVE GILT_MODEL_RISK_METRICS
result - the one gilt price Talvrin may use until a market-price licence
exists (gilt_model_risk_metrics_v1). Its stored terms, settlement date and
yield are rebuilt into the same DMO inputs, and the rebuilt price must
match the baseline's own stored dirty price before anything is shocked: a
baseline that cannot be reproduced is refused, never patched.

The result is stored as GILT_YIELD_SHOCK_SCENARIO by
yield_shock_scenario.store_scenario, which never overwrites anything and
keeps the baseline's lineage (the reference-terms fact).
"""

from __future__ import annotations

import datetime as dt
import uuid
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.calculation.models import CalculationResult
from app.modules.calculation.pipeline.gilt_model_risk_metrics_pricing import (
    METRIC_GILT_MODEL_RISK_METRICS,
)
from app.modules.calculation.pipeline.yield_shock_scenario import (
    BASELINE_INCONSISTENT,
    BASELINE_TOLERANCE,
    METHOD_UNAPPROVED,
    NO_BASELINE,
    ScenarioComputed,
    ScenarioRefused,
    approved_spec,
    latest_result,
    scenario_outputs,
    store_scenario,
)
from app.modules.calculation.specs.gilt_model_risk_metrics_v1.implementation import (
    compute_model_risk_metrics,
)
from app.modules.calculation.specs.gilt_yield_shock_v1.implementation import (
    ShockRejected,
    YieldShock,
    compute_scenario,
)

__all__ = [
    "BASELINE_INCONSISTENT",
    "LIMITATIONS",
    "METHOD",
    "METHOD_UNAPPROVED",
    "METRIC_GILT_YIELD_SHOCK_SCENARIO",
    "MODEL_BASELINE_LIMITATION",
    "NO_BASELINE",
    "SPEC_CODE",
    "ScenarioComputed",
    "ScenarioRefused",
    "latest_baseline",
    "run_gilt_yield_shock",
]

SPEC_CODE = "gilt_yield_shock_v1"
METRIC_GILT_YIELD_SHOCK_SCENARIO = "GILT_YIELD_SHOCK_SCENARIO"
METHOD = (
    "Scenario: the baseline yield shocked as stated, both yields priced with the DMO "
    "price/yield formula (gilt_price_yield_v1) on the same terms and settlement date; "
    "duration and convexity estimates from gilt_risk_metrics_v1 at the baseline yield"
)

LIMITATIONS = (
    "Only this gilt's yield changes; its coupon, cash flows and settlement date are "
    "held constant.",
    "A change to this one gilt's yield, not a reshaped yield curve or any other market move.",
    "A conditional calculation, not a forecast, a price target or a recommendation.",
)
MODEL_BASELINE_LIMITATION = (
    "The baseline is a model estimate from the Bank of England curve, not a market price."
)


async def latest_baseline(
    session: AsyncSession, *, instrument_id: uuid.UUID
) -> CalculationResult | None:
    return await latest_result(
        session, instrument_id=instrument_id, metric_id=METRIC_GILT_MODEL_RISK_METRICS
    )


async def run_gilt_yield_shock(
    session: AsyncSession, *, instrument_id: uuid.UUID, shock: YieldShock
) -> ScenarioComputed | ScenarioRefused:
    """Does not commit."""
    spec = await approved_spec(session, SPEC_CODE)
    if isinstance(spec, ScenarioRefused):
        return spec

    baseline = await latest_baseline(session, instrument_id=instrument_id)
    if baseline is None:
        return ScenarioRefused(NO_BASELINE, "no stored risk result for this gilt to start from")

    try:
        stored_inputs: dict[str, Any] = baseline.value["inputs"]
        stored_outputs: dict[str, Any] = baseline.value["outputs"]
        coupon = Decimal(stored_inputs["coupon_rate_pct"])
        maturity = dt.date.fromisoformat(stored_inputs["redemption_date"])
        settlement = dt.date.fromisoformat(stored_inputs["settlement_date"])
        model_clean = Decimal(stored_inputs["model_clean_price"])
        stored_yield_pct = Decimal(stored_outputs["yield_pct"])
        stored_dirty = Decimal(stored_outputs["dirty_price"])
    except (KeyError, TypeError, ValueError, InvalidOperation):
        return ScenarioRefused(BASELINE_INCONSISTENT, "the baseline result is missing its inputs")

    # The baseline's exact yield, recomputed from the full-precision price it
    # was itself computed from (its stored yield is rounded to 6 dp), then
    # checked against what it stored: the scenario starts from exactly the
    # baseline, or not at all.
    rebuilt = compute_model_risk_metrics(
        coupon_per_100=coupon, maturity_date=maturity, settlement_date=settlement,
        model_clean_price=model_clean,
    )
    if (
        abs(rebuilt.dirty_price - stored_dirty) > BASELINE_TOLERANCE
        or abs(rebuilt.yield_decimal * 100 - stored_yield_pct) > BASELINE_TOLERANCE
    ):
        return ScenarioRefused(
            BASELINE_INCONSISTENT,
            "the baseline's own price and yield could not be reproduced from its stored inputs",
        )
    try:
        result = compute_scenario(rebuilt.inputs, rebuilt.yield_decimal, shock)
    except ShockRejected as exc:
        return ScenarioRefused(exc.reason_code, exc.detail)

    is_model = bool(baseline.value.get("is_model_estimate"))
    value = {
        "method": METHOD,
        "is_conditional": True,
        "is_model_estimate": is_model,
        "baseline": {
            "calculation_result_id": str(baseline.id),
            "metric_id": baseline.metric_id,
            "as_of_date": baseline.as_of_date.isoformat(),
            "yield_pct": stored_outputs["yield_pct"],
            "dirty_price": stored_outputs["dirty_price"],
            "price_source": stored_inputs.get("price_source"),
        },
        "shock": {"operation": shock.operation, "value": str(shock.value), "unit": shock.unit},
        "inputs": {
            "coupon_rate_pct": str(coupon),
            "redemption_date": maturity.isoformat(),
            "settlement_date": settlement.isoformat(),
        },
        "outputs": scenario_outputs(result),
        "limitations": [*LIMITATIONS, *([MODEL_BASELINE_LIMITATION] if is_model else [])],
    }
    return await store_scenario(
        session, spec=spec, baseline=baseline,
        metric_id=METRIC_GILT_YIELD_SHOCK_SCENARIO, value=value,
    )
