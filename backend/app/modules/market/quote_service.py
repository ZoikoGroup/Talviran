"""Live equity-quote read path (2026-12-04 remediation): serves the exact
same accepted_fact chat's evidence/service.py::_equity_price_reply already
reads (EQUITY_EOD_PRICE), through the same rights/PDP gate, so Markets/
Compare/Watchlist/the TradingView modal header can show the identical
number chat shows - instead of the frozen literal in
frontend/src/data/globalAssets.ts, which was never wired to any real
source despite carrying a "Real-time"/"RECONCILED" label (found live:
chat reported one BP price while the Markets/Compare cards and the
TradingView modal header each showed a different one, all under those
same labels).

Deliberately read-only against already-ingested accepted_fact rows -
never calls the Twelve Data connector itself (there is no scheduler;
ingestion is the manual scripts/_connector_registry.py path, see
CLAUDE.md) - so this adds no new rate-limit surface at all.
"""

import datetime as dt
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ErrorCode, TalvrinAPIError
from app.modules.market.freshness import compute_freshness
from app.modules.market.instrument_resolver import resolve_equity_symbol
from app.modules.market.pipeline.equity_ingest import METRIC_EQUITY_EOD_PRICE
from app.modules.market.queries import latest_accepted_fact
from app.modules.policy.pdp import PolicyContext, evaluate
from app.modules.reference.models import Instrument
from app.modules.rights.models import RightsProfile

# Same temporary stub as reference/service.py's _DEV_JURISDICTION - no real
# auth/session-derived jurisdiction resolution exists yet (SEC-001
# hardening is P2).
_DEV_JURISDICTION = "GB"

QUOTES_CAPABILITY_CODE = "market.quotes.read"
TWELVE_DATA_EQUITY_RIGHTS_PROFILE_CODE = "twelve-data.equity"

#: Twelve Data's free-tier pilot list only - see scripts/seed_dev.py's
#: PILOT_EQUITIES. Any other ticker is a deterministic "not available",
#: never a guess (DATA-002: no fuzzy identity matching).
SOURCE_LABEL = "Twelve Data"


@dataclass(frozen=True)
class EquityQuote:
    ticker: str
    name: str
    close_price: str
    currency_code: str
    as_of: dt.datetime
    freshness: str


async def _enforce_quote_access(session: AsyncSession) -> None:
    """Fails closed the same way reference/service.py::_enforce_read_access
    does (a 403 POLICY_BLOCKED) rather than silently degrading every
    ticker to available=False - an unseeded/denied capability is an infra
    misconfiguration the caller needs to see, not something to mask behind
    a per-symbol "not available" the frontend would otherwise read as
    ordinary missing data."""
    rights_profile_id = (
        await session.execute(
            select(RightsProfile.id).where(
                RightsProfile.code == TWELVE_DATA_EQUITY_RIGHTS_PROFILE_CODE
            )
        )
    ).scalar_one_or_none()

    ctx = PolicyContext(
        principal_id=None,
        account_id=None,
        jurisdiction_code=_DEV_JURISDICTION,
        capability_code=QUOTES_CAPABILITY_CODE,
        rights_action="display",
        rights_profile_id=rights_profile_id,
    )
    decision = await evaluate(session, ctx)
    await session.commit()

    if not decision.is_permit:
        raise TalvrinAPIError(
            ErrorCode.POLICY_BLOCKED,
            "Access to live equity quotes is not currently permitted.",
            details={"reason_codes": decision.reason_codes},
        )


async def _resolve_equity(session: AsyncSession, ticker: str) -> Instrument | None:
    """The same resolver chat uses (instrument_resolver.py, G02): "AZN",
    "$AZN" and "NASDAQ:AZN" all name the same listing here as in a chat
    answer. A symbol that matches several priced listings returns None
    rather than a guess; Markets shows it as not available."""
    resolution = await resolve_equity_symbol(session, ticker)
    candidate = resolution.resolved
    return candidate.instrument if candidate is not None else None


async def get_equity_quotes(
    session: AsyncSession, *, tickers: list[str]
) -> dict[str, EquityQuote | None]:
    """One entry per requested (exchange-qualified) ticker, in the order
    given - None means "not available" (no onboarded instrument, or no
    ingested fact yet), never a fabricated placeholder."""
    await _enforce_quote_access(session)

    now = dt.datetime.now(dt.UTC)
    out: dict[str, EquityQuote | None] = {}
    for ticker in tickers:
        instrument = await _resolve_equity(session, ticker)
        if instrument is None:
            out[ticker] = None
            continue

        fact = await latest_accepted_fact(
            session, subject_id=instrument.id, metric_id=METRIC_EQUITY_EOD_PRICE
        )
        if fact is None:
            out[ticker] = None
            continue

        assert fact.knowledge_range.lower is not None  # our own rows always set this
        knowledge_time = fact.knowledge_range.lower
        out[ticker] = EquityQuote(
            ticker=ticker,
            name=instrument.name,
            close_price=str(fact.value["close_price"]),
            currency_code=str(fact.value["currency_code"]),
            # The trading date, as chat states it; freshness stays about
            # when Talvrin learned it.
            as_of=fact.valid_range.lower or knowledge_time,
            freshness=compute_freshness(
                metric_id=METRIC_EQUITY_EOD_PRICE, knowledge_time=knowledge_time, now=now
            ),
        )
    return out
