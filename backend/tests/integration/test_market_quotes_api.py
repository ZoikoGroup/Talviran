"""End-to-end HTTP tests for GET /api/v1/market/quotes - the live-quote
read path added so Markets/Compare/Watchlist/the TradingView modal header
show the same equity price chat already shows, instead of the frozen
literal previously hardcoded in frontend/src/data/globalAssets.ts (found
live: BP showed three different prices across chat, the Markets/Compare
cards, and the TradingView modal header, all at once).

Same ASGITransport-on-the-test-loop pattern as test_reference_api.py -
see that file's own docstring for why fastapi.testclient.TestClient would
be wrong here.
"""

import datetime as dt
from collections.abc import AsyncIterator

import httpx
import pytest_asyncio
from sqlalchemy.dialects.postgresql import Range
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_session
from app.main import create_app
from app.modules.market.models import AcceptedFact
from app.modules.market.quote_service import TWELVE_DATA_EQUITY_RIGHTS_PROFILE_CODE
from app.modules.policy.models import ActivationRecord, CapabilityStatus
from app.modules.reference.models import Instrument, InstrumentAlias, Issuer
from app.modules.rights.models import RightsGrant, RightsProfile

_METRIC_EQUITY_EOD_PRICE = "EQUITY_EOD_PRICE"


@pytest_asyncio.fixture
async def client(db_session: AsyncSession) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app()

    async def _override_get_session() -> AsyncIterator[AsyncSession]:
        yield db_session

    app.dependency_overrides[get_session] = _override_get_session

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac


async def _seed_governance(session: AsyncSession) -> None:
    session.add(
        CapabilityStatus(
            capability_code="market.quotes.read", jurisdiction_code=None, status="AVAILABLE"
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
    profile = RightsProfile(code=TWELVE_DATA_EQUITY_RIGHTS_PROFILE_CODE, status="ACTIVE")
    session.add(profile)
    await session.flush()
    session.add(
        RightsGrant(rights_profile_id=profile.id, action="display", permission_state="ALLOW")
    )
    await session.flush()


async def _seed_bp_with_price(session: AsyncSession, *, close_price: str = "49.79") -> None:
    issuer = Issuer(name="BP p.l.c.", country_code="GB")
    session.add(issuer)
    await session.flush()

    instrument = Instrument(
        issuer_id=issuer.id, instrument_type="EQUITY_COMMON", name="BP p.l.c.", currency_code="USD"
    )
    session.add(instrument)
    await session.flush()

    session.add(
        InstrumentAlias(instrument_id=instrument.id, alias_type="TICKER", alias_value="NYSE:BP")
    )

    now = dt.datetime.now(dt.UTC)
    day_start = dt.datetime.combine(now.date(), dt.time.min, tzinfo=dt.UTC)
    session.add(
        AcceptedFact(
            subject_type="INSTRUMENT",
            subject_id=instrument.id,
            metric_id=_METRIC_EQUITY_EOD_PRICE,
            valid_range=Range(
                lower=day_start, upper=day_start + dt.timedelta(days=1), bounds="[)"
            ),
            knowledge_range=Range(lower=now, upper=None, bounds="[)"),
            value={
                "symbol": "BP",
                "exchange": "NYSE",
                "close_price": close_price,
                "currency_code": "USD",
            },
            status="ACTIVE",
        )
    )
    await session.flush()
    await session.commit()


async def test_quotes_endpoint_denies_before_governance_is_seeded(
    client: httpx.AsyncClient,
) -> None:
    response = await client.get("/api/v1/market/quotes", params={"tickers": "NYSE:BP"})
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "POLICY_BLOCKED"


async def test_quotes_endpoint_returns_the_real_ingested_price(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    await _seed_governance(db_session)
    await _seed_bp_with_price(db_session, close_price="49.79")

    response = await client.get("/api/v1/market/quotes", params={"tickers": "NYSE:BP"})
    assert response.status_code == 200
    [quote] = response.json()
    assert quote["available"] is True
    assert quote["ticker"] == "NYSE:BP"
    assert quote["close_price"] == "49.79"
    assert quote["currency_code"] == "USD"
    assert quote["freshness"] == "CURRENT"
    assert quote["source"] == "Twelve Data"
    # The trading date the close belongs to, as chat states it.
    assert quote["as_of"].startswith(dt.datetime.now(dt.UTC).date().isoformat() + "T00:00:00")


async def test_quotes_endpoint_reports_unavailable_for_an_unonboarded_ticker(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    await _seed_governance(db_session)

    response = await client.get("/api/v1/market/quotes", params={"tickers": "NYSE:BP"})
    assert response.status_code == 200
    [quote] = response.json()
    assert quote == {
        "ticker": "NYSE:BP",
        "available": False,
        "name": None,
        "close_price": None,
        "currency_code": None,
        "as_of": None,
        "freshness": None,
        "source": None,
    }


async def test_quotes_endpoint_reports_unavailable_for_an_onboarded_ticker_with_no_fact_yet(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    await _seed_governance(db_session)
    issuer = Issuer(name="BP p.l.c.", country_code="GB")
    db_session.add(issuer)
    await db_session.flush()
    instrument = Instrument(
        issuer_id=issuer.id, instrument_type="EQUITY_COMMON", name="BP p.l.c.", currency_code="USD"
    )
    db_session.add(instrument)
    await db_session.flush()
    db_session.add(
        InstrumentAlias(instrument_id=instrument.id, alias_type="TICKER", alias_value="NYSE:BP")
    )
    await db_session.commit()

    response = await client.get("/api/v1/market/quotes", params={"tickers": "NYSE:BP"})
    assert response.status_code == 200
    assert response.json()[0]["available"] is False


async def test_quotes_endpoint_handles_a_mixed_batch_independently(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    await _seed_governance(db_session)
    await _seed_bp_with_price(db_session)

    response = await client.get(
        "/api/v1/market/quotes", params={"tickers": "NYSE:BP,NASDAQ:DOES-NOT-EXIST"}
    )
    assert response.status_code == 200
    by_ticker = {q["ticker"]: q for q in response.json()}
    assert by_ticker["NYSE:BP"]["available"] is True
    assert by_ticker["NASDAQ:DOES-NOT-EXIST"]["available"] is False


async def test_quotes_endpoint_flags_a_stale_fact_as_delayed_not_current(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    await _seed_governance(db_session)
    issuer = Issuer(name="BP p.l.c.", country_code="GB")
    db_session.add(issuer)
    await db_session.flush()
    instrument = Instrument(
        issuer_id=issuer.id, instrument_type="EQUITY_COMMON", name="BP p.l.c.", currency_code="USD"
    )
    db_session.add(instrument)
    await db_session.flush()
    db_session.add(
        InstrumentAlias(instrument_id=instrument.id, alias_type="TICKER", alias_value="NYSE:BP")
    )

    stale_knowledge_time = dt.datetime.now(dt.UTC) - dt.timedelta(days=5)
    day_start = dt.datetime.combine(stale_knowledge_time.date(), dt.time.min, tzinfo=dt.UTC)
    db_session.add(
        AcceptedFact(
            subject_type="INSTRUMENT",
            subject_id=instrument.id,
            metric_id=_METRIC_EQUITY_EOD_PRICE,
            valid_range=Range(
                lower=day_start, upper=day_start + dt.timedelta(days=1), bounds="[)"
            ),
            knowledge_range=Range(lower=stale_knowledge_time, upper=None, bounds="[)"),
            value={
                "symbol": "BP",
                "exchange": "NYSE",
                "close_price": "49.79",
                "currency_code": "USD",
            },
            status="ACTIVE",
        )
    )
    await db_session.commit()

    response = await client.get("/api/v1/market/quotes", params={"tickers": "NYSE:BP"})
    assert response.status_code == 200
    assert response.json()[0]["freshness"] == "STALE"


async def test_quotes_endpoint_caps_batch_size(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    await _seed_governance(db_session)
    many = ",".join(f"NASDAQ:T{i}" for i in range(40))

    response = await client.get("/api/v1/market/quotes", params={"tickers": many})
    assert response.status_code == 200
    assert len(response.json()) == 25


async def test_resolving_an_ambiguous_dual_listed_ticker_never_guesses(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    """Two instruments sharing the same alias_value is a schema-level
    impossibility (uq_instrument_alias_type_value) - this instead proves
    the quote path never crosses instrument_type boundaries: a
    non-EQUITY_COMMON instrument that happens to carry the same
    exchange-qualified ticker alias (e.g. the sovereign-adapter family's
    own reference rows reusing an unrelated TICKER alias in a future
    onboarding) must not be returned as a stand-in for the equity."""
    await _seed_governance(db_session)
    issuer = Issuer(name="Some Other Instrument", country_code="GB")
    db_session.add(issuer)
    await db_session.flush()
    non_equity = Instrument(
        issuer_id=issuer.id,
        instrument_type="FI_SOVEREIGN",
        name="Some Other Instrument",
        currency_code="USD",
    )
    db_session.add(non_equity)
    await db_session.flush()
    db_session.add(
        InstrumentAlias(
            instrument_id=non_equity.id, alias_type="TICKER", alias_value="NYSE:NOTANEQUITY"
        )
    )
    await db_session.commit()

    response = await client.get("/api/v1/market/quotes", params={"tickers": "NYSE:NOTANEQUITY"})
    assert response.status_code == 200
    assert response.json()[0]["available"] is False
