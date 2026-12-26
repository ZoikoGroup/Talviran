"""Temporal replay (plan item 2.5, TAL-GAP-002 §9 INT-03.4, G13):

    Market replay answers what eligible evidence was public by a cutoff.
    System replay answers what Talvrin had recorded by a cutoff. Store
    effective period, source-publication time and system-recorded time
    separately. A reporting period ending before the cutoff does not make
    a later-published filing admissible.

The three times of an accepted fact, kept apart:

- effective period: valid_range - when the value applies in the world;
- source-publication time: the earliest publication time stated by a
  source behind the fact (market.source_artifact.published_at, through
  its PRIMARY/CONFIRMING observations);
- system-recorded time: knowledge_range - when Talvrin held it.

System replay picks the version whose knowledge_range contains the
cutoff. Market replay picks, among the versions provably public by the
cutoff, the one published last (so a correction published before the
cutoff wins, and one published after it does not). "Provably public":
the source states a publication time at or before the cutoff, or - when
it states none - the content was already there by then: the source's own
last-change time (HTTP Last-Modified, source_artifact.source_modified_at)
or Talvrin's fetch, whichever is earlier. Neither is the publication time
itself, only a "no later than". Verified live 2026-12-25: no daily price
or yield source Talvrin reads states a first-publication time (migration
0052). A value with no such proof by the cutoff may well have been
public, but nothing shows it: it is left out and named as an unknown
vintage, never assumed in.

A value whose effective period starts after the cutoff date is a future
record and never part of a replay at that cutoff, whatever its times.
REVOKED facts are never replayed.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.market.models import (
    AcceptedFact,
    FactObservationLink,
    SourceArtifact,
    SourceObservation,
)

#: Which time the replay is cut on.
MARKET = "MARKET"  # what was public by the cutoff (source-publication time)
SYSTEM = "SYSTEM"  # what Talvrin had recorded by the cutoff (knowledge time)
MODES = (MARKET, SYSTEM)

#: How a fact's public time is known.
STATED = "STATED"  # the source states when it published it
SOURCE_CHANGED_BY = "SOURCE_CHANGED_BY"  # public no later than the source's last change
FETCHED_BY = "FETCHED_BY"  # public no later than Talvrin's fetch

#: Why a value is not in a replay.
FUTURE_PERIOD = "FUTURE_PERIOD"  # its effective period starts after the cutoff
NOT_RECORDED = "NOT_RECORDED"  # system: Talvrin did not hold it at the cutoff
NOT_PUBLISHED = "NOT_PUBLISHED"  # market: every source published it after the cutoff
UNKNOWN_VINTAGE = "UNKNOWN_VINTAGE"  # market: no stated time, fetched after the cutoff
NO_VALUE = "NO_VALUE"  # Talvrin holds no value for that date at all


@dataclass(frozen=True)
class FactTimes:
    fact_id: uuid.UUID
    effective_from: dt.datetime
    #: The earliest publication time a source states; None if none does.
    published_at: dt.datetime | None
    #: When the fact was provably public: published_at, or else the
    #: earliest last-change or fetch of a source behind it. None if it
    #: has no source.
    public_by: dt.datetime | None
    public_basis: str | None  # STATED | SOURCE_CHANGED_BY | FETCHED_BY
    recorded_at: dt.datetime
    #: When Talvrin stopped holding this version (a correction); None if current.
    replaced_at: dt.datetime | None


@dataclass(frozen=True)
class ReplayValue:
    fact: AcceptedFact
    times: FactTimes


@dataclass(frozen=True)
class ReplayGap:
    reason: str
    #: The times of the versions left out, so the answer can say why.
    excluded: tuple[FactTimes, ...] = ()


async def fact_times(
    session: AsyncSession, facts: Sequence[AcceptedFact]
) -> dict[uuid.UUID, FactTimes]:
    """Each fact's three times. Public time comes only from the sources
    that support it (PRIMARY/CONFIRMING), never a conflicting one."""
    ids = [f.id for f in facts]
    sourced: dict[
        uuid.UUID, tuple[dt.datetime | None, dt.datetime | None, dt.datetime | None]
    ] = {}
    if ids:
        rows = await session.execute(
            select(
                FactObservationLink.accepted_fact_id,
                func.min(SourceArtifact.published_at),
                func.min(SourceArtifact.source_modified_at),
                func.min(SourceArtifact.retrieved_at),
            )
            .join(
                SourceObservation,
                SourceObservation.id == FactObservationLink.source_observation_id,
            )
            .join(SourceArtifact, SourceArtifact.id == SourceObservation.source_artifact_id)
            .where(
                FactObservationLink.accepted_fact_id.in_(ids),
                FactObservationLink.role.in_(("PRIMARY", "CONFIRMING")),
            )
            .group_by(FactObservationLink.accepted_fact_id)
        )
        sourced = {
            fact_id: (published, changed, fetched)
            for fact_id, published, changed, fetched in rows
        }
    out = {}
    for fact in facts:
        published, changed, fetched = sourced.get(fact.id, (None, None, None))
        public_by: dt.datetime | None
        if published is not None:
            public_by, basis = published, STATED
        elif changed is not None and (fetched is None or changed < fetched):
            public_by, basis = changed, SOURCE_CHANGED_BY
        elif fetched is not None:
            public_by, basis = fetched, FETCHED_BY
        else:
            public_by, basis = None, None
        assert fact.valid_range.lower is not None and fact.knowledge_range.lower is not None
        out[fact.id] = FactTimes(
            fact_id=fact.id,
            effective_from=fact.valid_range.lower,
            published_at=published,
            public_by=public_by,
            public_basis=basis,
            recorded_at=fact.knowledge_range.lower,
            replaced_at=fact.knowledge_range.upper,
        )
    return out


def _day_start(day: dt.date) -> dt.datetime:
    return dt.datetime.combine(day, dt.time.min, tzinfo=dt.UTC)


async def replay_value(
    session: AsyncSession,
    *,
    subject_id: uuid.UUID,
    metric_id: str,
    effective_on: dt.date,
    cutoff: dt.datetime,
    mode: str,
) -> ReplayValue | ReplayGap:
    """The value of one series on one effective date, as it stood at the
    cutoff under the chosen interpretation (module docstring)."""
    if mode not in MODES:
        raise ValueError(f"unknown replay mode {mode!r}")
    if _day_start(effective_on) > cutoff:
        return ReplayGap(FUTURE_PERIOD)
    versions = list(
        (
            await session.execute(
                select(AcceptedFact)
                .where(
                    AcceptedFact.subject_id == subject_id,
                    AcceptedFact.metric_id == metric_id,
                    AcceptedFact.status != "REVOKED",
                    text("market.accepted_fact.valid_range @> CAST(:at AS timestamptz)"),
                )
                .params(at=_day_start(effective_on))
            )
        ).scalars()
    )
    if not versions:
        return ReplayGap(NO_VALUE)
    times = await fact_times(session, versions)

    if mode == SYSTEM:
        for fact in versions:
            t = times[fact.id]
            if t.recorded_at <= cutoff and (t.replaced_at is None or cutoff < t.replaced_at):
                return ReplayValue(fact, t)
        return ReplayGap(NOT_RECORDED, tuple(times[f.id] for f in versions))

    public = [
        f for f in versions
        if (t := times[f.id]).public_by is not None and t.public_by <= cutoff
    ]
    if public:
        chosen = max(public, key=lambda f: (times[f.id].public_by, times[f.id].recorded_at))
        return ReplayValue(chosen, times[chosen.id])
    excluded = tuple(times[f.id] for f in versions)
    if any(t.public_basis != STATED for t in excluded):
        return ReplayGap(UNKNOWN_VINTAGE, excluded)
    return ReplayGap(NOT_PUBLISHED, excluded)
