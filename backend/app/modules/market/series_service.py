"""Daily history for the instruments Compare charts: the five pilot
equities' closes and the benchmark curve points and GBP/USD
(benchmark_service.BENCHMARKS), from the same accepted_fact rows chat
and the quote overlays read, behind the same display-rights check.

Why it exists (TAL-GAP-001 G05, live 2026-12-08): Compare's chart was an
embedded TradingView widget showing AAPL at 348.47 (15-minute-delayed
third-party data) above cards showing Talvrin's 347.14, and it could not
load US10Y at all. One payload from this service now drives Compare's
chart, its table and its exports.

A series holds only days Talvrin has a fact for. A missing day is absent,
never filled in or carried forward.
"""

import datetime as dt
import uuid
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.market import benchmark_service, quote_service
from app.modules.market.models import AcceptedFact
from app.modules.market.pipeline.equity_ingest import METRIC_EQUITY_EOD_PRICE

UNIT_PRICE = "PRICE"
MAX_DAYS = 3650


@dataclass(frozen=True)
class SeriesPoint:
    date: dt.date
    value: Decimal
    #: The accepted_fact this value came from, so an answer built on the
    #: series can cite it in an evidence bundle.
    fact_id: uuid.UUID | None = None


@dataclass(frozen=True)
class Series:
    key: str
    unit: str  # benchmark_service.UNIT_PERCENT / UNIT_RATE, or UNIT_PRICE
    currency_code: str | None
    source: str
    points: tuple[SeriesPoint, ...]  # oldest first, one per date


@dataclass(frozen=True)
class _Target:
    subject_id: uuid.UUID
    metric_id: str
    value_key: str
    unit: str
    rights_profile_code: str
    source: str


async def _target_for(session: AsyncSession, key: str) -> _Target | None:
    """A key is a benchmark symbol ("UK 10Y Gilt") or an equity ticker,
    bare or exchange-qualified ("AAPL", "NASDAQ:AAPL"), resolved the same
    way chat resolves it (instrument_resolver.py, never fuzzy)."""
    spec = benchmark_service.BENCHMARKS_BY_SYMBOL.get(key)
    if spec is not None:
        return _Target(
            subject_id=spec.subject_id,
            metric_id=spec.metric_id,
            value_key=spec.value_key,
            unit=spec.unit,
            rights_profile_code=spec.rights_profile_code,
            source=spec.source,
        )
    instrument = await quote_service._resolve_equity(session, key)
    if instrument is None:
        return None
    return _Target(
        subject_id=instrument.id,
        metric_id=METRIC_EQUITY_EOD_PRICE,
        value_key="close_price",
        unit=UNIT_PRICE,
        rights_profile_code=quote_service.TWELVE_DATA_EQUITY_RIGHTS_PROFILE_CODE,
        source=quote_service.SOURCE_LABEL,
    )


async def get_series(
    session: AsyncSession, *, keys: list[str], days: int, today: dt.date | None = None
) -> dict[str, Series | None]:
    """One entry per key, in the order given. None means not available: an
    unknown key, display rights denied (fail closed), or no facts in the
    window. `days` counts back from today, capped at MAX_DAYS."""
    window = max(1, min(days, MAX_DAYS))
    start = dt.datetime.combine(
        (today or dt.datetime.now(dt.UTC).date()) - dt.timedelta(days=window),
        dt.time.min,
        tzinfo=dt.UTC,
    )
    allowed: dict[str, bool] = {}
    out: dict[str, Series | None] = {}
    for key in keys:
        target = await _target_for(session, key)
        if target is None:
            out[key] = None
            continue
        if target.rights_profile_code not in allowed:
            allowed[target.rights_profile_code] = await benchmark_service.display_allowed(
                session, target.rights_profile_code
            )
        if not allowed[target.rights_profile_code]:
            out[key] = None
            continue
        facts = (
            await session.execute(
                select(AcceptedFact)
                .where(
                    AcceptedFact.subject_id == target.subject_id,
                    AcceptedFact.metric_id == target.metric_id,
                    AcceptedFact.status == "ACTIVE",
                    func.lower(AcceptedFact.valid_range) >= start,
                )
                .order_by(func.lower(AcceptedFact.valid_range))
            )
        ).scalars()
        by_date: dict[dt.date, SeriesPoint] = {}
        currency: str | None = None
        for fact in facts:
            if fact.valid_range.lower is None:
                continue
            day = fact.valid_range.lower.date()
            # Ordered oldest first, so a later fact for the same day wins.
            by_date[day] = SeriesPoint(
                date=day, value=Decimal(str(fact.value[target.value_key])), fact_id=fact.id
            )
            if target.unit == UNIT_PRICE:
                currency = str(fact.value.get("currency_code") or "") or currency
        if not by_date:
            out[key] = None
            continue
        out[key] = Series(
            key=key,
            unit=target.unit,
            currency_code=currency,
            source=target.source,
            points=tuple(by_date[d] for d in sorted(by_date)),
        )
    return out
