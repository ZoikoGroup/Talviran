"""Item 1.6: the scheduled refresh prices onboarded bonds for the first
time (production had 70 gilts and "queued 0 of 0"), and queues nothing
under a spec that isn't APPROVED. Uses a throwaway spec code and curve
anchor so rows other tests committed can't interfere."""

import datetime as dt
import uuid

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import Range
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.calculation.models import (
    STATUS_APPROVED,
    STATUS_DRAFT,
    CalculationJob,
    CalculationSpecification,
)
from app.modules.calculation.pipeline.job_queue import enqueue_model_implied_price_job
from app.modules.market.models import AcceptedFact
from scripts.run_ingestion_worker import RepricingTarget, queue_repricing

_CURVE_METRIC = "TEST_CURVE_METRIC"
_TERMS_METRIC = "TEST_GILT_TERMS"
_CURVE_DATE = dt.date(2026, 12, 4)


def _day(day: dt.date) -> Range[dt.datetime]:
    start = dt.datetime.combine(day, dt.time.min, tzinfo=dt.UTC)
    return Range(lower=start, upper=start + dt.timedelta(days=1), bounds="[)")


def _fact(subject_id: uuid.UUID, metric_id: str, value: dict[str, str]) -> AcceptedFact:
    return AcceptedFact(
        subject_type="INSTRUMENT",
        subject_id=subject_id,
        metric_id=metric_id,
        valid_range=_day(_CURVE_DATE),
        knowledge_range=Range(lower=dt.datetime.now(dt.UTC), upper=None, bounds="[)"),
        value=value,
        status="ACTIVE",
    )


async def _setup(
    session: AsyncSession, *, status: str
) -> tuple[RepricingTarget, CalculationSpecification]:
    suffix = uuid.uuid4().hex[:8]
    spec = CalculationSpecification(
        code=f"gilt_price_from_curve_v1.test.{suffix}",
        version="1",
        status=status,
        description="test",
    )
    session.add(spec)
    anchor = uuid.uuid4()
    session.add(_fact(anchor, _CURVE_METRIC, {"spot_rate_pct": "4.5"}))
    await session.flush()
    target = RepricingTarget(
        label="Test gilt prices",
        spec_code=spec.code,
        result_metric_id=f"TEST_RESULT_{suffix}",
        curve_metric_id=_CURVE_METRIC,
        curve_anchor_subject_id=anchor,
        enqueue=enqueue_model_implied_price_job,
        terms_metric_id=_TERMS_METRIC,
        maturity_field="redemption_date",
        priceable=lambda terms: terms.get("kind") != "index-linked",
    )
    return target, spec


async def _queued(session: AsyncSession, spec: CalculationSpecification) -> set[uuid.UUID]:
    return set(
        (
            await session.execute(
                select(CalculationJob.subject_id).where(
                    CalculationJob.calculation_specification_id == spec.id
                )
            )
        ).scalars()
    )


async def test_never_priced_bonds_get_their_first_pricing_job(db_session: AsyncSession) -> None:
    target, spec = await _setup(db_session, status=STATUS_APPROVED)
    live, matured, excluded = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    db_session.add(_fact(live, _TERMS_METRIC, {"redemption_date": "2036-03-07"}))
    db_session.add(_fact(matured, _TERMS_METRIC, {"redemption_date": "2026-03-07"}))
    db_session.add(
        _fact(excluded, _TERMS_METRIC, {"redemption_date": "2040-01-01", "kind": "index-linked"})
    )
    await db_session.flush()

    warnings: list[str] = []
    assert await queue_repricing(db_session, target, warnings) == 1
    assert await _queued(db_session, spec) == {live}
    assert warnings == []

    # The next run on the same curve date queues nothing again.
    assert await queue_repricing(db_session, target, warnings) == 0


async def test_an_unapproved_spec_queues_nothing_and_says_so(db_session: AsyncSession) -> None:
    target, spec = await _setup(db_session, status=STATUS_DRAFT)
    db_session.add(_fact(uuid.uuid4(), _TERMS_METRIC, {"redemption_date": "2036-03-07"}))
    await db_session.flush()

    warnings: list[str] = []
    assert await queue_repricing(db_session, target, warnings) == 0
    assert await _queued(db_session, spec) == set()
    assert len(warnings) == 1
    assert "DRAFT" in warnings[0]
    assert f"scripts.approve_calculation_spec {spec.code}" in warnings[0]
