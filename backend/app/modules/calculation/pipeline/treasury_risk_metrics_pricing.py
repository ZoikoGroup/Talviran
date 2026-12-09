"""Persists treasury_risk_metrics_v1 results: yield, Macaulay and modified
duration, DV01 and convexity of a US Treasury Note or Bond from that day's
FedInvest end-of-day price. Same shape as gilt_risk_metrics_pricing.py:
read accepted facts only, refuse under a non-APPROVED spec, compute,
persist with CalculationInput lineage, supersede only when a value changed.

Settlement is the price date itself - the price is the Treasury's end-of-
day valuation for that date. Notes and Bonds only: TIPS (inflation-indexed
principal) and FRNs (floating coupon) need their own methods, so they get
no result rather than a wrong one.
"""

import datetime as dt
import uuid
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.calculation.models import (
    BASIS_OBSERVED_YIELD_DERIVED,
    STATUS_APPROVED,
    CalculationInput,
    CalculationResult,
    CalculationSpecification,
    CalculationSupersession,
)
from app.modules.calculation.specs.treasury_risk_metrics_v1.implementation import (
    accrued_interest,
    compute_risk_metrics,
    inputs_from_dates,
)
from app.modules.market.pipeline.treasury_price_ingest import METRIC_TREASURY_EOD_PRICE
from app.modules.market.pipeline.treasury_securities_ingest import (
    METRIC_TREASURY_SECURITY_REFERENCE_TERMS,
)
from app.modules.market.queries import current_accepted_fact_at

METRIC_TREASURY_RISK_METRICS = "TREASURY_RISK_METRICS"
METHOD = "31 CFR 356 Appendix B price/yield; closed-form derivatives"
_PRICEABLE = frozenset({"Note", "Bond"})


@dataclass(frozen=True)
class TreasuryRiskMetricsSkipped:
    reason: str


@dataclass(frozen=True)
class TreasuryRiskMetricsComputed:
    calculation_result_id: uuid.UUID
    decision: str  # ACCEPTED | NO_CHANGE


def _fixed(value: Decimal, places: int) -> str:
    return f"{value:.{places}f}"


async def compute_and_persist_treasury_risk_metrics(
    session: AsyncSession,
    *,
    instrument_id: uuid.UUID,
    as_of_date: dt.date,
    calculation_specification_id: uuid.UUID,
) -> TreasuryRiskMetricsComputed | TreasuryRiskMetricsSkipped:
    spec = await session.get(CalculationSpecification, calculation_specification_id)
    if spec is None or spec.status != STATUS_APPROVED:
        return TreasuryRiskMetricsSkipped(
            reason=(
                f"calculation_specification {calculation_specification_id} is not APPROVED "
                f"(status={spec.status if spec is not None else 'MISSING'}) - refusing to "
                "compute or persist a result under an unvetted methodology"
            )
        )

    at = dt.datetime.combine(as_of_date, dt.time.min, tzinfo=dt.UTC)
    terms = await current_accepted_fact_at(
        session,
        subject_id=instrument_id,
        metric_id=METRIC_TREASURY_SECURITY_REFERENCE_TERMS,
        at=at,
    )
    if terms is None:
        return TreasuryRiskMetricsSkipped(
            reason=f"no {METRIC_TREASURY_SECURITY_REFERENCE_TERMS} for {instrument_id}"
        )
    if terms.value.get("security_type") not in _PRICEABLE:
        return TreasuryRiskMetricsSkipped(
            reason=f"security type {terms.value.get('security_type')!r} is not a Note or Bond"
        )
    maturity = dt.date.fromisoformat(terms.value["maturity_date"])
    if as_of_date >= maturity:
        return TreasuryRiskMetricsSkipped(reason=f"matured on {maturity}")

    price = await current_accepted_fact_at(
        session, subject_id=instrument_id, metric_id=METRIC_TREASURY_EOD_PRICE, at=at
    )
    if price is None:
        return TreasuryRiskMetricsSkipped(
            reason=f"no {METRIC_TREASURY_EOD_PRICE} for {instrument_id} on {as_of_date}"
        )

    coupon = Decimal(terms.value["coupon_rate"])
    clean = Decimal(price.value["clean_price"])
    inputs = inputs_from_dates(
        coupon_per_100=coupon, maturity_date=maturity, settlement_date=as_of_date
    )
    accrued = accrued_interest(inputs)
    dirty = clean + accrued
    try:
        metrics = compute_risk_metrics(inputs, dirty)
    except ValueError as exc:
        return TreasuryRiskMetricsSkipped(reason=f"yield solve failed: {exc}")

    value = {
        "method": METHOD,
        "inputs": {
            "cusip": price.value.get("cusip"),
            "coupon_rate_pct": str(coupon),
            "maturity_date": maturity.isoformat(),
            "settlement_date": as_of_date.isoformat(),
            "clean_price": str(clean),
            "price_source": "US Treasury FedInvest end-of-day price",
        },
        "outputs": {
            "accrued_interest": _fixed(accrued, 6),
            "dirty_price": _fixed(dirty, 6),
            "yield_pct": _fixed(metrics.yield_decimal * 100, 6),
            "macaulay_duration": _fixed(metrics.macaulay_duration, 6),
            "modified_duration": _fixed(metrics.modified_duration, 6),
            "dv01": _fixed(metrics.dv01, 8),
            "convexity": _fixed(metrics.convexity, 4),
        },
    }

    existing = (
        await session.execute(
            select(CalculationResult).where(
                CalculationResult.calculation_specification_id == calculation_specification_id,
                CalculationResult.subject_id == instrument_id,
                CalculationResult.metric_id == METRIC_TREASURY_RISK_METRICS,
                CalculationResult.as_of_date == as_of_date,
                CalculationResult.status == "ACTIVE",
            )
        )
    ).scalar_one_or_none()
    if existing is not None and existing.value == value:
        return TreasuryRiskMetricsComputed(calculation_result_id=existing.id, decision="NO_CHANGE")

    result = CalculationResult(
        calculation_specification_id=calculation_specification_id,
        subject_type="INSTRUMENT",
        subject_id=instrument_id,
        metric_id=METRIC_TREASURY_RISK_METRICS,
        as_of_date=as_of_date,
        basis=BASIS_OBSERVED_YIELD_DERIVED,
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
    session.add(
        CalculationInput(
            calculation_result_id=result.id, accepted_fact_id=price.id, role="OBSERVED_PRICE"
        )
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
    return TreasuryRiskMetricsComputed(calculation_result_id=result.id, decision="ACCEPTED")
