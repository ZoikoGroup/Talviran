"""Plan item 1.4 (TAL-GAP-001 G03/G06): an answer that covers only part of
a question must say which part it leaves out. The questions below are the
ones that came back silently partial in the 2026-12-08 live run."""

from app.modules.evidence.service import (
    Citation,
    FactTable,
    ResearchAnswer,
    _is_uk_us_yield_comparison,
    _unanswered_parts,
)
from app.modules.policy.allowed_output_type import AllowedOutputType

GILT = "4¼% Treasury Stock 2036"


def _answer(title: str, rows: list[tuple[str, str]], citation: str) -> ResearchAnswer:
    return ResearchAnswer(
        text="…",
        facts=FactTable(title=title, rows=rows),
        citations=[Citation(label=citation, meta=None, pill="CURRENT", kind="link")],
        note=None,
        allowed_output_type=AllowedOutputType.FACTUAL_EVIDENCE,
        evidence_bundle_id=None,
    )


GILT_TERMS = _answer(
    GILT,
    [("ISIN", "GB0032452392"), ("Coupon", "4.25% semi-annual")],
    "UK DMO — gilt reference data",
)
GILT_WITH_RISK = _answer(
    GILT,
    [("ISIN", "GB0032452392"), ("Modified duration", "7.61 yrs"), ("DV01", "£0.0710"),
     ("Convexity", "69.04 yr²")],
    "UK DMO — gilt reference data",
)
AAPL_CLOSE = _answer(
    "Apple Inc. — end-of-day price", [("Close price", "347.14 USD")], "Twelve Data"
)
UK_CURVE = _answer(
    "UK nominal gilt spot curve (Bank of England)", [("10Y", "5.162932")],
    "Bank of England — daily nominal gilt spot curve",
)


def test_missing_risk_metrics_are_named() -> None:
    parts = _unanswered_parts(f"What is the modified duration and DV01 of the {GILT}?", GILT_TERMS)
    assert parts == (
        "Modified duration and DV01 are not in this answer: Talvrin has no calculated "
        "risk metrics for this instrument yet.",
    )


def test_risk_metrics_that_are_present_are_not_flagged() -> None:
    query = f"What is the modified duration and DV01 of the {GILT}?"
    assert _unanswered_parts(query, GILT_WITH_RISK) == ()


def test_a_yield_shock_is_flagged_as_not_calculated() -> None:
    query = f"If the yield on the {GILT} rose by 50 basis points, how would its price change?"
    [part] = _unanswered_parts(query, GILT_TERMS)
    assert part.startswith("The effect of a 50 basis points move is not calculated")


def test_fundamentals_are_flagged_for_an_equity_close() -> None:
    assert _unanswered_parts("What is Apple's P/E ratio?", AAPL_CLOSE) == (
        "P/E ratio is not available: Talvrin holds daily closing prices and, for the "
        "shares it covers, annual revenue, net income, basic and diluted earnings per "
        "share and "
        "total assets as filed with the SEC.",
    )
    # Revenue is held (SEC filings), just not in a price answer.
    filed, unheld = _unanswered_parts("Apple revenue and market cap", AAPL_CLOSE)
    assert filed.startswith("Revenue is not in this answer: ask for it on its own")
    assert unheld.startswith("Market capitalisation is not available")


def test_a_one_sided_answer_to_a_two_market_question_says_so() -> None:
    [part] = _unanswered_parts("UK gilt and US Treasury 10 year yields today", UK_CURVE)
    assert part.startswith("The US Treasury side is not in this answer")


def test_a_complete_answer_and_a_refusal_get_nothing() -> None:
    assert _unanswered_parts("What is the UK 10-year gilt yield?", UK_CURVE) == ()
    assert _unanswered_parts("What is the latest closing price of BP?", AAPL_CLOSE) == ()
    refusal = ResearchAnswer(
        text="I can't tell you whether to buy…", facts=None, citations=[], note=None,
        allowed_output_type=AllowedOutputType.NEUTRAL_EDUCATION, evidence_bundle_id=None,
    )
    assert _unanswered_parts("What is Apple's P/E ratio?", refusal) == ()


def test_retail_sales_is_not_mistaken_for_company_revenue() -> None:
    macro = _answer("UK retail sales", [("Retail sales", "1.2%")], "DBnomics — ONS")
    assert _unanswered_parts("UK retail sales", macro) == ()


def test_uk_us_comparisons_are_recognised_but_gilt_names_are_not_us_treasuries() -> None:
    assert _is_uk_us_yield_comparison(
        "Compare the UK 10-year gilt yield with the US 10-year Treasury yield"
    )
    assert _is_uk_us_yield_comparison("Compare 10Y gilts vs 10Y Treasuries")
    assert not _is_uk_us_yield_comparison(f"Compare the {GILT} with the 2037 gilt")
    assert not _is_uk_us_yield_comparison("What is the UK 10-year gilt yield?")


US_CURVE = _answer(
    "US Treasury par yield curve", [("10 Year", "5.04%")],
    "U.S. Department of the Treasury — daily par yield curve rates",
)
GBP_USD = _answer(
    "GBP/USD exchange rate", [("Currency pair", "GBP/USD"), ("Rate", "1.3412")],
    "Frankfurter (European Central Bank reference rates)",
)


def test_an_fx_half_joined_by_and_is_named_not_dropped() -> None:
    """2026-12-25 E2E (D5): the GBP/USD half went unmentioned."""
    query = "What is the US 10-year par yield and what is the GBP/USD exchange rate?"
    assert _unanswered_parts(query, US_CURVE) == (
        "The GBP/USD exchange rate is not in this answer. Ask about it separately.",
    )
    assert _unanswered_parts("What is the GBP/USD exchange rate?", GBP_USD) == ()
    assert _unanswered_parts("What is the GBP/USD rate and the 10-year gilt yield?", GBP_USD) == (
        "Only the GBP/USD exchange rate is in this answer. Ask about the yields separately.",
    )
    assert _unanswered_parts("What is the US 10-year par yield?", US_CURVE) == ()
