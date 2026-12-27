"""Plan item 2.3 step 3: the notice beside a saved answer a material
correction reached (evidence/correction_notice.py).

Uses test_correction_recompute's real chain: a Treasury's FedInvest price
-> risk metrics R -> a +50 bp scenario S, then a corrected price. An
answer citing R and S is told what was corrected and, per calculation,
whether it has been recalculated yet. The values are shown only while
every source behind the corrected fact allows display.
"""

from __future__ import annotations

import datetime as dt
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.calculation import correction_recompute
from app.modules.calculation.models import STATUS_DRAFT
from app.modules.calculation.pipeline import treasury_yield_shock_scenario as scenarios
from app.modules.evidence.correction_notice import (
    STATUS_NEEDS_REVIEW,
    STATUS_PENDING,
    STATUS_RECALCULATED,
    STATUS_REVIEWED,
    Recalculation,
    correction_notices,
)
from app.modules.evidence.models import EvidenceBundle, EvidenceMember
from app.modules.market.models import AcceptedFact, CorrectionEvent, FactObservationLink
from tests.integration.test_correction_recompute import _scenario_and_correction, _set_status


async def _cite(
    session: AsyncSession, message_id: uuid.UUID, members: list[EvidenceMember]
) -> None:
    bundle = EvidenceBundle(
        purpose_type="RESEARCH_ANSWER", knowledge_time=dt.datetime.now(dt.UTC),
        research_message_id=message_id,
    )
    session.add(bundle)
    await session.flush()
    for member in members:
        member.evidence_bundle_id = bundle.id
        session.add(member)
    await session.flush()
    bundle.status = "READY"  # members first, then sealed (migration 0056)
    await session.flush()


async def _link_like_old(session: AsyncSession, old: uuid.UUID, new: AcceptedFact) -> None:
    """Give the corrected fact the old fact's source observations, as
    reconcile.py does for a real correction."""
    for link in (
        await session.execute(
            select(FactObservationLink).where(FactObservationLink.accepted_fact_id == old)
        )
    ).scalars().all():
        session.add(
            FactObservationLink(
                accepted_fact_id=new.id,
                source_observation_id=link.source_observation_id,
                role=link.role,
            )
        )
    await session.flush()


async def test_a_notice_says_what_changed_and_follows_the_recompute(
    db_session: AsyncSession,
) -> None:
    risk, scenario, new_price = await _scenario_and_correction(db_session)
    event = (
        await db_session.execute(
            select(CorrectionEvent).where(CorrectionEvent.new_fact_id == new_price.id)
        )
    ).scalar_one()
    cites_both, cites_fact = uuid.uuid4(), uuid.uuid4()
    await _cite(db_session, cites_both, [
        EvidenceMember(kind="CALCULATION", calculation_result_id=risk.id),
        EvidenceMember(kind="CALCULATION", calculation_result_id=scenario.id),
    ])
    await _cite(db_session, cites_fact, [
        EvidenceMember(kind="FACT", accepted_fact_id=event.old_fact_id),
    ])
    corrections = {cites_both: event.id, cites_fact: event.id}

    # The corrected fact has no source observation yet: no values shown.
    notices = await correction_notices(db_session, corrections=corrections)
    assert notices[cites_both].explanation is None
    assert (notices[cites_both].old_value, notices[cites_both].new_value) == (None, None)
    assert notices[cites_both].label == "Treasury end-of-day price"
    assert notices[cites_both].recalculations == (
        Recalculation("duration and DV01", STATUS_PENDING),
        Recalculation("yield scenario", STATUS_PENDING),
    )
    assert notices[cites_fact].recalculations == ()

    await _link_like_old(db_session, event.old_fact_id, new_price)
    notices = await correction_notices(db_session, corrections=corrections)
    assert notices[cites_both].explanation == event.explanation
    assert notices[cites_both].new_value == "101.000000"
    assert notices[cites_both].old_value not in (None, "101.000000")

    await correction_recompute.recompute_for_correction(
        db_session, correction_event_id=event.id
    )
    notices = await correction_notices(db_session, corrections=corrections)
    assert {r.status for r in notices[cites_both].recalculations} == {STATUS_RECALCULATED}


async def test_a_stopped_recompute_is_shown_as_needing_review(
    db_session: AsyncSession,
) -> None:
    risk, scenario, new_price = await _scenario_and_correction(db_session)
    await _set_status(db_session, scenarios.SPEC_CODE, STATUS_DRAFT)
    [event_id] = await correction_recompute.pending_corrections(db_session)
    message_id = uuid.uuid4()
    await _cite(db_session, message_id, [
        EvidenceMember(kind="CALCULATION", calculation_result_id=scenario.id),
    ])
    await correction_recompute.recompute_for_correction(
        db_session, correction_event_id=event_id
    )
    notices = await correction_notices(db_session, corrections={message_id: event_id})
    assert notices[message_id].recalculations == (
        Recalculation("yield scenario", STATUS_NEEDS_REVIEW),
    )
    await correction_recompute.mark_reviewed(
        db_session, correction_event_id=event_id, calculation_result_id=scenario.id,
        note="Kept pending sign-off.", reviewer="Methodology",
    )
    notices = await correction_notices(db_session, corrections={message_id: event_id})
    assert notices[message_id].recalculations == (
        Recalculation("yield scenario", STATUS_REVIEWED),
    )
    # An unknown correction gives no notice.
    assert await correction_notices(db_session, corrections={message_id: uuid.uuid4()}) == {}
