"""Plan item 2.4: which chat questions are hypotheses, and exactly what
they state (evidence/hypothesis_question.py)."""

from __future__ import annotations

import datetime as dt
from decimal import Decimal

import pytest

from app.modules.calculation.pipeline import hypothesis_test as ht
from app.modules.calculation.specs.hypothesis_test_v1 import implementation as spec
from app.modules.evidence.hypothesis_question import parse_hypothesis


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
