"""What every yield-shock scenario pipeline shares (plan item 2.2,
TAL-GAP-002 §8): the outcome types and refusal codes, the approved-spec
check, the stored outputs, and the one way a scenario is stored.

A scenario never overwrites anything. It has its own metric_id and basis
(SCENARIO), so nothing that reads a bond's current price or risk measures
can pick it up; it names the exact baseline result it started from, and
keeps the baseline's lineage as its CalculationInput, so evidence and
rights checks trace it like any other calculation. The same baseline and
shock always give the same stored row.

gilt_yield_shock_scenario.py and treasury_yield_shock_scenario.py each
find and rebuild their own baseline; this module never prices anything.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.calculation.lineage import record_dependency
from app.modules.calculation.models import (
    BASIS_SCENARIO,
    DEPENDENCY_BASELINE,
    STATUS_APPROVED,
    CalculationInput,
    CalculationResult,
    CalculationSpecification,
)
from app.modules.calculation.specs.gilt_yield_shock_v1.implementation import ScenarioResult

METHOD_UNAPPROVED = "METHOD_UNAPPROVED"
NO_BASELINE = "NO_BASELINE"
BASELINE_INCONSISTENT = "BASELINE_INCONSISTENT"

#: Baselines store their dirty price and yield (in percent) at 6 dp.
BASELINE_TOLERANCE = Decimal("0.000001")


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


async def approved_spec(
    session: AsyncSession, code: str
) -> CalculationSpecification | ScenarioRefused:
    spec = (
        await session.execute(
            select(CalculationSpecification).where(CalculationSpecification.code == code)
        )
    ).scalar_one_or_none()
    if spec is None or spec.status != STATUS_APPROVED:
        return ScenarioRefused(
            METHOD_UNAPPROVED,
            f"{code} is not approved (status {spec.status if spec is not None else 'missing'})",
        )
    return spec


async def latest_result(
    session: AsyncSession, *, instrument_id: uuid.UUID, metric_id: str
) -> CalculationResult | None:
    return (
        await session.execute(
            select(CalculationResult)
            .where(
                CalculationResult.subject_id == instrument_id,
                CalculationResult.metric_id == metric_id,
                CalculationResult.status == "ACTIVE",
            )
            .order_by(CalculationResult.as_of_date.desc(), CalculationResult.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


def scenario_outputs(result: ScenarioResult) -> dict[str, str]:
    return {
        "scenario_yield_pct": _fixed(result.scenario_yield * 100, 6),
        "baseline_dirty_price": _fixed(result.baseline_dirty_price, 6),
        "scenario_dirty_price": _fixed(result.scenario_dirty_price, 6),
        "absolute_change": _fixed(result.absolute_change, 6),
        "relative_change_pct": _fixed(result.relative_change_pct, 4),
        "duration_estimate": _fixed(result.duration_estimate, 6),
        "duration_convexity_estimate": _fixed(result.duration_convexity_estimate, 6),
        "duration_estimate_error": _fixed(result.duration_estimate_error, 6),
        "duration_convexity_estimate_error": _fixed(result.duration_convexity_estimate_error, 6),
    }


async def store_scenario(
    session: AsyncSession,
    *,
    spec: CalculationSpecification,
    baseline: CalculationResult,
    metric_id: str,
    value: dict[str, Any],
) -> ScenarioComputed:
    """Stores the scenario once, beside its untouched baseline, with the
    baseline's lineage. Does not commit."""
    for existing in (
        await session.execute(
            select(CalculationResult).where(
                CalculationResult.calculation_specification_id == spec.id,
                CalculationResult.subject_id == baseline.subject_id,
                CalculationResult.metric_id == metric_id,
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
        subject_id=baseline.subject_id,
        metric_id=metric_id,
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
    # And the baseline itself, so whatever reaches the baseline (a corrected
    # curve point through the model price) reaches the scenario (item 2.3).
    record_dependency(
        session, calculation_result_id=scenario.id, input_calculation_result_id=baseline.id,
        role=DEPENDENCY_BASELINE,
    )
    await session.flush()
    return ScenarioComputed(calculation_result_id=scenario.id, decision="ACCEPTED")
