"""2026-12-05 live verification report, finding 5: how rule-based market
answers present their values. Live, BP's answer said "closed at 49.79000
USD" with no date, AstraZeneca's "169.50999", a five-week-old price carried
no visible warning (only a collapsed citation pill), and "What is the
current UK 10-year gilt yield?" got the whole curve with prose that never
stated the 10-year point. These are the pure helpers behind the fixes; the
reply functions themselves are covered by tests/integration.
"""

import datetime as dt

from app.modules.evidence.service import (
    _format_equity_price,
    _requested_tenor_years,
    _staleness_note,
    _treasury_tenor_months,
)


def test_equity_prices_drop_the_feeds_padding_and_float_artifacts() -> None:
    assert _format_equity_price("49.79000") == "49.79"
    assert _format_equity_price("169.50999") == "169.51"
    assert _format_equity_price("335.92") == "335.92"
    assert _format_equity_price(16.49) == "16.49"


def test_sub_dollar_prices_keep_four_places() -> None:
    assert _format_equity_price("0.123456") == "0.1235"


def test_unparseable_prices_pass_through_unchanged() -> None:
    assert _format_equity_price("n/a") == "n/a"
    assert _format_equity_price("NaN") == "NaN"


def test_requested_tenor_is_read_from_common_phrasings() -> None:
    assert _requested_tenor_years("What is the current UK 10-year gilt yield?") == 10
    assert _requested_tenor_years("what is the 10 year treasury yield?") == 10
    assert _requested_tenor_years("UK 30Y gilt yield") == 30
    assert _requested_tenor_years("2 yr gilt") == 2
    assert _requested_tenor_years("rates over 5 years") == 5


def test_no_tenor_when_none_is_named() -> None:
    assert _requested_tenor_years("what's the current UK yield curve?") is None
    # A date is not a maturity.
    assert _requested_tenor_years(
        "The budget was announced on 15 September 2026 - what's the yield curve?"
    ) is None


def test_current_values_get_no_staleness_note() -> None:
    now = dt.datetime(2026, 12, 5, 4, 0, tzinfo=dt.UTC)
    assert _staleness_note(pill="CURRENT", recorded_at=now, now=now) is None


def test_old_values_get_a_dated_staleness_note() -> None:
    # The live BP fact: recorded 2026-10-29, read 2026-12-05.
    recorded = dt.datetime(2026, 10, 29, 6, 45, tzinfo=dt.UTC)
    now = dt.datetime(2026, 12, 5, 4, 0, tzinfo=dt.UTC)
    note = _staleness_note(pill="UNAVAILABLE", recorded_at=recorded, now=now)
    assert note is not None
    assert "2026-10-29" in note
    assert "36 days ago" in note
    assert "UNAVAILABLE" in note


def test_treasury_tenor_fields_sort_by_maturity() -> None:
    fields = ["BC_10YEAR", "BC_3MONTH", "BC_7YEAR", "BC_1YEAR", "BC_6MONTH"]
    assert sorted(fields, key=_treasury_tenor_months) == [
        "BC_3MONTH", "BC_6MONTH", "BC_1YEAR", "BC_7YEAR", "BC_10YEAR",
    ]
