"""Runs gilt_yield_shock_v1 for one gilt and one typed shock, and stores the
result as a SCENARIO CalculationResult (plan item 2.2, TAL-GAP-002 §8).

Baseline (§8 baseline_ref): the gilt's newest ACTIVE GILT_MODEL_RISK_METRICS
result - the one gilt price Talvrin may use until a market-price licence
exists (gilt_model_risk_metrics_v1). Its stored terms, settlement date and
yield are rebuilt into the same DMO inputs, and the rebuilt price must
match the baseline's own stored dirty price before anything is shocked: a
baseline that cannot be reproduced is refused, never patched.

The result never overwrites anything. It has its own metric_id
(GILT_YIELD_SHOCK_SCENARIO) and basis (SCENARIO), so nothing that reads a
gilt's current price or risk measures can pick it up; it names the exact
baseline result it started from, and keeps the baseline's lineage (the
reference-terms fact) as its CalculationInput, so evidence and rights
checks trace it like any other calculation. The same baseline and shock
always give the same stored row.
"""

from __future__ import annotations

import datetime as dt
import uuid
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.calculation.models import (
    BASIS_SCENARIO,
    STATUS_APPROVED,
    CalculationInput,
    CalculationResult,
    CalculationSpecification,
)
from app.modules.calculation.pipeline.gilt_model_risk_metrics_pricing import (
    METRIC_GILT_MODEL_RISK_METRICS,
)
from app.modules.calculation.specs.gilt_model_risk_metrics_v1.implementation import (
    compute_model_risk_metrics,
)
from app.modules.calculation.specs.gilt_yield_shock_v1.implementation import (
    ShockRejected,
    YieldShock,
    compute_scenario,
)

SPEC_CODE = "gilt_yield_shock_v1"
METRIC_GILT_YIELD_SHOCK_SCENARIO = "GILT_YIELD_SHOCK_SCENARIO"
METHOD = (
    "Scenario: the baseline yield shocked as stated, both yields priced with the DMO "
    "price/yield formula (gilt_price_yield_v1) on the same terms and settlement date; "
    "duration and convexity estimates from gilt_risk_metrics_v1 at the baseline yield"
)

METHOD_UNAPPROVED = "METHOD_UNAPPROVED"
NO_BASELINE = "NO_BASELINE"
BASELINE_INCONSISTENT = "BASELINE_INCONSISTENT"

#: The baseline stores its dirty price and yield (in percent) at 6 dp.
_BASELINE_TOLERANCE = Decimal("0.000001")

LIMITATIONS = (
    "Only this gilt's yield changes; its coupon, cash flows and settlement date are "
    "held constant.",
    "A change to this one gilt's yield, not a reshaped yield curve or any other market move.",
    "A conditional calculation, not a forecast, a price target or a recommendation.",
)
MODEL_BASELINE_LIMITATION = (
    "The baseline is a model estimate from the Bank of England curve, not a market price."
)


@dataclass(frozen=True)
class ScenarioComputed:
    calculation_result_id: uuid.UUID
    decision: str  # ACCEPTED (new) | EXISTING (the same scenario was already stored)


@dataclass(frozen=True)
class ScenarioRefused:
    reason_code: str
    detail: str


def _fixed(value: Decimal, places: int) -> str:
    return f"{value:.{places}f}"


async def latest_baseline(
    session: AsyncSession, *, instrument_id: uuid.UUID
) -> CalculationResult | None:
    return (
        await session.execute(
            select(CalculationResult)
            .where(
                CalculationResult.subject_id == instrument_id,
                CalculationResult.metric_id == METRIC_GILT_MODEL_RISK_METRICS,
                CalculationResult.status == "ACTIVE",
            )
            .order_by(CalculationResult.as_of_date.desc(), CalculationResult.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


async def run_gilt_yield_shock(
    session: AsyncSession, *, instrument_id: uuid.UUID, shock: YieldShock
) -> ScenarioComputed | ScenarioRefused:
    """Does not commit."""
    spec = (
        await session.execute(
            select(CalculationSpecification).where(CalculationSpecification.code == SPEC_CODE)
        )
    ).scalar_one_or_none()
    if spec is None or spec.status != STATUS_APPROVED:
        return ScenarioRefused(
            METHOD_UNAPPROVED,
            f"{SPEC_CODE} is not approved "
            f"(status {spec.status if spec is not None else 'missing'})",
        )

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
        abs(rebuilt.dirty_price - stored_dirty) > _BASELINE_TOLERANCE
        or abs(rebuilt.yield_decimal * 100 - stored_yield_pct) > _BASELINE_TOLERANCE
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
        "outputs": {
            "scenario_yield_pct": _fixed(result.scenario_yield * 100, 6),
            "baseline_dirty_price": _fixed(result.baseline_dirty_price, 6),
            "scenario_dirty_price": _fixed(result.scenario_dirty_price, 6),
            "absolute_change": _fixed(result.absolute_change, 6),
            "relative_change_pct": _fixed(result.relative_change_pct, 4),
            "duration_estimate": _fixed(result.duration_estimate, 6),
            "duration_convexity_estimate": _fixed(result.duration_convexity_estimate, 6),
            "duration_estimate_error": _fixed(result.duration_estimate_error, 6),
            "duration_convexity_estimate_error": _fixed(
                result.duration_convexity_estimate_error, 6
            ),
        },
        "limitations": [*LIMITATIONS, *([MODEL_BASELINE_LIMITATION] if is_model else [])],
    }

    for existing in (
        await session.execute(
            select(CalculationResult).where(
                CalculationResult.calculation_specification_id == spec.id,
                CalculationResult.subject_id == instrument_id,
                CalculationResult.metric_id == METRIC_GILT_YIELD_SHOCK_SCENARIO,
                CalculationResult.as_of_date == baseline.as_of_date,
                CalculationResult.status == "ACTIVE",
            )
        )
    ).scalars():
        if existing.value == value:
            return ScenarioComputed(calculation_result_id=existing.id, decision="EXISTING")

    scenario = CalculationResult(
        calculation_specification_id=spec.id,
        subject_type="INSTRUMENT",
        subject_id=instrument_id,
        metric_id=METRIC_GILT_YIELD_SHOCK_SCENARIO,
        as_of_date=baseline.as_of_date,
        basis=BASIS_SCENARIO,
        value=value,
        status="ACTIVE",
    )
    session.add(scenario)
    await session.flush()
    lineage = (
        await session.execute(
            select(CalculationInput).where(CalculationInput.calculation_result_id == baseline.id)
        )
    ).scalars().all()
    for link in lineage:
        session.add(
            CalculationInput(
                calculation_result_id=scenario.id,
                accepted_fact_id=link.accepted_fact_id,
                role=link.role,
            )
        )
    await session.flush()
    return ScenarioComputed(calculation_result_id=scenario.id, decision="ACCEPTED")
