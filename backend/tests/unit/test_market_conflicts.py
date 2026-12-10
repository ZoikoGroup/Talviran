"""market/conflicts.py::describe_conflict - the sentence shown next to a
disputed value."""

import datetime as dt
import uuid

from app.modules.market.conflicts import OpenConflict, SourceStatement, describe_conflict


def _conflict(*statements: SourceStatement, differing: tuple[str, ...] = ("rate",)) -> OpenConflict:
    return OpenConflict(
        fact_id=uuid.uuid4(), metric_id="FX_SPOT_RATE",
        period_start=dt.datetime(2026, 9, 22, tzinfo=dt.UTC), statements=statements,
        differing_fields=differing,
    )


def test_names_each_source_and_only_the_fields_that_differ() -> None:
    text = describe_conflict(_conflict(
        SourceStatement("Frankfurter", {"base": "GBP", "quote": "USD", "rate": "1.3350"}),
        SourceStatement("Bank of England", {"base": "GBP", "quote": "USD", "rate": "0.7491"}),
    ))
    assert text.startswith("Sources disagree on the exchange rate for 22 Sep 2026:")
    assert "Frankfurter gives rate 1.3350" in text
    assert "Bank of England gives rate 0.7491" in text
    assert "base" not in text and "quote" not in text
    assert "unconfirmed until the sources agree" in text


def test_a_value_its_licence_will_not_let_us_display_is_not_quoted() -> None:
    text = describe_conflict(_conflict(
        SourceStatement("Frankfurter", {"rate": "1.3350"}),
        SourceStatement("Twelve Data", None),
    ))
    assert "Frankfurter gives rate 1.3350" in text
    assert "Twelve Data gives a different value (not shown" in text
    assert text.count("1.3350") == 1


def test_an_open_ended_period_names_no_date() -> None:
    conflict = OpenConflict(
        fact_id=uuid.uuid4(), metric_id="GILT_REFERENCE_TERMS", period_start=None,
        statements=(SourceStatement("UK DMO", {"coupon_rate": "4.25"}),
                    SourceStatement("Other", {"coupon_rate": "4.5"})),
        differing_fields=("coupon_rate",),
    )
    assert describe_conflict(conflict).startswith("Sources disagree on the gilt terms:")
