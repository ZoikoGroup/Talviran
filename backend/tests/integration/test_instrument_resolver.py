"""Item 1.5 / G02: one equity resolver for chat, Markets, Watchlists and
Compare (market/instrument_resolver.py). Symbols and issuer names carry a
random suffix so rows other tests committed can never collide with them."""

import datetime as dt
import random
import string
import uuid

from sqlalchemy.dialects.postgresql import Range
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.evidence.service import assemble_research_answer
from app.modules.market.instrument_resolver import (
    ResolutionStatus,
    find_equity_in_text,
    resolve_equity_symbol,
)
from app.modules.market.models import AcceptedFact
from app.modules.market.pipeline.equity_ingest import METRIC_EQUITY_EOD_PRICE
from app.modules.market.quote_service import _resolve_equity
from app.modules.policy.models import ActivationRecord, CapabilityStatus
from app.modules.reference.models import Instrument, InstrumentAlias, Issuer
from app.modules.rights.models import RightsGrant, RightsProfile


def _symbol() -> str:
    return "Z" + uuid.uuid4().hex[:5].upper()


async def _equity(
    session: AsyncSession, *, issuer: str, symbol: str, exchange: str, priced: bool
) -> Instrument:
    issuer_row = Issuer(name=issuer, country_code="US", status="ACTIVE")
    session.add(issuer_row)
    await session.flush()
    instrument = Instrument(
        issuer_id=issuer_row.id,
        instrument_type="EQUITY_COMMON",
        name=issuer,
        currency_code="USD",
        status="ACTIVE",
    )
    session.add(instrument)
    await session.flush()
    session.add(
        InstrumentAlias(
            instrument_id=instrument.id, alias_type="TICKER", alias_value=f"{exchange}:{symbol}"
        )
    )
    if priced:
        session.add(
            AcceptedFact(
                subject_type="INSTRUMENT",
                subject_id=instrument.id,
                metric_id=METRIC_EQUITY_EOD_PRICE,
                valid_range=Range(
                    lower=dt.datetime(2026, 12, 4, tzinfo=dt.UTC),
                    upper=dt.datetime(2026, 12, 5, tzinfo=dt.UTC),
                    bounds="[)",
                ),
                knowledge_range=Range(lower=dt.datetime.now(dt.UTC), upper=None, bounds="[)"),
                value={
                    "symbol": symbol,
                    "exchange": exchange,
                    "close_price": "101.50",
                    "currency_code": "USD",
                },
                status="ACTIVE",
            )
        )
    await session.flush()
    return instrument


async def _allow_research(session: AsyncSession) -> None:
    session.add(
        CapabilityStatus(
            capability_code="research.answer", jurisdiction_code=None, status="AVAILABLE"
        )
    )
    session.add(
        ActivationRecord(
            jurisdiction_code="GB",
            operating_entity="Test Entity",
            status="ACTIVE",
            effective_from=dt.datetime.now(dt.UTC) - dt.timedelta(days=1),
            effective_to=None,
        )
    )
    profile = RightsProfile(code="twelve-data.equity", status="ACTIVE")
    session.add(profile)
    await session.flush()
    session.add(
        RightsGrant(rights_profile_id=profile.id, action="display", permission_state="ALLOW")
    )
    await session.flush()


async def test_bare_cashtag_and_qualified_symbols_name_the_same_listing(
    db_session: AsyncSession,
) -> None:
    symbol = _symbol()
    instrument = await _equity(
        db_session, issuer=f"Quillon{symbol} Inc.", symbol=symbol, exchange="NYSE", priced=True
    )
    for key in (symbol, f"${symbol}", symbol.lower(), f"nyse:{symbol.lower()}"):
        resolution = await resolve_equity_symbol(db_session, key)
        assert resolution.resolved is not None, key
        assert resolution.resolved.instrument_id == instrument.id
        assert resolution.resolved.ticker == f"NYSE:{symbol}"
    assert (await resolve_equity_symbol(db_session, f"NASDAQ:{symbol}")).status == (
        ResolutionStatus.UNRESOLVED
    )


async def test_markets_quote_lookup_accepts_a_bare_symbol(db_session: AsyncSession) -> None:
    symbol = _symbol()
    instrument = await _equity(
        db_session, issuer=f"Quillon{symbol} Inc.", symbol=symbol, exchange="NYSE", priced=True
    )
    found = await _resolve_equity(db_session, symbol)
    assert found is not None and found.id == instrument.id


async def test_dual_listing_with_one_price_resolves_to_the_priced_one(
    db_session: AsyncSession,
) -> None:
    symbol = _symbol()
    await _equity(db_session, issuer=f"Dualco{symbol}", symbol=symbol, exchange="LSE", priced=False)
    priced = await _equity(
        db_session, issuer=f"Dualco{symbol}", symbol=symbol, exchange="NASDAQ", priced=True
    )
    for resolution in (
        await resolve_equity_symbol(db_session, symbol),
        await find_equity_in_text(db_session, f"price of {symbol}"),
    ):
        assert resolution.resolved is not None
        assert resolution.resolved.instrument_id == priced.id


async def test_dual_listing_with_two_prices_is_ambiguous_on_every_surface(
    db_session: AsyncSession,
) -> None:
    symbol = _symbol()
    await _equity(db_session, issuer=f"Dualco{symbol}", symbol=symbol, exchange="LSE", priced=True)
    await _equity(
        db_session, issuer=f"Dualco{symbol}", symbol=symbol, exchange="NASDAQ", priced=True
    )
    by_symbol = await resolve_equity_symbol(db_session, symbol)
    in_text = await find_equity_in_text(db_session, f"what did {symbol} close at")
    for resolution in (by_symbol, in_text):
        assert resolution.status == ResolutionStatus.AMBIGUOUS
        assert {c.ticker for c in resolution.candidates} == {f"LSE:{symbol}", f"NASDAQ:{symbol}"}
    assert await _resolve_equity(db_session, symbol) is None

    qualified = await find_equity_in_text(db_session, f"what did LSE:{symbol} close at")
    assert qualified.resolved is not None
    assert qualified.resolved.ticker == f"LSE:{symbol}"


async def test_two_different_companies_are_not_an_ambiguity(db_session: AsyncSession) -> None:
    first, second = _symbol(), _symbol()
    await _equity(db_session, issuer=f"Alpha{first}", symbol=first, exchange="NYSE", priced=True)
    await _equity(db_session, issuer=f"Beta{second}", symbol=second, exchange="NYSE", priced=True)
    resolution = await find_equity_in_text(db_session, f"{first} vs {second}")
    assert resolution.status == ResolutionStatus.MULTIPLE


async def test_lowercase_ticker_in_text_is_not_a_mention(db_session: AsyncSession) -> None:
    symbol = _symbol()
    await _equity(
        db_session, issuer=f"Quillon{symbol}", symbol=symbol, exchange="NYSE", priced=True
    )
    resolution = await find_equity_in_text(db_session, f"what does {symbol.lower()} mean")
    assert resolution.status == ResolutionStatus.UNRESOLVED


async def test_chat_asks_which_listing_then_answers_the_one_named(
    db_session: AsyncSession,
) -> None:
    await _allow_research(db_session)
    symbol = _symbol()
    await _equity(db_session, issuer=f"Dualco{symbol}", symbol=symbol, exchange="LSE", priced=True)
    await _equity(
        db_session, issuer=f"Dualco{symbol}", symbol=symbol, exchange="NASDAQ", priced=True
    )

    question = await assemble_research_answer(
        db_session, query_text=f"{symbol} price", principal_id=None, account_id=None
    )
    assert question.facts is None
    assert question.evidence_bundle_id is None
    assert f"LSE:{symbol}" in question.text and f"NASDAQ:{symbol}" in question.text
    assert "Which one do you mean?" in question.text

    answer = await assemble_research_answer(
        db_session, query_text=f"NASDAQ:{symbol} price", principal_id=None, account_id=None
    )
    assert answer.facts is not None
    assert dict(answer.facts.rows)["Ticker"] == f"NASDAQ:{symbol}"


async def test_v02_one_question_naming_several_shares_gets_the_markets_decision_for_each(
    db_session: AsyncSession,
) -> None:
    """V02: a price allowed for one share and not another. Chat and Markets
    make the same decision for every share, and chat labels the missing ones
    rather than dropping them or naming the wrong one (live 2026-12-27:
    "AAPL and MSFT" was told AAPL is not covered; "AAPL and ZZZQ" answered
    AAPL and never mentioned ZZZQ)."""
    from app.modules.market.quote_service import get_equity_quotes

    await _allow_research(db_session)
    db_session.add(
        CapabilityStatus(
            capability_code="market.quotes.read", jurisdiction_code=None, status="AVAILABLE"
        )
    )
    covered, unpriced, dual = _symbol(), _symbol(), _symbol()
    # Never onboarded; letters only, as a real ticker is.
    uncovered = "Q" + "".join(random.choice(string.ascii_uppercase) for _ in range(3))
    await _equity(
        db_session, issuer=f"Covco{covered}", symbol=covered, exchange="NYSE", priced=True
    )
    await _equity(
        db_session, issuer=f"Nopco{unpriced}", symbol=unpriced, exchange="NYSE", priced=False
    )
    for exchange in ("LSE", "NASDAQ"):
        await _equity(
            db_session, issuer=f"Dualco{dual}", symbol=dual, exchange=exchange, priced=True
        )
    await db_session.commit()

    markets = await get_equity_quotes(
        db_session, tickers=[covered, unpriced, dual, uncovered]
    )
    available = {ticker: quote is not None for ticker, quote in markets.items()}
    assert available == {covered: True, unpriced: False, dual: False, uncovered: False}

    answer = await assemble_research_answer(
        db_session,
        query_text=f"What are the share prices of {covered}, {unpriced}, {dual} and {uncovered}?",
        principal_id=None,
        account_id=None,
    )
    assert answer.facts is not None
    assert [label for label, _ in answer.facts.rows] == [f"Covco{covered} (NYSE:{covered})"]
    assert "101.50 USD on 2026-12-04" in answer.text
    assert f"Nopco{unpriced} (NYSE:{unpriced}) is covered, but Talvrin has no price" in answer.text
    assert f"LSE:{dual}" in answer.text and f"NASDAQ:{dual}" in answer.text
    assert f"{uncovered} is not in Talvrin's covered equities" in answer.text
    assert len(answer.citations) == 1

    two_covered = await assemble_research_answer(
        db_session,
        query_text=f"{covered} vs LSE:{dual} price",
        principal_id=None,
        account_id=None,
    )
    assert two_covered.facts is not None
    assert len(two_covered.facts.rows) == 2
    assert "not in Talvrin's covered equities" not in two_covered.text
