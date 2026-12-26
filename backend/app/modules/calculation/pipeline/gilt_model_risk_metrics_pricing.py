"""Persists gilt_model_risk_metrics_v1 results: yield, Macaulay and modified
duration, DV01 and convexity of a conventional gilt from Talvrin's own
curve-based model price - a MODEL ESTIMATE, labelled so in the stored value
(basis MODEL_IMPLIED, "price_source" says model). Never an observed-market
figure: gilt_risk_metrics_v1 is the one for that, and it waits on a
Tradeweb licence.

Input is the ACTIVE MODEL_IMPLIED_CLEAN_PRICE result for the same gilt and
date (gilt_price_from_curve_v1). CalculationInput can only point at accepted
facts, so lineage is the gilt's reference-terms fact plus the model-price
result's id in the stored inputs - the model price's own lineage (terms and
every curve point) is one hop further.
"""

import datetime as dt
import uuid
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.calculation.lineage import record_dependency
from app.modules.calculation.models import (
    BASIS_MODEL_IMPLIED,
    DEPENDENCY_MODEL_PRICE,
    STATUS_APPROVED,
    CalculationInput,
    CalculationResult,
    CalculationSpecification,
    CalculationSupersession,
)
from app.modules.calculation.pipeline.curve_pricing import METRIC_MODEL_IMPLIED_CLEAN_PRICE
from app.modules.calculation.specs.gilt_model_risk_metrics_v1.implementation import (
    compute_model_risk_metrics,
)
from app.modules.market.pipeline.stages import METRIC_GILT_REFERENCE_TERMS
from app.modules.market.queries import current_accepted_fact_at

METRIC_GILT_MODEL_RISK_METRICS = "GILT_MODEL_RISK_METRICS"
METHOD = (
    "Model estimate: BoE-curve model price -> DMO price/yield formula; "
    "closed-form derivatives (gilt_risk_metrics_v1)"
)


@dataclass(frozen=True)
class GiltModelRiskMetricsSkipped:
    reason: str


@dataclass(frozen=True)
class GiltModelRiskMetricsComputed:
    calculation_result_id: uuid.UUID
    decision: str  # ACCEPTED | NO_CHANGE


def _fixed(value: Decimal, places: int) -> str:
    return f"{value:.{places}f}"


async def compute_and_persist_gilt_model_risk_metrics(
    session: AsyncSession,
    *,
    instrument_id: uuid.UUID,
    as_of_date: dt.date,
    calculation_specification_id: uuid.UUID,
) -> GiltModelRiskMetricsComputed | GiltModelRiskMetricsSkipped:
    spec = await session.get(CalculationSpecification, calculation_specification_id)
    if spec is None or spec.status != STATUS_APPROVED:
        return GiltModelRiskMetricsSkipped(
            reason=(
                f"calculation_specification {calculation_specification_id} is not APPROVED "
                f"(status={spec.status if spec is not None else 'MISSING'}) - refusing to "
                "compute or persist a result under an unvetted methodology"
            )
        )

    at = dt.datetime.combine(as_of_date, dt.time.min, tzinfo=dt.UTC)
    terms = await current_accepted_fact_at(
        session, subject_id=instrument_id, metric_id=METRIC_GILT_REFERENCE_TERMS, at=at
    )
    if terms is None:
        return GiltModelRiskMetricsSkipped(
            reason=f"no {METRIC_GILT_REFERENCE_TERMS} for {instrument_id}"
        )
    maturity = dt.date.fromisoformat(terms.value["redemption_date"])
    if as_of_date >= maturity:
        return GiltModelRiskMetricsSkipped(reason=f"matured on {maturity}")

    model = (
        await session.execute(
            select(CalculationResult)
            .where(
                CalculationResult.subject_id == instrument_id,
                CalculationResult.metric_id == METRIC_MODEL_IMPLIED_CLEAN_PRICE,
                CalculationResult.as_of_date == as_of_date,
                CalculationResult.status == "ACTIVE",
            )
            .order_by(CalculationResult.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if model is None:
        return GiltModelRiskMetricsSkipped(
            reason=f"no {METRIC_MODEL_IMPLIED_CLEAN_PRICE} for {instrument_id} on {as_of_date}"
        )

    coupon = Decimal(terms.value["coupon_rate"])
    clean = Decimal(model.value["clean_price"])
    try:
        result_math = compute_model_risk_metrics(
            coupon_per_100=coupon,
            maturity_date=maturity,
            settlement_date=as_of_date,
            model_clean_price=clean,
        )
    except ValueError as exc:
        return GiltModelRiskMetricsSkipped(reason=f"yield solve failed: {exc}")
    m = result_math.metrics

    value = {
        "method": METHOD,
        "is_model_estimate": True,
        "inputs": {
            "coupon_rate_pct": str(coupon),
            "redemption_date": maturity.isoformat(),
            "settlement_date": as_of_date.isoformat(),
            "model_clean_price": str(clean),
            "model_price_calculation_result_id": str(model.id),
            "price_source": (
                "Talvrin model price from the Bank of England curve (not a market price)"
            ),
        },
        "outputs": {
            "accrued_interest": _fixed(result_math.accrued_interest, 6),
            "dirty_price": _fixed(result_math.dirty_price, 6),
            "yield_pct": _fixed(result_math.yield_decimal * 100, 6),
            "macaulay_duration": _fixed(m.macaulay_duration, 6),
            "modified_duration": _fixed(m.modified_duration, 6),
            "dv01": _fixed(m.dv01, 8),
            "convexity": _fixed(m.convexity, 4),
        },
    }

    existing = (
        await session.execute(
            select(CalculationResult).where(
                CalculationResult.calculation_specification_id == calculation_specification_id,
                CalculationResult.subject_id == instrument_id,
                CalculationResult.metric_id == METRIC_GILT_MODEL_RISK_METRICS,
                CalculationResult.as_of_date == as_of_date,
                CalculationResult.status == "ACTIVE",
            )
        )
    ).scalar_one_or_none()
    if existing is not None and existing.value == value:
        return GiltModelRiskMetricsComputed(calculation_result_id=existing.id, decision="NO_CHANGE")

    result = CalculationResult(
        calculation_specification_id=calculation_specification_id,
        subject_type="INSTRUMENT",
        subject_id=instrument_id,
        metric_id=METRIC_GILT_MODEL_RISK_METRICS,
        as_of_date=as_of_date,
        basis=BASIS_MODEL_IMPLIED,
        value=value,
        status="ACTIVE",
    )
    session.add(result)
    await session.flush()
    session.add(
        CalculationInput(
            calculation_result_id=result.id, accepted_fact_id=terms.id, role="REFERENCE_TERMS"
        )
    )
    # The model price's own inputs are the curve points: this edge is how a
    # corrected curve point reaches these risk measures (plan item 2.3).
    record_dependency(
        session, calculation_result_id=result.id, input_calculation_result_id=model.id,
        role=DEPENDENCY_MODEL_PRICE,
    )
    if existing is not None:
        existing.status = "SUPERSEDED"
        existing.superseded_by_id = result.id
        session.add(
            CalculationSupersession(
                old_calculation_result_id=existing.id,
                new_calculation_result_id=result.id,
                reason="recalculated: inputs changed since the last result for this date",
            )
        )
    return GiltModelRiskMetricsComputed(calculation_result_id=result.id, decision="ACCEPTED")
