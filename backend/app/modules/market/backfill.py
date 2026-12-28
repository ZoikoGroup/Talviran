"""Back-filling the days an outage missed (2026-12-25 E2E, D2).

The ingestion worker used to take only the newest few days from each
feed (the newest 5 curve dates, the newest CPI month, one equity close),
so a run missed for longer than that left a hole that never closed: on
the dev database the US Treasury curve lacked 9-17 Dec 2026, the gilt
curve 22 Oct-30 Nov, ONS CPI August and September, and most Apple
closes. Answers named the gaps honestly, but nothing ever filled them.

Each run now ingests, from what its source returns, the newest few
dates (re-confirming them, or picking up a same-day revision) plus every
date in the back-fill window that Talvrin holds no value for. A date
already held is skipped, so a run costs about what it did before. A date
the source does not publish (a weekend, a holiday) is simply not in its
feed: nothing is filled in or carried forward.

Only the BoE gilt curve needs to know which days to expect: its regular
file holds the current month only, and its archive is a 39 MB download,
fetched only when an England business day in the window has no value.
The BoE published on exactly the England business days for all of
2025-2026 (checked against the archive 2026-12-25), so that calendar
never asks for a day the archive cannot have.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Iterable

import holidays
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.market.models import AcceptedFact

#: How far back a run looks for missed days: a quarter, long enough for
#: any outage someone would not otherwise notice, short enough that the
#: sources return it in one request.
BACKFILL_DAYS = 92
#: Monthly and yearly series (ONS CPI, World Bank) publish late and
#: rarely; their window is two years of periods.
MACRO_BACKFILL_DAYS = 731
#: The newest dates re-ingested every run whether held or not.
RECENT_DATES = 5


def backfill_since(today: dt.date, days: int = BACKFILL_DAYS) -> dt.date:
    return today - dt.timedelta(days=days)


async def held_value_dates(
    session: AsyncSession,
    *,
    metric_id: str,
    since: dt.date,
    subject_id: uuid.UUID | None = None,
) -> set[dt.date]:
    """The days (start of each value's effective period) from `since` on
    that Talvrin holds a value for - for one subject, or for any subject
    of the metric (a file such as FedInvest's, one value per security)."""
    start = func.lower(AcceptedFact.valid_range)
    stmt = select(start).where(
        AcceptedFact.metric_id == metric_id,
        AcceptedFact.status == "ACTIVE",
        start >= dt.datetime.combine(since, dt.time.min, tzinfo=dt.UTC),
    )
    if subject_id is not None:
        stmt = stmt.where(AcceptedFact.subject_id == subject_id)
    rows = (await session.execute(stmt.distinct())).scalars().all()
    return {value.astimezone(dt.UTC).date() for value in rows if value is not None}


def dates_to_ingest(
    feed_dates: Iterable[dt.date],
    held: set[dt.date],
    *,
    since: dt.date,
    recent: int = RECENT_DATES,
) -> set[dt.date]:
    """The newest `recent` dates the feed has, plus every feed date from
    `since` on that is not held."""
    if recent < 1:
        raise ValueError(f"recent must be at least 1, got {recent}")
    dates = sorted(set(feed_dates))
    return set(dates[-recent:]) | {d for d in dates if d >= since and d not in held}


def england_business_days(start: dt.date, end: dt.date) -> list[dt.date]:
    """Weekdays from start to end inclusive that are not England & Wales
    bank holidays - the days the BoE publishes its curve."""
    if end < start:
        return []
    bank_holidays = holidays.country_holidays(
        "GB", subdiv="ENG", years=range(start.year, end.year + 1)
    )
    days = []
    day = start
    while day <= end:
        if day.weekday() < 5 and day not in bank_holidays:
            days.append(day)
        day += dt.timedelta(days=1)
    return days
