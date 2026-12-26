"""Runs treasury_yield_shock_v1 for one US Treasury Note or Bond and one
typed shock, and stores the result as a SCENARIO CalculationResult (plan
item 2.2, TAL-GAP-002 §8).

Baseline (§8 baseline_ref): the Treasury's newest ACTIVE
TREASURY_RISK_METRICS result - yield and risk measures from the US
Treasury's own end-of-day price (FedInvest). Its stored terms, settlement
date and clean price are rebuilt into the same Appendix B inputs, and the
rebuilt dirty price and yield must match what the baseline stored before
anything is shocked: a baseline that cannot be reproduced is refused,
never patched.

The result is stored as TREASURY_YIELD_SHOCK_SCENARIO by
yield_shock_scenario.store_scenario, which never overwrites anything and
keeps the baseline's lineage (the reference-terms and price facts).
"""

from __future__ import annotations

import datetime as dt
import uuid
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.calculation.models import CalculationResult
from app.modules.calculation.pipeline.treasury_risk_metrics_pricing import (
    METRIC_TREASURY_RISK_METRICS,
)
from app.modules.calculation.pipeline.yield_shock_scenario import (
    BASELINE_INCONSISTENT,
    BASELINE_TOLERANCE,
    NO_BASELINE,
    ScenarioComputed,
    ScenarioRefused,
    approved_spec,
    latest_result,
    scenario_outputs,
    store_scenario,
)
from app.modules.calculation.specs.gilt_yield_shock_v1.implementation import (
    ShockRejected,
    YieldShock,
)
from app.modules.calculation.specs.treasury_risk_metrics_v1.implementation import (
    accrued_interest,
    compute_risk_metrics,
    inputs_from_dates,
)
from app.modules.calculation.specs.treasury_yield_shock_v1.implementation import (
    compute_scenario,
)

__all__ = [
    "BASELINE_INCONSISTENT",
    "LIMITATIONS",
    "METHOD",
    "METRIC_TREASURY_YIELD_SHOCK_SCENARIO",
    "NO_BASELINE",
    "SPEC_CODE",
    "ScenarioComputed",
    "ScenarioRefused",
    "latest_baseline",
    "run_treasury_yield_shock",
]

SPEC_CODE = "treasury_yield_shock_v1"
METRIC_TREASURY_YIELD_SHOCK_SCENARIO = "TREASURY_YIELD_SHOCK_SCENARIO"
METHOD = (
    "Scenario: the baseline yield shocked as stated, both yields priced with the US "
    "Treasury price/yield formula (31 CFR 356 Appendix B) on the same terms and "
    "settlement date; duration and convexity estimates from treasury_risk_metrics_v1 "
    "at the baseline yield"
)

LIMITATIONS = (
    "Only this Treasury's yield changes; its coupon, cash flows and settlement date are "
    "held constant.",
    "A change to this one Treasury's yield, not a reshaped yield curve or any other "
    "market move.",
    "A conditional calculation, not a forecast, a price target or a recommendation.",
)


async def latest_baseline(
    session: AsyncSession, *, instrument_id: uuid.UUID
) -> CalculationResult | None:
    return await latest_result(
        session, instrument_id=instrument_id, metric_id=METRIC_TREASURY_RISK_METRICS
    )


async def run_treasury_yield_shock(
    session: AsyncSession, *, instrument_id: uuid.UUID, shock: YieldShock
) -> ScenarioComputed | ScenarioRefused:
    """Does not commit."""
    spec = await approved_spec(session, SPEC_CODE)
    if isinstance(spec, ScenarioRefused):
        return spec

    baseline = await latest_baseline(session, instrument_id=instrument_id)
    if baseline is None:
        return ScenarioRefused(
            NO_BASELINE, "no stored risk result for this Treasury to start from"
        )

    try:
        stored_inputs: dict[str, Any] = baseline.value["inputs"]
        stored_outputs: dict[str, Any] = baseline.value["outputs"]
        coupon = Decimal(stored_inputs["coupon_rate_pct"])
        maturity = dt.date.fromisoformat(stored_inputs["maturity_date"])
        settlement = dt.date.fromisoformat(stored_inputs["settlement_date"])
        clean = Decimal(stored_inputs["clean_price"])
        stored_yield_pct = Decimal(stored_outputs["yield_pct"])
        stored_dirty = Decimal(stored_outputs["dirty_price"])
    except (KeyError, TypeError, ValueError, InvalidOperation):
        return ScenarioRefused(BASELINE_INCONSISTENT, "the baseline result is missing its inputs")

    # The baseline's exact yield, solved again from the observed price it was
    # itself computed from (its stored yield is rounded to 6 dp), then
    # checked against what it stored.
    inputs = inputs_from_dates(
        coupon_per_100=coupon, maturity_date=maturity, settlement_date=settlement
    )
    dirty = clean + accrued_interest(inputs)
    try:
        rebuilt = compute_risk_metrics(inputs, dirty)
    except ValueError:
        return ScenarioRefused(
            BASELINE_INCONSISTENT, "the baseline's yield could not be solved again"
        )
    if (
        abs(dirty - stored_dirty) > BASELINE_TOLERANCE
        or abs(rebuilt.yield_decimal * 100 - stored_yield_pct) > BASELINE_TOLERANCE
    ):
        return ScenarioRefused(
            BASELINE_INCONSISTENT,
            "the baseline's own price and yield could not be reproduced from its stored inputs",
        )
    try:
        result = compute_scenario(inputs, rebuilt.yield_decimal, shock)
    except ShockRejected as exc:
        return ScenarioRefused(exc.reason_code, exc.detail)

    value = {
        "method": METHOD,
        "is_conditional": True,
        "is_model_estimate": False,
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
            "cusip": stored_inputs.get("cusip"),
            "coupon_rate_pct": str(coupon),
            "maturity_date": maturity.isoformat(),
            "settlement_date": settlement.isoformat(),
        },
        "outputs": scenario_outputs(result),
        "limitations": list(LIMITATIONS),
    }
    return await store_scenario(
        session, spec=spec, baseline=baseline,
        metric_id=METRIC_TREASURY_YIELD_SHOCK_SCENARIO, value=value,
    )
