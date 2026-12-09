"""GET /api/v1/market/benchmarks - the gilt/Treasury/GBP-USD values Markets,
Watchlists and Compare overlay, from the same facts Home and chat read
(G03, live 2026-12-08: UK 10Y 5.162932% on Home vs a frozen 4.216% on
Markets). Same ASGITransport pattern as test_market_quotes_api.py."""

import datetime as dt
from collections.abc import AsyncIterator
from decimal import Decimal

import httpx
import pytest_asyncio
from sqlalchemy.dialects.postgresql import Range
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_session
from app.main import create_app
from app.modules.market.models import AcceptedFact
from app.modules.market.pipeline.curve_ingest import (
    METRIC_UK_GILT_NOMINAL_SPOT_CURVE,
    SUBJECT_TYPE_YIELD_CURVE_POINT,
    curve_point_subject_id,
)
from app.modules.rights.models import RightsGrant, RightsProfile


@pytest_asyncio.fixture
async def client(db_session: AsyncSession) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app()

    async def _override_get_session() -> AsyncIterator[AsyncSession]:
        yield db_session

    app.dependency_overrides[get_session] = _override_get_session
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac


async def _allow_display(session: AsyncSession, code: str) -> None:
    profile = RightsProfile(code=code, status="ACTIVE")
    session.add(profile)
    await session.flush()
    session.add(
        RightsGrant(rights_profile_id=profile.id, action="display", permission_state="ALLOW")
    )
    await session.flush()


def _uk_10y(valid_on: dt.date, rate: str) -> AcceptedFact:
    return AcceptedFact(
        subject_type=SUBJECT_TYPE_YIELD_CURVE_POINT,
        subject_id=curve_point_subject_id(Decimal("10")),
        metric_id=METRIC_UK_GILT_NOMINAL_SPOT_CURVE,
        valid_range=Range(
            lower=dt.datetime.combine(valid_on, dt.time.min, tzinfo=dt.UTC),
            upper=dt.datetime.combine(valid_on + dt.timedelta(days=1), dt.time.min, tzinfo=dt.UTC),
            bounds="[)",
        ),
        knowledge_range=Range(
            lower=dt.datetime.combine(valid_on + dt.timedelta(days=1), dt.time(6), tzinfo=dt.UTC),
            upper=None,
            bounds="[)",
        ),
        value={"tenor_years": "10", "spot_rate_pct": rate},
        status="ACTIVE",
    )


def _by_symbol(response: httpx.Response) -> dict[str, dict[str, object]]:
    assert response.status_code == 200, response.text
    return {row["symbol"]: row for row in response.json()}


async def test_latest_value_with_its_market_date_and_bps_change(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    await _allow_display(db_session, "boe.yield-curve")
    db_session.add(_uk_10y(dt.date(2026, 12, 3), "5.062932"))
    db_session.add(_uk_10y(dt.date(2026, 12, 4), "5.162932"))
    await db_session.commit()

    row = _by_symbol(await client.get("/api/v1/market/benchmarks"))["UK 10Y Gilt"]
    assert row["available"] is True
    assert row["value"] == "5.162932"
    assert row["display_value"] == "5.163%"
    assert row["as_of"] == "2026-12-04"  # the curve's date, not the ingest date
    assert row["change"] == "▲ 10.0 bps"
    assert row["direction"] == "up"
    assert row["source"] == "Bank of England nominal spot curve"


async def test_home_ticker_and_benchmark_show_the_same_value(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    await _allow_display(db_session, "boe.yield-curve")
    db_session.add(_uk_10y(dt.date(2026, 12, 4), "5.162932"))
    await db_session.commit()

    benchmark = _by_symbol(await client.get("/api/v1/market/benchmarks"))["UK 10Y Gilt"]
    home = await client.get("/api/v1/dashboard/overview")
    [ticker] = [t for t in home.json()["tickers"] if t["title"] == "UK 10Y Gilt"]
    assert ticker["value"] == benchmark["display_value"] == "5.163%"


async def test_denied_display_rights_make_every_value_unavailable(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    db_session.add(_uk_10y(dt.date(2026, 12, 4), "5.162932"))  # no rights seeded
    await db_session.commit()

    rows = _by_symbol(await client.get("/api/v1/market/benchmarks"))
    assert rows["UK 10Y Gilt"] == {
        "symbol": "UK 10Y Gilt", "available": False, "value": None, "display_value": None,
        "unit": None, "as_of": None, "freshness": None, "source": None, "change": None,
        "direction": None,
    }
    home = await client.get("/api/v1/dashboard/overview")
    assert home.json()["tickers"] == []


async def test_a_single_day_has_no_change(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    await _allow_display(db_session, "boe.yield-curve")
    db_session.add(_uk_10y(dt.date(2026, 12, 4), "5.162932"))
    await db_session.commit()

    row = _by_symbol(await client.get("/api/v1/market/benchmarks"))["UK 10Y Gilt"]
    assert row["change"] is None
    assert row["direction"] is None


async def test_series_returns_only_days_with_facts_oldest_first(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    """G05 / V04: a missing day is absent, never filled in or zeroed."""
    await _allow_display(db_session, "boe.yield-curve")
    today = dt.datetime.now(dt.UTC).date()
    db_session.add(_uk_10y(today - dt.timedelta(days=4), "5.0"))
    db_session.add(_uk_10y(today - dt.timedelta(days=1), "5.1"))  # days 3 and 2 missing
    await db_session.commit()

    response = await client.get(
        "/api/v1/market/series", params={"keys": "UK 10Y Gilt,NOPE", "days": 30}
    )
    assert response.status_code == 200, response.text
    uk, unknown = response.json()
    assert uk["available"] is True
    assert uk["unit"] == "PERCENT"
    assert uk["points"] == [
        {"date": (today - dt.timedelta(days=4)).isoformat(), "value": "5.0"},
        {"date": (today - dt.timedelta(days=1)).isoformat(), "value": "5.1"},
    ]
    assert unknown == {
        "key": "NOPE", "available": False, "unit": None, "currency_code": None,
        "source": None, "points": [],
    }


async def test_series_respects_the_window_and_display_rights(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    today = dt.datetime.now(dt.UTC).date()
    db_session.add(_uk_10y(today - dt.timedelta(days=40), "4.9"))
    await db_session.commit()

    denied = await client.get("/api/v1/market/series", params={"keys": "UK 10Y Gilt"})
    assert denied.json()[0]["available"] is False  # no rights seeded: fail closed

    await _allow_display(db_session, "boe.yield-curve")
    await db_session.commit()
    narrow = await client.get(
        "/api/v1/market/series", params={"keys": "UK 10Y Gilt", "days": 30}
    )
    assert narrow.json()[0]["available"] is False  # only fact is outside the window
    wide = await client.get("/api/v1/market/series", params={"keys": "UK 10Y Gilt", "days": 60})
    assert [p["value"] for p in wide.json()[0]["points"]] == ["4.9"]
