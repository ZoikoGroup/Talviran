"""FedInvest price CSV parsing and connector checks, against the real file
captured live on 2026-12-08 for 7 Dec 2026 (465 securities)."""

import datetime as dt
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.modules.market.connectors.base import AcquiredPayload, Quarantined, validate_and_parse
from app.modules.market.connectors.treasury_fedinvest.client import _CSRF, _DEFAULT_DATE
from app.modules.market.connectors.treasury_fedinvest.mapping import (
    RecordIssue,
    TreasuryPriceCandidate,
    parse_prices,
)
from app.modules.market.connectors.treasury_fedinvest.reference_connector import (
    TreasuryFedInvestConnector,
)

_FIXTURE = Path(__file__).parents[1] / "fixtures" / "fedinvest_prices_2026-12-07.csv"
_DATE = dt.date(2026, 12, 7)


def _candidates() -> list[TreasuryPriceCandidate]:
    rows = parse_prices(_FIXTURE.read_bytes().decode("latin-1"), price_date=_DATE)
    assert all(isinstance(r, TreasuryPriceCandidate) for r in rows)
    return [r for r in rows if isinstance(r, TreasuryPriceCandidate)]


def _payload(
    raw: bytes, content_type: str = "application/csv;charset=ISO-8859-1"
) -> AcquiredPayload:
    return AcquiredPayload(
        raw_bytes=raw,
        content_type=content_type,
        status_code=200,
        fetched_at=dt.datetime(2026, 12, 8, tzinfo=dt.UTC),
        source_url="https://www.treasurydirect.gov/GA-FI/FedInvest/securityPriceDetail",
    )


def test_the_real_file_parses_every_row() -> None:
    rows = _candidates()
    assert len(rows) == 465
    counts: dict[str, int] = {}
    for row in rows:
        counts[row.security_type] = counts.get(row.security_type, 0) + 1
    assert counts == {"Note": 241, "Bond": 113, "TIPS": 53, "Bill": 50, "FRN": 8}
    assert {row.price_date for row in rows} == {_DATE}


def test_a_note_row_reads_as_published() -> None:
    # 91282CJP7,MARKET BASED NOTE,0.04375,12/15/2026,,0.000000,100.000000,100.000000
    row = next(r for r in _candidates() if r.cusip == "91282CJP7")
    assert row.security_type == "Note"
    assert row.coupon_rate_pct == Decimal("4.375")
    assert row.maturity_date == dt.date(2026, 12, 15)
    assert row.end_of_day_price == Decimal("100.000000")
    # A zero buy price is "none quoted", never a price of zero.
    assert row.buy_price is None
    assert row.sell_price == Decimal("100.000000")


def test_a_row_without_an_end_of_day_price_is_an_issue_not_a_zero() -> None:
    rows = parse_prices(
        "912828YX2,MARKET BASED NOTE,0.0175,12/31/2026,,0.000000,0.000000,0.000000\n",
        price_date=_DATE,
    )
    assert len(rows) == 1 and isinstance(rows[0], RecordIssue)
    assert rows[0].raw_cusip == "912828YX2"


def test_a_short_row_is_an_issue_for_that_row_only() -> None:
    rows = parse_prices(
        "BROKEN,MARKET BASED NOTE\n"
        "91282CME8,MARKET BASED NOTE,0.0425,12/31/2026,,0.000000,99.968750,100.000000\n",
        price_date=_DATE,
    )
    assert isinstance(rows[0], RecordIssue)
    assert isinstance(rows[1], TreasuryPriceCandidate)


def test_connector_accepts_the_real_file_and_quarantines_an_html_page() -> None:
    connector = TreasuryFedInvestConnector(client=None, price_date=_DATE)  # type: ignore[arg-type]
    parsed = validate_and_parse(connector, _payload(_FIXTURE.read_bytes()))
    assert not isinstance(parsed, Quarantined)
    assert len(parsed) == 465

    html = validate_and_parse(connector, _payload(b"<!DOCTYPE html><html></html>", "text/html"))
    assert isinstance(html, Quarantined)

    truncated = validate_and_parse(connector, _payload(_FIXTURE.read_bytes()[:2000]))
    assert isinstance(truncated, Quarantined)


def test_form_tokens_are_read_from_the_page_shape_seen_live() -> None:
    # Copied from the live date page, 2026-12-08.
    page = (
        '<input id="priceDate" name="priceDate" type="date" value="2026-12-07" '
        'required="required" value="12/7/26"/>'
        '<input type="hidden" name="_csrf" value="W7vwSLHt-abc_123" />'
    )
    date = _DEFAULT_DATE.search(page)
    token = _CSRF.search(page)
    assert date is not None and date.group(1) == "2026-12-07"
    assert token is not None and token.group(1) == "W7vwSLHt-abc_123"


def _zero_end_of_day(raw: bytes) -> bytes:
    """The real file with its end-of-day column emptied the way FedInvest
    serves a date it has listed but not finished (seen live 2026-12-09)."""
    lines = raw.decode("latin-1").splitlines()
    return (
        "\n".join(",".join([*line.split(",")[:7], "0.000000"]) for line in lines) + "\n"
    ).encode("latin-1")


async def test_an_unfinished_newest_date_falls_back_to_the_last_complete_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from scripts import _connector_registry as registry

    asked: list[dt.date | None] = []
    stored: list[TreasuryPriceCandidate] = []

    async def acquire(self: TreasuryFedInvestConnector) -> AcquiredPayload:
        asked.append(self._price_date)
        if self._price_date is None:  # the default (newest) date: Tue 8 Dec, unfinished
            self.price_date = dt.date(2026, 12, 8)
            return _payload(_zero_end_of_day(_FIXTURE.read_bytes()))
        self.price_date = self._price_date
        return _payload(_FIXTURE.read_bytes())

    async def rights_id(_session: object, _code: str) -> None:
        return None

    async def artifact(_session: object, **_kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(id=None)

    async def ingest(_session: object, *, candidate: TreasuryPriceCandidate, **_kw: object) -> None:
        stored.append(candidate)

    monkeypatch.setattr(TreasuryFedInvestConnector, "acquire", acquire)
    monkeypatch.setattr(registry, "_rights_profile_id", rights_id)
    monkeypatch.setattr(registry, "_seed_source_artifact", artifact)
    monkeypatch.setattr(registry, "ingest_treasury_price_candidate", ingest)

    report = await registry.ingest_treasury_prices_live(SimpleNamespace(commit=_noop))  # type: ignore[arg-type]

    assert asked == [None, dt.date(2026, 12, 7)]
    assert report.problems == []
    assert stored and {c.price_date for c in stored} == {dt.date(2026, 12, 7)}


async def test_no_complete_file_in_the_lookback_window_is_a_problem(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from scripts import _connector_registry as registry

    async def acquire(self: TreasuryFedInvestConnector) -> AcquiredPayload:
        self.price_date = self._price_date or dt.date(2026, 12, 8)
        return _payload(_zero_end_of_day(_FIXTURE.read_bytes()))

    async def rights_id(_session: object, _code: str) -> None:
        return None

    monkeypatch.setattr(TreasuryFedInvestConnector, "acquire", acquire)
    monkeypatch.setattr(registry, "_rights_profile_id", rights_id)

    report = await registry.ingest_treasury_prices_live(SimpleNamespace(commit=_noop))  # type: ignore[arg-type]
    assert len(report.problems) == 1
    assert "end-of-day column is empty" in report.problems[0]


async def _noop() -> None:
    return None
