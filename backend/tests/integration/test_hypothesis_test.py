"""Plan item 2.4: hypotheses tested against real accepted facts
(calculation/pipeline/hypothesis_test.py).

The facts are the US Treasury's real January 2026 10-year par yields,
ingested from the captured fixture through the real connector and ingest
path: 2 Jan 4.19, 5 Jan 4.17, ... 14 Jan 4.15, 15 Jan 4.17, 16 Jan 4.24,
(19 Jan Martin Luther King Day - no value), 20 Jan 4.30, ...
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import Range
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.calculation import correction_recompute
from app.modules.calculation.models import (
    BASIS_HYPOTHESIS_OUTCOME,
    RECOMPUTE_RECOMPUTED,
    STATUS_APPROVED,
    STATUS_DRAFT,
    CalculationInput,
    CalculationResult,
    CalculationSpecification,
)
from app.modules.calculation.pipeline import hypothesis_test as ht
from app.modules.calculation.specs.hypothesis_test_v1 import implementation as spec
from app.modules.market.models import AcceptedFact
from app.modules.market.pipeline.correction_propagation import record_correction_and_propagate
from app.modules.market.pipeline.treasury_curve_ingest import (
    METRIC_US_TREASURY_PAR_YIELD_CURVE,
    ingest_treasury_curve_point_candidate,
    treasury_curve_point_subject_id,
)
from tests.integration.test_treasury_curve_ingest import (
    _parse_fixture,
    _seed_rights_profile,
    _seed_source_artifact,
)

_TEN_YEAR = ht.Series(ht.SERIES_UST_PAR, "BC_10YEAR")


async def _seed(session: AsyncSession, *, spec_status: str = STATUS_APPROVED) -> None:
    """January 2026's 10-year par yields, as the real pipeline stores them."""
    profile_id = await _seed_rights_profile(session)
    artifact = await _seed_source_artifact(session)
    for point in _parse_fixture():
        if point.tenor_field == "BC_10YEAR" and point.curve_date.month == 1:
            await ingest_treasury_curve_point_candidate(
                session, candidate=point, source_artifact_id=artifact.id,
                source_code="treasury", dataset_code="par-yield-curve",
                rights_profile_id=profile_id, fetched_at=dt.datetime.now(dt.UTC),
            )
    session.add(
        CalculationSpecification(
            code=ht.SPEC_CODE, version="1", status=spec_status, description="t"
        )
    )
    await session.flush()


def _ask(
    condition: str, start: int, end: int, threshold: str | None = None
) -> ht.HypothesisRequest:
    return ht.HypothesisRequest(
        series=_TEN_YEAR, condition=condition,
        start=dt.date(2026, 1, start), end=dt.date(2026, 1, end),
        threshold=Decimal(threshold) if threshold is not None else None,
    )


async def _run(session: AsyncSession, request: ht.HypothesisRequest) -> CalculationResult:
    outcome = await ht.run_hypothesis_test(session, request)
    assert isinstance(outcome, ht.HypothesisComputed), outcome
    result = await session.get(CalculationResult, outcome.calculation_result_id)
    assert result is not None
    return result


async def test_a_supported_hypothesis_records_its_evidence(db_session: AsyncSession) -> None:
    await _seed(db_session)
    result = await _run(db_session, _ask(spec.RISES_EVERY_PERIOD, 14, 16))
    assert (result.metric_id, result.basis) == (ht.METRIC_HYPOTHESIS_TEST, BASIS_HYPOTHESIS_OUTCOME)
    assert result.value["outcome"] == spec.SUPPORTED
    assert result.value["net_change"] == "0.09"
    assert [f["values"] for f in result.value["supporting"]] == [
        ["4.15", "4.17"], ["4.17", "4.24"]
    ]
    assert result.value["series_label"] == "US Treasury 10-year par yield"
    inputs = (
        await db_session.execute(
            select(CalculationInput).where(CalculationInput.calculation_result_id == result.id)
        )
    ).scalars().all()
    assert len(inputs) == 3 and {i.role for i in inputs} == {ht.INPUT_ROLE_OBSERVATION}

    again = await ht.run_hypothesis_test(db_session, _ask(spec.RISES_EVERY_PERIOD, 14, 16))
    assert again == ht.HypothesisComputed(result.id, "EXISTING")


async def test_contradicted_and_inconclusive_on_real_data(db_session: AsyncSession) -> None:
    await _seed(db_session)
    contradicted = await _run(db_session, _ask(spec.RISES_EVERY_PERIOD, 2, 9))
    assert contradicted.value["outcome"] == spec.CONTRADICTED
    assert contradicted.value["opposing"][0]["periods"] == ["2026-01-02", "2026-01-05"]

    # 19 January was a US market holiday: no value is held, so "every day"
    # cannot be decided - the date is named, never filled in.
    holiday = await _run(db_session, _ask(spec.RISES_EVERY_PERIOD, 15, 20))
    assert holiday.value["outcome"] == spec.INCONCLUSIVE
    assert holiday.value["missing_periods"] == ["2026-01-19"]
    assert holiday.value["limitations"] == [spec.MISSING_PERIODS]

    # But a level test is contradicted by the days it does have.
    below = await _run(db_session, _ask(spec.ALWAYS_BELOW, 2, 30, threshold="4.25"))
    assert below.value["outcome"] == spec.CONTRADICTED
    assert [f["periods"][0] for f in below.value["opposing"]] == [
        "2026-01-20", "2026-01-21", "2026-01-22", "2026-01-28", "2026-01-30"
    ]
    net = await _run(db_session, _ask(spec.NET_RISE, 2, 30))
    assert (net.value["outcome"], net.value["net_change"]) == (spec.SUPPORTED, "0.07")


async def test_refusals(db_session: AsyncSession) -> None:
    await _seed(db_session, spec_status=STATUS_DRAFT)
    refused = await ht.run_hypothesis_test(db_session, _ask(spec.NET_RISE, 2, 30))
    assert isinstance(refused, ht.HypothesisRefused) and refused.reason_code == "METHOD_UNAPPROVED"

    approved = (
        await db_session.execute(
            select(CalculationSpecification).where(CalculationSpecification.code == ht.SPEC_CODE)
        )
    ).scalar_one()
    approved.status = STATUS_APPROVED
    await db_session.flush()
    for request, code in [
        (ht.HypothesisRequest(ht.Series(ht.SERIES_UST_PAR, "BC_11YEAR"), spec.NET_RISE,
                              dt.date(2026, 1, 2), dt.date(2026, 1, 30)), ht.UNKNOWN_SERIES),
        (ht.HypothesisRequest(ht.Series(ht.SERIES_FX, "GBP/INR"), spec.NET_RISE,
                              dt.date(2026, 1, 2), dt.date(2026, 1, 30)), ht.UNKNOWN_SERIES),
        (_ask(spec.NET_RISE, 30, 2), ht.INVALID_RANGE),
        (ht.HypothesisRequest(_TEN_YEAR, spec.NET_RISE, dt.date(2025, 1, 2),
                              dt.date(2025, 1, 30)), ht.NO_OBSERVATIONS),
        (_ask(spec.ALWAYS_ABOVE, 2, 30), "THRESHOLD_REQUIRED"),
    ]:
        refused = await ht.run_hypothesis_test(db_session, request)
        assert isinstance(refused, ht.HypothesisRefused), request
        assert refused.reason_code == code
    assert (
        await db_session.execute(
            select(CalculationResult).where(
                CalculationResult.metric_id == ht.METRIC_HYPOTHESIS_TEST
            )
        )
    ).first() is None  # nothing stored


async def test_a_correction_re_tests_the_hypothesis(db_session: AsyncSession) -> None:
    """Item 2.3 meets 2.4: 16 January corrected from 4.24 to 4.16 - below
    15 January's 4.17 - turns 'rose every day 14-16 Jan' from supported
    into contradicted, as a new result; the old one is kept, superseded."""
    await _seed(db_session)
    original = await _run(db_session, _ask(spec.RISES_EVERY_PERIOD, 14, 16))
    assert original.value["outcome"] == spec.SUPPORTED

    old = (
        await db_session.execute(
            select(AcceptedFact).where(
                AcceptedFact.subject_id == treasury_curve_point_subject_id("BC_10YEAR"),
                AcceptedFact.metric_id == METRIC_US_TREASURY_PAR_YIELD_CURVE,
                AcceptedFact.status == "ACTIVE",
                func.lower(AcceptedFact.valid_range)
                == dt.datetime(2026, 1, 16, tzinfo=dt.UTC),
            )
        )
    ).scalar_one()
    now = dt.datetime.now(dt.UTC)
    assert old.knowledge_range.lower is not None
    old.knowledge_range = Range(lower=old.knowledge_range.lower, upper=now, bounds="[)")
    old.status = "SUPERSEDED"
    await db_session.flush()
    new = AcceptedFact(
        subject_type=old.subject_type, subject_id=old.subject_id, metric_id=old.metric_id,
        valid_range=old.valid_range, knowledge_range=Range(lower=now, upper=None, bounds="[)"),
        value={**old.value, "par_yield_pct": "4.16"}, status="ACTIVE",
    )
    db_session.add(new)
    await db_session.flush()
    old.superseded_by_id = new.id
    event = await record_correction_and_propagate(db_session, old_fact=old, new_fact=new)
    assert event.is_material

    [row] = await correction_recompute.recompute_for_correction(
        db_session, correction_event_id=event.id
    )
    assert (row.calculation_result_id, row.outcome) == (original.id, RECOMPUTE_RECOMPUTED)
    retested = await db_session.get(CalculationResult, row.new_calculation_result_id)
    assert retested is not None
    assert retested.value["outcome"] == spec.CONTRADICTED
    assert retested.value["opposing"][0]["values"] == ["4.17", "4.16"]
    await db_session.refresh(original)
    assert (original.status, original.superseded_by_id) == ("SUPERSEDED", retested.id)
    assert original.value["outcome"] == spec.SUPPORTED  # what was said is kept
