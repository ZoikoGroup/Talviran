"""SEC EDGAR company facts (plan item 5.1, G18): annual figures read from
captured live responses (trimmed to the concepts used), each keyed by its
own period, with the filing that published it."""

import datetime as dt
from decimal import Decimal
from pathlib import Path

from app.modules.market.connectors.sec_company_facts.mapping import (
    METRIC_DILUTED_EPS,
    METRIC_NET_INCOME,
    METRIC_REVENUE,
    METRIC_TOTAL_ASSETS,
    FundamentalCandidate,
    RecordIssue,
    parse_company_facts,
    submission_tickers,
)

_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


def _read(name: str) -> list[FundamentalCandidate | RecordIssue]:
    return parse_company_facts((_FIXTURES / name).read_bytes())


def _of(
    rows: list[FundamentalCandidate | RecordIssue], metric: str, end: str, accn: str
) -> FundamentalCandidate:
    [row] = [
        r for r in rows
        if isinstance(r, FundamentalCandidate) and r.metric_id == metric
        and r.period_end == dt.date.fromisoformat(end) and r.accession == accn
    ]
    return row


def test_apples_fiscal_2026_annual_figures_as_filed() -> None:
    rows = _read("sec_companyfacts_CIK0000320193.json")
    assert not [r for r in rows if isinstance(r, RecordIssue)]
    accn = "0000320193-26-000026"
    revenue = _of(rows, METRIC_REVENUE, "2026-09-26", accn)
    assert (revenue.value, revenue.unit, revenue.period_start) == (
        Decimal("478834000000"), "USD", dt.date(2025, 9, 28)
    )
    assert revenue.concept == "RevenueFromContractWithCustomerExcludingAssessedTax"
    assert (revenue.form, revenue.filed) == ("10-K", dt.date(2026, 11, 3))
    assert _of(rows, METRIC_NET_INCOME, "2026-09-26", accn).value == Decimal("132175000000")
    eps = _of(rows, METRIC_DILUTED_EPS, "2026-09-26", accn)
    assert (eps.value, eps.unit) == (Decimal("8.98"), "USD/shares")
    assets = _of(rows, METRIC_TOTAL_ASSETS, "2026-09-26", accn)
    assert (assets.value, assets.period_start) == (Decimal("404548000000"), None)


def test_a_comparative_year_is_kept_per_filing_never_merged() -> None:
    rows = _read("sec_companyfacts_CIK0000320193.json")
    first = _of(rows, METRIC_REVENUE, "2025-09-27", "0000320193-25-000079")
    again = _of(rows, METRIC_REVENUE, "2025-09-27", "0000320193-26-000026")
    assert first.value == again.value == Decimal("416161000000")
    assert (first.filed, again.filed) == (dt.date(2025, 10, 31), dt.date(2026, 11, 3))


def test_only_year_long_periods_count_as_annual() -> None:
    spans = [
        (r.period_end - r.period_start).days
        for r in _read("sec_companyfacts_CIK0000320193.json")
        if isinstance(r, FundamentalCandidate) and r.period_start is not None
    ]
    assert spans and all(350 <= days < 380 for days in spans)


def test_uk_companies_are_read_from_their_ifrs_20f_in_the_reported_currency() -> None:
    bp = _read("sec_companyfacts_CIK0000313807.json")
    revenue = [r for r in bp if isinstance(r, FundamentalCandidate)
               and r.metric_id == METRIC_REVENUE]
    assert revenue and {(r.taxonomy, r.concept, r.form, r.unit) for r in revenue} == {
        ("ifrs-full", "Revenue", "20-F", "USD")
    }
    vod = _read("sec_companyfacts_CIK0000839923.json")
    assert {r.unit for r in vod if isinstance(r, FundamentalCandidate)
            and r.metric_id == METRIC_REVENUE} == {"EUR"}


def test_unreadable_input_is_an_issue_never_a_guess() -> None:
    assert parse_company_facts(b"<html>") == [RecordIssue(None, "not JSON")]
    assert parse_company_facts(b'{"cik": 1}') == [RecordIssue(None, "no facts object")]
    bad = (
        b'{"cik": 1, "entityName": "X", "facts": {"us-gaap": {"Assets": {"units": {"USD": ['
        b'{"end": "2026-12-31", "val": "n/a", "accn": "a", "form": "10-K", "fp": "FY",'
        b' "filed": "2027-02-01"}]}}}}}'
    )
    [issue] = parse_company_facts(bad)
    assert isinstance(issue, RecordIssue) and issue.reason == "missing or unreadable field"


def test_identity_comes_from_secs_own_ticker_list() -> None:
    assert submission_tickers((_FIXTURES / "sec_submissions_CIK0000320193.json").read_bytes()) == (
        320193, frozenset({"AAPL"})
    )
    cik, tickers = submission_tickers(
        (_FIXTURES / "sec_submissions_CIK0000313807.json").read_bytes()
    ) or (0, frozenset())
    assert cik == 313807 and "BP" in tickers
    assert submission_tickers(b"[]") is None


# --- the connector, over a fake transport serving the captured files --------

import httpx  # noqa: E402

from app.modules.market.connectors.base import Quarantined, validate_and_parse  # noqa: E402
from app.modules.market.connectors.sec_company_facts.reference_connector import (  # noqa: E402
    SecCompanyFactsConnector,
)


def _transport(submissions: str, facts: str) -> httpx.MockTransport:
    def handle(request: httpx.Request) -> httpx.Response:
        assert request.headers["User-Agent"]
        name = submissions if "/submissions/" in request.url.path else facts
        return httpx.Response(
            200, content=(_FIXTURES / name).read_bytes(),
            headers={"content-type": "application/json"},
        )

    return httpx.MockTransport(handle)


async def test_the_connector_reads_a_company_sec_confirms_is_that_share() -> None:
    async with httpx.AsyncClient(transport=_transport(
        "sec_submissions_CIK0000320193.json", "sec_companyfacts_CIK0000320193.json"
    )) as client:
        connector = SecCompanyFactsConnector(client, cik=320193, ticker="aapl")
        payload = await connector.acquire()
        rows = validate_and_parse(connector, payload)
    assert not isinstance(rows, Quarantined)
    assert any(isinstance(r, FundamentalCandidate) and r.cik == 320193 for r in rows)
    assert connector.checkpoint(payload).token == "0000320193-26-000026"


async def test_a_cik_sec_does_not_list_for_the_ticker_is_quarantined() -> None:
    # BP's SEC record does not list AAPL: the figures are never read.
    async with httpx.AsyncClient(transport=_transport(
        "sec_submissions_CIK0000313807.json", "sec_companyfacts_CIK0000313807.json"
    )) as client:
        connector = SecCompanyFactsConnector(client, cik=313807, ticker="AAPL")
        result = validate_and_parse(connector, await connector.acquire())
    assert result == Quarantined(reasons=("SEC does not list AAPL for this CIK",))


async def test_a_document_for_another_company_is_refused() -> None:
    async with httpx.AsyncClient(transport=_transport(
        "sec_submissions_CIK0000320193.json", "sec_companyfacts_CIK0000313807.json"
    )) as client:
        connector = SecCompanyFactsConnector(client, cik=320193, ticker="AAPL")
        result = validate_and_parse(connector, await connector.acquire())
    assert result == [RecordIssue(None, "document is for a different CIK")]
