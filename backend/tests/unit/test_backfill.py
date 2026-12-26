"""market/backfill.py and the connector options it relies on (2026-12-25
E2E, D2: an outage longer than the newest few dates left holes for good)."""

import datetime as dt
import io
import zipfile
from pathlib import Path

import httpx
import pytest

from app.modules.market.backfill import dates_to_ingest, england_business_days
from app.modules.market.connectors.boe_fx.client import fetch_gbp_usd_spot_rates
from app.modules.market.connectors.boe_yield_curve.mapping import (
    RecordIssue,
    extract_nominal_workbook_bytes,
)
from app.modules.market.connectors.frankfurter_fx.client import fetch_rates
from app.modules.market.connectors.twelve_data_equity.client import fetch_daily_series

_FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"


def _d(day: int, month: int = 12) -> dt.date:
    return dt.date(2026, month, day)


def test_the_newest_dates_and_every_unheld_date_in_the_window_are_taken() -> None:
    feed = [_d(d) for d in (1, 2, 3, 4, 7, 8, 9, 10, 11)]
    held = {_d(1), _d(2), _d(3), _d(10)}
    assert dates_to_ingest(feed, held, since=_d(2), recent=2) == {
        _d(4), _d(7), _d(8), _d(9),  # missed
        _d(10), _d(11),  # newest two, held or not
    }
    # Outside the window nothing is back-filled, however much is missing.
    assert dates_to_ingest(feed, set(), since=_d(10), recent=1) == {_d(10), _d(11)}
    # Nothing is invented for a day the feed does not have.
    assert dates_to_ingest([], set(), since=_d(1)) == set()
    with pytest.raises(ValueError):
        dates_to_ingest(feed, held, since=_d(1), recent=0)


def test_england_business_days_skip_weekends_and_bank_holidays() -> None:
    august = england_business_days(dt.date(2026, 8, 1), dt.date(2026, 8, 31))
    assert len(august) == 20 and dt.date(2026, 8, 31) not in august  # summer bank holiday
    christmas = england_business_days(_d(24), _d(29))
    assert christmas == [_d(24), _d(29)]  # 25 and 28 Dec (Boxing Day substitute) are holidays
    assert england_business_days(_d(2), _d(1)) == []


def _zip(names: list[str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zipped:
        for name in names:
            zipped.writestr(name, name.encode())
    return buffer.getvalue()


def test_the_archive_workbook_is_the_one_span_running_to_present() -> None:
    real = (_FIXTURES / "boe_yield_curve_archive_2026-08.zip").read_bytes()
    workbook = extract_nominal_workbook_bytes(real, archive=True)
    assert isinstance(workbook, bytes) and workbook[:2] == b"PK"  # an xlsx, not the decoy
    none = extract_nominal_workbook_bytes(
        _zip(["GLC Nominal daily data_2016 to 2024.xlsx"]), archive=True
    )
    assert isinstance(none, RecordIssue)
    two = extract_nominal_workbook_bytes(
        _zip(["GLC Nominal daily data_2025 to present.xlsx",
              "GLC Nominal daily data_2026 to present.xlsx"]),
        archive=True,
    )
    assert isinstance(two, RecordIssue) and "expected one" in two.reason


async def _sent(fetch, **kwargs) -> httpx.Request:  # type: ignore[no-untyped-def]
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, content=b"[]")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await fetch(client, **kwargs)
    return seen[0]


async def test_each_source_can_be_asked_for_the_whole_window() -> None:
    latest = await _sent(fetch_rates, base_currency="GBP", quote_currencies=("USD",))
    assert "from" not in latest.url.params
    ranged = await _sent(
        fetch_rates, base_currency="GBP", quote_currencies=("USD",), start=_d(1, 10)
    )
    assert ranged.url.params["from"] == "2026-10-01" and "to" in ranged.url.params

    boe = await _sent(
        fetch_gbp_usd_spot_rates, lookback_days=92,
        now=dt.datetime(2026, 12, 25, tzinfo=dt.UTC),
    )
    assert boe.url.params["Datefrom"] == "24/Sep/2026"

    closes = await _sent(
        fetch_daily_series, symbol="AAPL", exchange="NASDAQ", api_key="k", outputsize=70
    )
    assert closes.url.params["outputsize"] == "70"
