"""Benchmark read path: the gilt and Treasury curve points and GBP/USD
that the Markets catalog lists as live (frontend data/globalAssets.ts's
VERIFIED_LIVE_SYMBOLS), served from the same accepted_fact rows chat's
evidence/service.py answers from, behind the same display-rights check.

Why it exists (TAL-GAP-001 G03, live 2026-12-08): the UK 10Y read
5.162932% on Home and in chat but a frozen 4.216% on Markets and
Watchlists, and the US 10Y 5.01% on Home but 4.327% on Markets. Home
built its tickers here-and-now from the curve, Markets from a static
catalog literal. Now Home's tickers and the Markets/Watchlists/Compare
overlay both come from get_benchmark_quotes, and both format through
format_benchmark_value, so one instrument has one value and one spelling.

Read-only against already-ingested facts, like quote_service.py.
"""

import datetime as dt
import uuid
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.market.freshness import compute_freshness
from app.modules.market.models import AcceptedFact
from app.modules.market.pipeline.curve_ingest import (
    METRIC_UK_GILT_NOMINAL_SPOT_CURVE,
    curve_point_subject_id,
)
from app.modules.market.pipeline.fx_ingest import METRIC_FX_SPOT_RATE, fx_pair_subject_id
from app.modules.market.pipeline.treasury_curve_ingest import (
    METRIC_US_TREASURY_PAR_YIELD_CURVE,
    treasury_curve_point_subject_id,
)
from app.modules.rights.engine import RightsDecision, evaluate_action
from app.modules.rights.models import RightsProfile

UNIT_PERCENT = "PERCENT"
UNIT_RATE = "RATE"


@dataclass(frozen=True)
class BenchmarkSpec:
    symbol: str  # the catalog symbol the frontend keys on, e.g. "UK 10Y Gilt"
    metric_id: str
    subject_id: uuid.UUID
    value_key: str
    unit: str
    rights_profile_code: str
    source: str


def _uk(tenor: str) -> BenchmarkSpec:
    return BenchmarkSpec(
        symbol=f"UK {tenor}Y Gilt",
        metric_id=METRIC_UK_GILT_NOMINAL_SPOT_CURVE,
        subject_id=curve_point_subject_id(Decimal(tenor)),
        value_key="spot_rate_pct",
        unit=UNIT_PERCENT,
        rights_profile_code="boe.yield-curve",
        source="Bank of England nominal spot curve",
    )


def _us(tenor: str) -> BenchmarkSpec:
    return BenchmarkSpec(
        symbol=f"US {tenor}Y Treasury",
        metric_id=METRIC_US_TREASURY_PAR_YIELD_CURVE,
        subject_id=treasury_curve_point_subject_id(f"BC_{tenor}YEAR"),
        value_key="par_yield_pct",
        unit=UNIT_PERCENT,
        rights_profile_code="treasury.yield-curve",
        source="US Treasury par yield curve",
    )


BENCHMARKS: tuple[BenchmarkSpec, ...] = (
    _uk("2"),
    _uk("5"),
    _uk("10"),
    _uk("30"),
    _us("2"),
    _us("5"),
    _us("10"),
    _us("20"),
    _us("30"),
    BenchmarkSpec(
        symbol="GBP/USD",
        metric_id=METRIC_FX_SPOT_RATE,
        subject_id=fx_pair_subject_id("GBP", "USD"),
        value_key="rate",
        unit=UNIT_RATE,
        rights_profile_code="frankfurter.fx",
        source="Frankfurter (ECB-blended rates)",
    ),
)
BENCHMARKS_BY_SYMBOL = {spec.symbol: spec for spec in BENCHMARKS}


@dataclass(frozen=True)
class BenchmarkQuote:
    symbol: str
    value: Decimal
    unit: str
    #: The market date the value applies to (the fact's valid_range start),
    #: not when Talvrin ingested it.
    as_of: dt.date
    freshness: str
    source: str
    previous_value: Decimal | None
    previous_as_of: dt.date | None


def format_benchmark_value(value: Decimal, unit: str) -> str:
    """The one display spelling every surface uses: a yield to 3 decimal
    places with a % sign (5.163%), a rate to 4 (1.2984)."""
    if unit == UNIT_PERCENT:
        return f"{value:.3f}%"
    return f"{value:.4f}"


def format_benchmark_change(quote: BenchmarkQuote) -> str | None:
    """A yield move in basis points, a rate move in rate units; None when
    there is no earlier day to compare against (never a claimed zero)."""
    if quote.previous_value is None:
        return None
    delta = quote.value - quote.previous_value
    arrow = "▲" if delta > 0 else "▼" if delta < 0 else "▶"
    if quote.unit == UNIT_PERCENT:
        return f"{arrow} {abs(delta) * 100:.1f} bps"
    return f"{arrow} {abs(delta):.4f}"


async def _display_allowed(session: AsyncSession, rights_profile_code: str) -> bool:
    profile_id = (
        await session.execute(
            select(RightsProfile.id).where(RightsProfile.code == rights_profile_code)
        )
    ).scalar_one_or_none()
    return await evaluate_action(session, "display", profile_id) is RightsDecision.ALLOW


async def _latest_two(session: AsyncSession, spec: BenchmarkSpec) -> list[AcceptedFact]:
    """The two most recent days' ACTIVE facts, newest first - the same
    ordering market/queries.py::latest_accepted_fact uses, so the value
    here is always the one chat reads."""
    return list(
        (
            await session.execute(
                select(AcceptedFact)
                .where(
                    AcceptedFact.subject_id == spec.subject_id,
                    AcceptedFact.metric_id == spec.metric_id,
                    AcceptedFact.status == "ACTIVE",
                )
                .order_by(func.lower(AcceptedFact.valid_range).desc())
                .limit(2)
            )
        ).scalars()
    )


async def get_benchmark_quotes(
    session: AsyncSession, *, symbols: list[str] | None = None, now: dt.datetime | None = None
) -> dict[str, BenchmarkQuote | None]:
    """One entry per benchmark (all of them unless `symbols` narrows it), in
    BENCHMARKS order. None means not available: an unknown symbol, display
    rights denied (fail closed), or no ingested fact yet."""
    moment = now or dt.datetime.now(dt.UTC)
    wanted = [s.symbol for s in BENCHMARKS] if symbols is None else symbols
    allowed: dict[str, bool] = {}
    out: dict[str, BenchmarkQuote | None] = {}
    for symbol in wanted:
        spec = BENCHMARKS_BY_SYMBOL.get(symbol)
        if spec is None:
            out[symbol] = None
            continue
        if spec.rights_profile_code not in allowed:
            allowed[spec.rights_profile_code] = await _display_allowed(
                session, spec.rights_profile_code
            )
        if not allowed[spec.rights_profile_code]:
            out[symbol] = None
            continue
        facts = await _latest_two(session, spec)
        latest = facts[0] if facts else None
        valid_from = latest.valid_range.lower if latest is not None else None
        if latest is None or valid_from is None:
            out[symbol] = None
            continue
        assert latest.knowledge_range.lower is not None  # our own rows always set this
        previous = facts[1] if len(facts) > 1 else None
        out[symbol] = BenchmarkQuote(
            symbol=symbol,
            value=Decimal(str(latest.value[spec.value_key])),
            unit=spec.unit,
            as_of=valid_from.date(),
            freshness=compute_freshness(
                metric_id=spec.metric_id,
                knowledge_time=latest.knowledge_range.lower,
                now=moment,
            ),
            source=spec.source,
            previous_value=(
                Decimal(str(previous.value[spec.value_key])) if previous is not None else None
            ),
            previous_as_of=(
                previous.valid_range.lower.date()
                if previous is not None and previous.valid_range.lower is not None
                else None
            ),
        )
    return out
