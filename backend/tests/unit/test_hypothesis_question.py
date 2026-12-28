"""Plan item 2.4: which chat questions are hypotheses, and exactly what
they state (evidence/hypothesis_question.py)."""

from __future__ import annotations

import datetime as dt
from decimal import Decimal

import pytest

from app.modules.calculation.pipeline import hypothesis_test as ht
from app.modules.calculation.specs.hypothesis_test_v1 import implementation as spec
from app.modules.evidence.hypothesis_question import (
    describe_outcome,
    equity_hypothesis,
    equity_hypothesis_mention,
    parse_hypothesis,
    untested_relationship,
)


@pytest.mark.parametrize(
    ("question", "series", "condition", "start", "end", "threshold", "analysis"),
    [
        ("Did the 10-year gilt yield rise every day from 1 Dec 2026 to 5 Dec 2026?",
         ht.Series(ht.SERIES_GILT_SPOT, "10"), spec.RISES_EVERY_PERIOD,
         dt.date(2026, 12, 1), dt.date(2026, 12, 5), None, spec.DESCRIPTIVE),
        ("Did the US 10-year Treasury yield stay above 4% between 2 January 2026 and "
         "30 January 2026?",
         ht.Series(ht.SERIES_UST_PAR, "BC_10YEAR"), spec.ALWAYS_ABOVE,
         dt.date(2026, 1, 2), dt.date(2026, 1, 30), Decimal("4"), spec.DESCRIPTIVE),
        ("Did GBP/USD fall from 25 November 2026 to 9 December 2026?",
         ht.Series(ht.SERIES_FX, "GBP/USD"), spec.NET_FALL,
         dt.date(2026, 11, 25), dt.date(2026, 12, 9), None, spec.DESCRIPTIVE),
        ("did the 2 year treasury yield fall every day from 14 January to 16 January 2026",
         ht.Series(ht.SERIES_UST_PAR, "BC_2YEAR"), spec.FALLS_EVERY_PERIOD,
         dt.date(2026, 1, 14), dt.date(2026, 1, 16), None, spec.DESCRIPTIVE),
        ("Test the hypothesis that the 30-year gilt yield stayed below 5.5% from "
         "2026-12-01 to 2026-12-07",
         ht.Series(ht.SERIES_GILT_SPOT, "30"), spec.ALWAYS_BELOW,
         dt.date(2026, 12, 1), dt.date(2026, 12, 7), Decimal("5.5"), spec.DESCRIPTIVE),
        ("Did the 10-year Treasury yield rise because of the jobs report, from "
         "December 1, 2026 to December 3, 2026?",
         ht.Series(ht.SERIES_UST_PAR, "BC_10YEAR"), spec.NET_RISE,
         dt.date(2026, 12, 1), dt.date(2026, 12, 3), None, spec.CAUSAL),
        ("Has EUR/USD moved in line with the gilt yield and risen from 1 Dec 2026 to "
         "9 Dec 2026?",
         ht.Series(ht.SERIES_FX, "EUR/USD"), spec.NET_RISE,
         dt.date(2026, 12, 1), dt.date(2026, 12, 9), None, spec.ASSOCIATION),
    ],
)
def test_a_stated_hypothesis_is_read_exactly(
    question: str, series: ht.Series, condition: str, start: dt.date, end: dt.date,
    threshold: Decimal | None, analysis: str,
) -> None:
    parsed = parse_hypothesis(question)
    assert parsed is not None
    r = parsed.request
    assert (r.series, r.condition, r.start, r.end, r.threshold, r.analysis_type) == (
        series, condition, start, end, threshold, analysis
    )


def test_the_proposition_is_stated_back_in_plain_words() -> None:
    parsed = parse_hypothesis(
        "Did the US 10-year Treasury yield stay above 4% between 2 January 2026 and "
        "30 January 2026?"
    )
    assert parsed is not None
    assert parsed.proposition == (
        "The US Treasury 10-year par yield stayed above 4% from 02 Jan 2026 to 30 Jan 2026."
    )


@pytest.mark.parametrize(
    "question",
    [
        "What is the 10-year gilt yield?",  # not a hypothesis
        "Did the 10-year gilt yield rise every day last week?",  # no explicit range
        "Did the 10-year gilt yield rise every day from 1/12/2026 to 5/12/2026?",  # DD/MM
        "Did the gilt yield rise every day from 1 Dec 2026 to 5 Dec 2026?",  # no tenor
        "Did the 10-year yield rise from 1 Dec 2026 to 5 Dec 2026?",  # UK or US?
        "Did the 10-year gilt and Treasury yields rise from 1 Dec 2026 to 5 Dec 2026?",
        "Did GBP/INR fall from 1 Dec 2026 to 5 Dec 2026?",  # outside UK/US scope
        "Did the 10-year gilt yield do well from 1 Dec 2026 to 5 Dec 2026?",  # no condition
        "Did the 10-year gilt yield rise from 1 Dec to 5 Dec?",  # no year at all
        "Should I buy gilts if the 10-year yield rose from 1 Dec 2026 to 5 Dec 2026?",
    ],
)
def test_anything_less_than_a_complete_hypothesis_falls_through(question: str) -> None:
    assert parse_hypothesis(question) is None


def test_a_share_price_hypothesis_names_the_share_for_the_caller_to_resolve() -> None:
    question = "Did Apple shares close above 200 every day from 5 Jan 2026 to 9 Jan 2026?"
    # Not a curve or FX series, so parse_hypothesis leaves it alone ...
    assert parse_hypothesis(question) is None
    # ... and the chat resolves the share from the words before the dates.
    assert equity_hypothesis_mention(question) == "Did Apple shares close above 200 every day"
    built = equity_hypothesis(
        question, ticker="NASDAQ:AAPL", label="Apple Inc. (NASDAQ:AAPL) closing price",
        unit="USD",
    )
    assert built is not None
    assert built.request.series == ht.Series(ht.SERIES_EQUITY, "NASDAQ:AAPL")
    assert built.request.condition == spec.ALWAYS_ABOVE
    assert built.request.threshold == Decimal("200")
    assert built.proposition == (
        "The Apple Inc. (NASDAQ:AAPL) closing price stayed above 200 USD from 05 Jan 2026 "
        "to 09 Jan 2026."
    )


@pytest.mark.parametrize(
    "question",
    [
        # No price wording: not about a share.
        "Did inflation rise from 1 Jan 2026 to 9 Jan 2026?",
        # A curve series is parse_hypothesis's, never a share's.
        "Did the 10-year gilt yield close higher from 1 Dec 2026 to 5 Dec 2026?",
        # No date range.
        "Did Apple shares close higher every day?",
    ],
)
def test_only_a_complete_share_hypothesis_is_a_share_mention(question: str) -> None:
    assert equity_hypothesis_mention(question) is None


def test_a_share_closing_higher_is_a_net_rise() -> None:
    mention = equity_hypothesis_mention("Did Tesla stock close higher from 2 Jan to 9 Jan 2026?")
    assert mention is not None
    built = equity_hypothesis(
        "Did Tesla stock close higher from 2 Jan to 9 Jan 2026?",
        ticker="NASDAQ:TSLA", label="Tesla (NASDAQ:TSLA) closing price", unit="USD",
    )
    assert built is not None and built.request.condition == spec.NET_RISE


def test_share_values_are_shown_in_their_currency() -> None:
    value = {
        "unit": "USD", "outcome": spec.SUPPORTED, "net_change": "3.10",
        "supporting": [
            {"kind": spec.STEP, "periods": ["2026-01-05", "2026-01-06"],
             "values": ["201.00", "204.10"], "fact_ids": ["a", "b"]},
        ],
        "opposing": [], "missing_periods": [], "comparability_breaks": [], "limitations": [],
        "request": {"condition": spec.NET_RISE, "start": "2026-01-05", "end": "2026-01-06"},
        "series_label": "Apple Inc. (NASDAQ:AAPL) closing price", "periods": 2,
        "observations": 2, "falsification_rule": "rule",
    }
    text, rows = describe_outcome("p", value)
    assert "over the whole range it moved 3.10 USD" in text
    assert ("For", "2026-01-05 201.00 USD → 2026-01-06 204.10 USD") in rows
    assert dict(rows)["Overall change"] == "3.10 USD"


def test_a_share_price_is_trimmed_never_rounded() -> None:
    from app.modules.evidence.hypothesis_question import _money

    assert _money("337.00000") == "337.00"
    assert _money("4.59000") == "4.59"
    assert _money("69.255") == "69.255"
    assert _money("-1.5") == "-1.50"


@pytest.mark.parametrize(
    ("question", "condition", "start", "end", "threshold"),
    [
        ("Did UK inflation rise every month from August to October 2026?",
         spec.RISES_EVERY_PERIOD, dt.date(2026, 8, 1), dt.date(2026, 10, 31), None),
        ("Did UK CPI inflation stay below 3.5% from August 2026 to October 2026?",
         spec.ALWAYS_BELOW, dt.date(2026, 8, 1), dt.date(2026, 10, 31), Decimal("3.5")),
        ("Has British inflation fallen between 1 September 2026 and 30 November 2026?",
         spec.NET_FALL, dt.date(2026, 9, 1), dt.date(2026, 11, 30), None),
    ],
)
def test_uk_inflation_is_tested_month_by_month(
    question: str, condition: str, start: dt.date, end: dt.date, threshold: Decimal | None
) -> None:
    parsed = parse_hypothesis(question)
    assert parsed is not None
    assert parsed.request.series == ht.Series(ht.SERIES_MACRO_MONTHLY, "UK_CPI")
    assert (parsed.request.condition, parsed.request.start, parsed.request.end) == (
        condition, start, end
    )
    assert parsed.request.threshold == threshold


def test_a_monthly_proposition_reads_in_months() -> None:
    parsed = parse_hypothesis("Did UK inflation rise every month from August to October 2026?")
    assert parsed is not None
    assert parsed.proposition == (
        "The UK CPI inflation, 12-month rate (ONS) rose every month from Aug 2026 to Oct 2026."
    )


@pytest.mark.parametrize(
    "question",
    [
        # US inflation is not held monthly: never swapped for the UK's.
        "Did US inflation rise every month from August to October 2026?",
        # Inflation with no country named.
        "Did inflation rise every month from August to October 2026?",
    ],
)
def test_inflation_that_is_not_uk_falls_through(question: str) -> None:
    assert parse_hypothesis(question) is None


def test_a_month_ends_on_its_last_day_for_a_daily_series_too() -> None:
    parsed = parse_hypothesis("Did GBP/USD rise from November 2026 to December 2026?")
    assert parsed is not None
    assert (parsed.request.start, parsed.request.end) == (
        dt.date(2026, 11, 1), dt.date(2026, 12, 31)
    )


def test_a_cause_about_no_one_series_is_named_untestable_not_answered_with_a_curve() -> None:
    """2026-12-25 E2E (D3): this got today's gilt curve."""
    q = (
        "Did the Bank of England cause gilt yields to rise from 1 December 2026 to "
        "17 December 2026?"
    )
    assert parse_hypothesis(q) is None
    reason = untested_relationship(q)
    assert reason is not None
    assert reason.startswith("Talvrin has no approved method for testing a cause")
    # "cause" with a series it holds is still a hypothesis, tested as causal.
    named = parse_hypothesis(
        "Did the Bank of England cause the 10-year gilt yield to rise from 1 December 2026 "
        "to 17 December 2026?"
    )
    assert named is not None and named.request.analysis_type == "CAUSAL"
    # A plain description is not refused.
    assert untested_relationship(
        "Did the 10-year gilt yield rise from 1 December 2026 to 17 December 2026?"
    ) is None
    assert untested_relationship("Did the Bank of England cause inflation?") is None
