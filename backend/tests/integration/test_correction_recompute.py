"""Plan item 2.3 step 2: a material correction's affected calculations are
recomputed by their own approved pipelines, in dependency order, and stop
rather than guess (calculation/correction_recompute.py).

The chain is real: a US Treasury's FedInvest price (fact) -> its risk
metrics R (treasury_risk_metrics_v1) -> a +50 bp scenario S on R
(treasury_yield_shock_v1). Correcting the price recomputes R, then S from
the new R; the old R and S stay, SUPERSEDED. An unapproved scenario method
stops S; an unapproved risk method stops R and blocks S. A second run
recomputes nothing final, retries what stopped (so approving the method
clears it), and a reviewer can keep the original instead.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Any, cast

import pytest
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import Range
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.audit.models import EventLog
from app.modules.calculation import correction_recompute
from app.modules.calculation.models import (
    RECOMPUTE_BLOCKED,
    RECOMPUTE_RECOMPUTED,
    RECOMPUTE_REVIEWED,
    RECOMPUTE_STOPPED,
    STATUS_APPROVED,
    STATUS_DRAFT,
    CalculationResult,
    CalculationSpecification,
)
from app.modules.calculation.pipeline import treasury_yield_shock_scenario as scenarios
from app.modules.market.models import AcceptedFact
from app.modules.market.pipeline.correction_propagation import record_correction_and_propagate
from app.modules.market.pipeline.treasury_price_ingest import METRIC_TREASURY_EOD_PRICE
from scripts.run_ingestion_worker import recompute_corrections
from tests.integration.test_treasury_scenarios import _UP_50, _seed


async def _scenario_and_correction(
    session: AsyncSession, *, corrected_clean: str = "101.000000"
) -> tuple[CalculationResult, CalculationResult, AcceptedFact]:
    """Seeds R, runs S, then corrects the price. Returns (R, S, new price)."""
    note_id = await _seed(session)
    computed = await scenarios.run_treasury_yield_shock(
        session, instrument_id=note_id, shock=_UP_50
    )
    assert isinstance(computed, scenarios.ScenarioComputed)
    scenario = await session.get(CalculationResult, computed.calculation_result_id)
    risk = await scenarios.latest_baseline(session, instrument_id=note_id)
    assert scenario is not None and risk is not None

    old_price = (
        await session.execute(
            select(AcceptedFact).where(
                AcceptedFact.subject_id == note_id,
                AcceptedFact.metric_id == METRIC_TREASURY_EOD_PRICE,
            )
        )
    ).scalar_one()
    now = dt.datetime.now(dt.UTC)
    assert old_price.knowledge_range.lower is not None
    old_price.knowledge_range = Range(
        lower=old_price.knowledge_range.lower, upper=now, bounds="[)"
    )
    old_price.status = "SUPERSEDED"
    await session.flush()
    new_price = AcceptedFact(
        subject_type=old_price.subject_type, subject_id=note_id,
        metric_id=METRIC_TREASURY_EOD_PRICE, valid_range=old_price.valid_range,
        knowledge_range=Range(lower=now, upper=None, bounds="[)"),
        value={**old_price.value, "clean_price": corrected_clean},
        status="ACTIVE",
    )
    session.add(new_price)
    await session.flush()
    old_price.superseded_by_id = new_price.id
    event = await record_correction_and_propagate(
        session, old_fact=old_price, new_fact=new_price
    )
    assert event.is_material
    await session.commit()
    return risk, scenario, new_price


async def _set_status(session: AsyncSession, code: str, status: str) -> None:
    spec = (
        await session.execute(
            select(CalculationSpecification).where(CalculationSpecification.code == code)
        )
    ).scalar_one()
    spec.status = status
    await session.flush()


async def test_a_correction_recomputes_the_chain_in_order_and_only_once(
    db_session: AsyncSession,
) -> None:
    risk, scenario, _ = await _scenario_and_correction(db_session)
    [event_id] = await correction_recompute.pending_corrections(db_session)

    rows = await correction_recompute.recompute_for_correction(
        db_session, correction_event_id=event_id
    )
    await db_session.commit()
    by_old = {r.calculation_result_id: r for r in rows}
    assert [r.calculation_result_id for r in rows] == [risk.id, scenario.id]  # inputs first
    assert by_old[risk.id].outcome == RECOMPUTED == by_old[scenario.id].outcome

    new_risk = await db_session.get(CalculationResult, by_old[risk.id].new_calculation_result_id)
    new_scenario = await db_session.get(
        CalculationResult, by_old[scenario.id].new_calculation_result_id
    )
    assert new_risk is not None and new_scenario is not None
    assert new_risk.value["inputs"]["clean_price"] == "101.000000"
    assert new_scenario.value["baseline"]["calculation_result_id"] == str(new_risk.id)
    assert Decimal(new_scenario.value["outputs"]["baseline_dirty_price"]) > Decimal(
        scenario.value["outputs"]["baseline_dirty_price"]
    )  # the price went up
    await db_session.refresh(risk)
    await db_session.refresh(scenario)
    assert (risk.status, risk.superseded_by_id) == ("SUPERSEDED", new_risk.id)
    assert (scenario.status, scenario.superseded_by_id) == ("SUPERSEDED", new_scenario.id)

    again = await correction_recompute.recompute_for_correction(
        db_session, correction_event_id=event_id
    )
    assert {r.id for r in again} == {r.id for r in rows}
    assert await correction_recompute.pending_corrections(db_session) == []


async def test_an_unapproved_scenario_method_stops_the_scenario(
    db_session: AsyncSession,
) -> None:
    risk, scenario, _ = await _scenario_and_correction(db_session)
    await _set_status(db_session, scenarios.SPEC_CODE, STATUS_DRAFT)
    [event_id] = await correction_recompute.pending_corrections(db_session)
    rows = {
        r.calculation_result_id: r
        for r in await correction_recompute.recompute_for_correction(
            db_session, correction_event_id=event_id
        )
    }
    assert rows[risk.id].outcome == RECOMPUTED
    assert (rows[scenario.id].outcome, rows[scenario.id].reason) == (
        RECOMPUTE_STOPPED, "METHOD_UNAPPROVED"
    )
    await db_session.refresh(scenario)
    assert scenario.status == "ACTIVE"  # not replaced by a guess


async def test_an_unapproved_risk_method_stops_it_and_blocks_what_is_built_on_it(
    db_session: AsyncSession,
) -> None:
    risk, scenario, _ = await _scenario_and_correction(db_session)
    await _set_status(db_session, "treasury_risk_metrics_v1", STATUS_DRAFT)
    [event_id] = await correction_recompute.pending_corrections(db_session)
    rows = {
        r.calculation_result_id: r
        for r in await correction_recompute.recompute_for_correction(
            db_session, correction_event_id=event_id
        )
    }
    assert rows[risk.id].outcome == RECOMPUTE_STOPPED
    assert "not APPROVED" in (rows[risk.id].reason or "")
    assert rows[scenario.id].outcome == RECOMPUTE_BLOCKED


RECOMPUTED = RECOMPUTE_RECOMPUTED


async def test_the_ingestion_worker_recomputes_pending_corrections(
    db_session: AsyncSession,
) -> None:
    """scripts/run_ingestion_worker.py's step: every pending correction is
    recomputed once; a stopped calculation is a warning, not a page."""
    await _scenario_and_correction(db_session)
    await _set_status(db_session, scenarios.SPEC_CODE, STATUS_DRAFT)
    await db_session.commit()

    @asynccontextmanager
    async def same_session() -> AsyncIterator[AsyncSession]:
        yield db_session

    warnings = await recompute_corrections(cast(Any, same_session))
    assert len(warnings) == 1 and "stopped (METHOD_UNAPPROVED)" in warnings[0]
    # Still waiting: retried, and warned about, on the next run too.
    assert len(await correction_recompute.pending_corrections(db_session)) == 1
    assert len(await recompute_corrections(cast(Any, same_session))) == 1

    # Approving the method clears it on the next run.
    await _set_status(db_session, scenarios.SPEC_CODE, STATUS_APPROVED)
    await db_session.commit()
    assert await recompute_corrections(cast(Any, same_session)) == []
    assert await correction_recompute.pending_corrections(db_session) == []
    assert await recompute_corrections(cast(Any, same_session)) == []


async def test_a_stopped_calculation_is_retried_once_its_method_is_approved(
    db_session: AsyncSession,
) -> None:
    risk, scenario, _ = await _scenario_and_correction(db_session)
    await _set_status(db_session, "treasury_risk_metrics_v1", STATUS_DRAFT)
    [event_id] = await correction_recompute.pending_corrections(db_session)
    first = {
        r.calculation_result_id: r.outcome
        for r in await correction_recompute.recompute_for_correction(
            db_session, correction_event_id=event_id
        )
    }
    assert first == {risk.id: RECOMPUTE_STOPPED, scenario.id: RECOMPUTE_BLOCKED}

    await _set_status(db_session, "treasury_risk_metrics_v1", STATUS_APPROVED)
    rows = {
        r.calculation_result_id: r
        for r in await correction_recompute.recompute_for_correction(
            db_session, correction_event_id=event_id
        )
    }
    assert {k: r.outcome for k, r in rows.items()} == {
        risk.id: RECOMPUTED, scenario.id: RECOMPUTED
    }
    assert {r.attempts for r in rows.values()} == {2}  # the same rows, retried
    await db_session.refresh(scenario)
    assert scenario.status == "SUPERSEDED"


async def test_a_reviewer_can_keep_the_original_and_it_is_not_retried(
    db_session: AsyncSession,
) -> None:
    risk, scenario, _ = await _scenario_and_correction(db_session)
    await _set_status(db_session, scenarios.SPEC_CODE, STATUS_DRAFT)
    [event_id] = await correction_recompute.pending_corrections(db_session)
    await correction_recompute.recompute_for_correction(db_session, correction_event_id=event_id)
    assert [r.calculation_result_id for r in await correction_recompute.needing_review(
        db_session
    )] == [scenario.id]

    with pytest.raises(correction_recompute.NotReviewable):  # only a stopped one
        await correction_recompute.mark_reviewed(
            db_session, correction_event_id=event_id, calculation_result_id=risk.id,
            note="n", reviewer="r",
        )
    with pytest.raises(correction_recompute.NotReviewable):  # a note is required
        await correction_recompute.mark_reviewed(
            db_session, correction_event_id=event_id, calculation_result_id=scenario.id,
            note=" ", reviewer="r",
        )
    row = await correction_recompute.mark_reviewed(
        db_session, correction_event_id=event_id, calculation_result_id=scenario.id,
        note="Scenario method awaiting sign-off; original kept.", reviewer="Methodology",
    )
    assert row.outcome == RECOMPUTE_REVIEWED
    assert await correction_recompute.needing_review(db_session) == []
    assert await correction_recompute.pending_corrections(db_session) == []
    audit = (
        await db_session.execute(
            select(EventLog).where(
                EventLog.event_type == "calculation.correction_recompute.reviewed",
                EventLog.subject_id == str(scenario.id),
            )
        )
    ).scalar_one()
    assert audit.payload is not None and audit.payload["reviewer"] == "Methodology"

    # Approving the method later does not reopen a reviewed calculation.
    await _set_status(db_session, scenarios.SPEC_CODE, STATUS_APPROVED)
    again = await correction_recompute.recompute_for_correction(
        db_session, correction_event_id=event_id
    )
    assert {r.calculation_result_id: r.outcome for r in again}[scenario.id] == RECOMPUTE_REVIEWED
