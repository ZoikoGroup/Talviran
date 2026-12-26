"""Plan item 2.5 (G13; TAL-GAP-003 V16, V17): market replay against system
replay at a cutoff (market/replay.py).

Values are the US Treasury's real January 2026 10-year par yields from the
captured fixture, through the real ingest path (9 Jan 4.18, 12 Jan 4.19,
14 Jan 4.15). Only the publication and fetch times are set by each test,
since those are what replay decides on.
"""

from __future__ import annotations

import datetime as dt
import uuid
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import Range
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.evidence.service import ResearchAnswer, assemble_research_answer
from app.modules.market import replay
from app.modules.market.models import (
    AcceptedFact,
    FactObservationLink,
    SourceObservation,
)
from app.modules.market.pipeline.treasury_curve_ingest import (
    METRIC_US_TREASURY_PAR_YIELD_CURVE,
    ingest_treasury_curve_point_candidate,
    treasury_curve_point_subject_id,
)
from tests.integration.test_evidence_research_answer import (
    _seed_capability_and_jurisdiction,
)
from tests.integration.test_evidence_research_answer import (
    _seed_rights_profile as _seed_display_profile,
)
from tests.integration.test_treasury_curve_ingest import (
    _parse_fixture,
    _seed_rights_profile,
    _seed_source_artifact,
)

_TEN_YEAR = treasury_curve_point_subject_id("BC_10YEAR")


def _at(day: int, hour: int = 12, month: int = 1) -> dt.datetime:
    return dt.datetime(2026, month, day, hour, tzinfo=dt.UTC)


async def _ingest(
    session: AsyncSession,
    curve_day: int,
    *,
    published: dt.datetime | None,
    fetched: dt.datetime,
    changed: dt.datetime | None = None,
    profile_id: uuid.UUID | None = None,
) -> AcceptedFact:
    """The real 10-year point for 2026-01-<curve_day>, from an artifact
    published and fetched at the given times."""
    profile_id = profile_id or await _seed_rights_profile(session)
    artifact = await _seed_source_artifact(session)
    artifact.retrieved_at, artifact.published_at = fetched, published
    artifact.source_modified_at = changed
    point = next(
        p for p in _parse_fixture()
        if p.tenor_field == "BC_10YEAR" and p.curve_date == dt.date(2026, 1, curve_day)
    )
    await ingest_treasury_curve_point_candidate(
        session, candidate=point, source_artifact_id=artifact.id, source_code="treasury",
        dataset_code="par-yield-curve", rights_profile_id=profile_id, fetched_at=fetched,
    )
    await session.flush()
    return (
        await session.execute(
            select(AcceptedFact).where(
                AcceptedFact.subject_id == _TEN_YEAR,
                AcceptedFact.metric_id == METRIC_US_TREASURY_PAR_YIELD_CURVE,
                AcceptedFact.status == "ACTIVE",
                AcceptedFact.valid_range.contains(_at(curve_day)),
            )
        )
    ).scalar_one()


async def _correct(
    session: AsyncSession, old: AcceptedFact, *, value: str, published: dt.datetime,
    fetched: dt.datetime,
) -> AcceptedFact:
    """A corrected version of `old`, from a later artifact."""
    assert old.knowledge_range.lower is not None
    old.knowledge_range = Range(lower=old.knowledge_range.lower, upper=fetched, bounds="[)")
    old.status = "SUPERSEDED"
    new = AcceptedFact(
        subject_type=old.subject_type, subject_id=old.subject_id, metric_id=old.metric_id,
        valid_range=old.valid_range, knowledge_range=Range(lower=fetched, upper=None, bounds="[)"),
        value={**old.value, "par_yield_pct": value}, status="ACTIVE",
    )
    session.add(new)
    await session.flush()
    old.superseded_by_id = new.id
    artifact = await _seed_source_artifact(session)
    artifact.retrieved_at, artifact.published_at = fetched, published
    observation = SourceObservation(
        source_artifact_id=artifact.id, rights_profile_id=await _seed_rights_profile(session),
        subject_type=old.subject_type, subject_id=old.subject_id, metric_id=old.metric_id,
        semantic_observation_key=uuid.uuid4().hex, raw_value=new.value,
        valid_from=dt.date(2026, 1, 14), observed_at=fetched,
    )
    session.add(observation)
    await session.flush()
    session.add(
        FactObservationLink(
            accepted_fact_id=new.id, source_observation_id=observation.id, role="PRIMARY"
        )
    )
    await session.flush()
    return new


async def _value(
    session: AsyncSession, day: int, cutoff: dt.datetime, mode: str
) -> replay.ReplayValue | replay.ReplayGap:
    return await replay.replay_value(
        session, subject_id=_TEN_YEAR, metric_id=METRIC_US_TREASURY_PAR_YIELD_CURVE,
        effective_on=dt.date(2026, 1, day), cutoff=cutoff, mode=mode,
    )


async def test_v17_public_by_the_cutoff_but_recorded_after_it(db_session: AsyncSession) -> None:
    """Published 10 Jan, ingested 20 Jan, cutoff 15 Jan: market replay may
    use it; system replay excludes it."""
    fact = await _ingest(db_session, 9, published=_at(10), fetched=_at(20))
    market = await _value(db_session, 9, _at(15), replay.MARKET)
    assert isinstance(market, replay.ReplayValue) and market.fact.id == fact.id
    assert market.fact.value["par_yield_pct"] == "4.18"
    assert (market.times.public_basis, market.times.public_by) == (replay.STATED, _at(10))
    assert market.times.recorded_at == _at(20)

    system = await _value(db_session, 9, _at(15), replay.SYSTEM)
    assert isinstance(system, replay.ReplayGap) and system.reason == replay.NOT_RECORDED
    # After it was recorded, system replay has it too.
    assert isinstance(await _value(db_session, 9, _at(21), replay.SYSTEM), replay.ReplayValue)


async def test_v16_an_earlier_period_does_not_make_a_later_publication_admissible(
    db_session: AsyncSession,
) -> None:
    """Effective 9 Jan (before the cutoff) but published 20 Jan: not public
    by the 15 Jan cutoff."""
    await _ingest(db_session, 9, published=_at(20), fetched=_at(20))
    gap = await _value(db_session, 9, _at(15), replay.MARKET)
    assert isinstance(gap, replay.ReplayGap) and gap.reason == replay.NOT_PUBLISHED
    assert [t.published_at for t in gap.excluded] == [_at(20)]


async def test_without_a_stated_time_only_a_fetch_proves_publication(
    db_session: AsyncSession,
) -> None:
    await _ingest(db_session, 9, published=None, fetched=_at(12))
    await _ingest(db_session, 12, published=None, fetched=_at(20))
    # Fetched 12 Jan: provably public by the 15 Jan cutoff.
    early = await _value(db_session, 9, _at(15), replay.MARKET)
    assert isinstance(early, replay.ReplayValue)
    assert (early.times.public_basis, early.times.public_by) == (replay.FETCHED_BY, _at(12))
    # Fetched 20 Jan, no stated time: maybe public, but nothing shows it.
    late = await _value(db_session, 12, _at(15), replay.MARKET)
    assert isinstance(late, replay.ReplayGap) and late.reason == replay.UNKNOWN_VINTAGE


async def test_the_sources_own_last_change_is_an_earlier_bound(
    db_session: AsyncSession,
) -> None:
    """No stated publication time, fetched 20 Jan, but the source says the
    file last changed on 13 Jan: public by the 15 Jan cutoff."""
    await _ingest(db_session, 12, published=None, fetched=_at(20), changed=_at(13))
    found = await _value(db_session, 12, _at(15), replay.MARKET)
    assert isinstance(found, replay.ReplayValue)
    assert (found.times.public_basis, found.times.public_by) == (
        replay.SOURCE_CHANGED_BY, _at(13)
    )
    assert found.fact.value["par_yield_pct"] == "4.19"


async def test_a_last_change_after_the_fetch_is_no_earlier_bound(
    db_session: AsyncSession,
) -> None:
    await _ingest(db_session, 13, published=None, fetched=_at(20), changed=_at(22))
    late = await _value(db_session, 13, _at(21), replay.MARKET)
    assert isinstance(late, replay.ReplayValue)
    assert (late.times.public_basis, late.times.public_by) == (replay.FETCHED_BY, _at(20))


async def test_a_correction_counts_only_from_when_it_was_published(
    db_session: AsyncSession,
) -> None:
    original = await _ingest(db_session, 14, published=_at(14, 22), fetched=_at(14, 23))
    corrected = await _correct(
        db_session, original, value="4.16", published=_at(18), fetched=_at(18, 1)
    )
    for mode in replay.MODES:
        before = await _value(db_session, 14, _at(15), mode)
        assert isinstance(before, replay.ReplayValue) and before.fact.id == original.id
        assert before.fact.value["par_yield_pct"] == "4.15"
        after = await _value(db_session, 14, _at(20), mode)
        assert isinstance(after, replay.ReplayValue) and after.fact.id == corrected.id
        assert Decimal(after.fact.value["par_yield_pct"]) == Decimal("4.16")


async def test_future_records_and_missing_dates(db_session: AsyncSession) -> None:
    await _ingest(db_session, 14, published=_at(14, 22), fetched=_at(14, 23))
    for mode in replay.MODES:
        future = await _value(db_session, 14, _at(13), mode)
        assert isinstance(future, replay.ReplayGap) and future.reason == replay.FUTURE_PERIOD
        # 19 Jan 2026 (Martin Luther King Day): no value held at all.
        none = await _value(db_session, 19, _at(25), mode)
        assert isinstance(none, replay.ReplayGap) and none.reason == replay.NO_VALUE


async def test_an_unknown_mode_is_refused(db_session: AsyncSession) -> None:
    try:
        await _value(db_session, 14, _at(15), "MODEL")
    except ValueError:
        return
    raise AssertionError("an unknown replay mode must be refused")



# --- The chat (step 3): each answer says which time it was cut on. ---


async def _ask(session: AsyncSession, question: str, *, seed: bool = True) -> ResearchAnswer:
    if seed:
        await _seed_capability_and_jurisdiction(session)
        await _seed_display_profile(session, code="treasury.yield-curve", actions=["display"])
    return await assemble_research_answer(
        session, query_text=question, principal_id=None, account_id=None
    )


async def test_chat_market_replay_uses_publication_time(db_session: AsyncSession) -> None:
    """Published 10 Jan, recorded 20 Jan: public by 15 Jan, so market
    replay shows it and says it was cut on publication time."""
    await _ingest(db_session, 9, published=_at(10), fetched=_at(20))
    answer = await _ask(db_session, "What was public on the US Treasury curve by 15 January 2026?")

    assert answer.facts is not None and answer.evidence_bundle_id is not None
    rows = dict(answer.facts.rows)
    assert rows["10 Year"] == "4.18%"
    assert rows["Effective date"] == "2026-01-09"
    assert rows["Cut on"] == "source publication time, end of 2026-01-15 (UTC)"
    assert rows["Public no later than"] == "2026-01-10 12:00 UTC"
    assert "the publication time the source states" in answer.text
    # The other tenors were never ingested here: named, not filled in.
    others = "1 Month, 3 Month, 6 Month, 1 Year, 2 Year, 5 Year, 20 Year, 30 Year"
    assert rows[f"Not shown: {others}"] == "no value held"


async def test_chat_system_replay_names_what_was_not_yet_recorded(
    db_session: AsyncSession,
) -> None:
    """The same value, asked as what Talvrin knew on 15 Jan: it was only
    recorded on 20 Jan, so nothing is shown and the date is named."""
    await _ingest(db_session, 9, published=_at(10), fetched=_at(20))
    answer = await _ask(
        db_session, "What did Talvrin know about the US Treasury curve on 15 January 2026?"
    )

    assert answer.facts is None and answer.evidence_bundle_id is None
    assert "as recorded by Talvrin by the end of 2026-01-15 (UTC)" in answer.text
    assert "2026-01-09: not yet recorded by Talvrin by the cutoff" in answer.text

    later = await _ask(
        db_session, "What did Talvrin know about the US Treasury curve on 21 January 2026?",
        seed=False,
    )
    assert later.facts is not None
    rows = dict(later.facts.rows)
    assert rows["10 Year"] == "4.18%"
    assert rows["Cut on"] == "Talvrin's recorded time, end of 2026-01-21 (UTC)"
    assert rows["Recorded by Talvrin"] == "2026-01-20 12:00 UTC"


async def test_chat_market_replay_names_an_unknown_vintage(db_session: AsyncSession) -> None:
    """12 Jan states no publication time and was fetched on 20 Jan, so by
    15 Jan nothing shows it was public: the answer falls back to 9 Jan and
    names 12 Jan as an unknown vintage, never assuming it in."""
    profile_id = await _seed_rights_profile(db_session)
    await _ingest(db_session, 9, published=_at(10), fetched=_at(10, 13), profile_id=profile_id)
    await _ingest(db_session, 12, published=None, fetched=_at(20), profile_id=profile_id)
    answer = await _ask(db_session, "what was published by 15 January 2026 on US treasuries")

    assert answer.facts is not None
    rows = dict(answer.facts.rows)
    assert rows["Effective date"] == "2026-01-09"
    assert rows["10 Year"] == "4.18%"
    assert rows["Left out: 2026-01-12"] == (
        "held, but nothing shows it was public by the cutoff (unknown vintage)"
    )
    assert "named in the table with the reason" in answer.text


async def test_chat_market_replay_with_no_series_asks_for_one(db_session: AsyncSession) -> None:
    answer = await _ask(db_session, "What was public by 15 January 2026?")
    assert answer.facts is None and answer.evidence_bundle_id is None
    assert "name the series" in answer.text
    assert "US Treasury par yield curve and the UK gilt spot curve" in answer.text
