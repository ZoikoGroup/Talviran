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


# --- which filings become facts ----------------------------------------------

import dataclasses  # noqa: E402

from app.modules.market.freshness import DEFAULT_PROFILES  # noqa: E402
from app.modules.market.pipeline.reconciliation_policy import DEFAULT_POLICIES  # noqa: E402
from app.modules.market.pipeline.sec_fundamentals_ingest import (  # noqa: E402
    COVERED_COMPANIES,
    collapse_filings,
)


def _candidates(name: str) -> list[FundamentalCandidate]:
    return [r for r in _read(name) if isinstance(r, FundamentalCandidate)]


def test_an_unchanged_comparative_is_not_a_second_fact() -> None:
    kept = collapse_filings(_candidates("sec_companyfacts_CIK0000320193.json"))
    fy2025 = [
        c for c in kept
        if c.metric_id == METRIC_REVENUE and c.period_end == dt.date(2025, 9, 27)
    ]
    # Filed in the FY2025 10-K and again, unchanged, in the FY2026 10-K:
    # one fact, sourced from the filing that first stated it.
    assert [(c.accession, c.value) for c in fy2025] == [
        ("0000320193-25-000079", Decimal("416161000000"))
    ]


def test_a_restated_figure_is_kept_after_the_original_in_filing_order() -> None:
    [original] = [
        c for c in _candidates("sec_companyfacts_CIK0000320193.json")
        if c.metric_id == METRIC_REVENUE and c.accession == "0000320193-25-000079"
        and c.period_end == dt.date(2025, 9, 27)
    ]
    restated = dataclasses.replace(
        original, accession="later", filed=dt.date(2026, 11, 3), value=Decimal("416000000000")
    )
    again = dataclasses.replace(restated, accession="later-still", filed=dt.date(2027, 11, 1))
    assert [c.accession for c in collapse_filings([again, restated, original])] == [
        original.accession, "later"
    ]


def test_one_unit_per_period_the_newest_filings() -> None:
    eur = _candidates("sec_companyfacts_CIK0000839923.json")[0]
    usd = dataclasses.replace(eur, unit="USD", filed=eur.filed - dt.timedelta(days=400))
    assert collapse_filings([usd, eur]) == [eur]


def test_every_sec_metric_ships_with_freshness_and_a_policy() -> None:
    for metric in (METRIC_REVENUE, METRIC_NET_INCOME, METRIC_DILUTED_EPS, METRIC_TOTAL_ASSETS):
        assert metric in DEFAULT_PROFILES and metric in DEFAULT_POLICIES
    assert {c.cik for c in COVERED_COMPANIES} == {320193, 789019, 839923, 313807, 901832}


# --- access rules (TAL-DATA-REG-003 §4.1) ----------------------------------

import pytest  # noqa: E402

from app.modules.market.connectors.sec_company_facts import client as sec_client  # noqa: E402
from app.modules.market.connectors.sec_company_facts.mapping import (  # noqa: E402
    BASIS_ISSUER_REPORTED,
    METRIC_BASIC_EPS,
    parse_submissions,
)
from app.modules.market.pipeline.sec_fundamentals_ingest import fundamental_value  # noqa: E402


class _Script:
    """A fake SEC answering a fixed sequence of statuses, counting calls."""

    def __init__(
        self, *answers: int | type[httpx.TransportError], retry_after: str | None = None
    ) -> None:
        self.answers = list(answers)
        self.calls = 0
        self.retry_after = retry_after

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        answer = self.answers.pop(0) if self.answers else 200
        if isinstance(answer, type):
            raise answer("boom", request=request)
        headers = {"content-type": "application/json"}
        if self.retry_after and answer == 429:
            headers["retry-after"] = self.retry_after
        return httpx.Response(answer, content=b"{}", headers=headers)


async def _get(script: _Script, slept: list[float]) -> httpx.Response:
    async def sleep(seconds: float) -> None:
        slept.append(seconds)

    async with httpx.AsyncClient(transport=httpx.MockTransport(script)) as client:
        return await sec_client.sec_get(client, "https://data.sec.gov/x", sleep=sleep)


@pytest.fixture(autouse=True)
def _fresh_access() -> None:
    sec_client.reset_access()


async def test_a_429_or_5xx_is_retried_with_backoff_and_retry_after() -> None:
    slept: list[float] = []
    script = _Script(503, 429, 200, retry_after="7")
    response = await _get(script, slept)
    assert response.status_code == 200 and script.calls == 3
    backoffs = [s for s in slept if s >= 1]
    assert backoffs == [1.0, 7.0]  # 2**0 after the 503; Retry-After after the 429


async def test_a_timeout_is_retried_then_raised() -> None:
    slept: list[float] = []
    script = _Script(*([httpx.ReadTimeout] * sec_client.MAX_ATTEMPTS))
    with pytest.raises(httpx.ReadTimeout):
        await _get(script, slept)
    assert script.calls == sec_client.MAX_ATTEMPTS


async def test_a_403_stops_every_further_request_without_contacting_sec() -> None:
    script = _Script(403)
    with pytest.raises(sec_client.SecAccessStopped):
        await _get(script, [])
    assert sec_client.access_stopped() is not None
    with pytest.raises(sec_client.SecAccessStopped):
        await _get(script, [])
    assert script.calls == 1


async def test_a_429_that_outlasts_the_retries_stops_access() -> None:
    script = _Script(*([429] * sec_client.MAX_ATTEMPTS))
    with pytest.raises(sec_client.SecAccessStopped):
        await _get(script, [])
    assert script.calls == sec_client.MAX_ATTEMPTS


async def test_requests_are_spaced_by_the_shared_throttle() -> None:
    slept: list[float] = []
    script = _Script(200, 200)
    await _get(script, slept)
    await _get(script, slept)
    assert slept and max(slept) <= sec_client.MIN_INTERVAL
    assert sec_client.MIN_INTERVAL >= 0.1  # never more than 10 a second


def test_each_filing_carries_secs_acceptance_time_and_main_document() -> None:
    record = parse_submissions((_FIXTURES / "sec_submissions_CIK0000320193.json").read_bytes())
    assert record is not None
    info = record.filings["0000320193-26-000026"]
    assert info.form == "10-K"
    assert info.accepted_at == dt.datetime(2026, 11, 3, 13, 5, 15, tzinfo=dt.UTC)
    assert info.primary_document == "aapl-20260926.htm"


async def test_figures_carry_the_filings_acceptance_link_and_issuer_basis() -> None:
    async with httpx.AsyncClient(transport=_transport(
        "sec_submissions_CIK0000320193.json", "sec_companyfacts_CIK0000320193.json"
    )) as client:
        connector = SecCompanyFactsConnector(client, cik=320193, ticker="AAPL")
        rows = validate_and_parse(connector, await connector.acquire())
    assert not isinstance(rows, Quarantined)
    basic = _of(rows, METRIC_BASIC_EPS, "2026-09-26", "0000320193-26-000026")
    assert (basic.value, basic.unit) == (Decimal("9.01"), "USD/shares")  # as filed
    value = fundamental_value(basic)
    assert value["accepted_at"] == "2026-11-03T13:05:15+00:00"
    assert value["source_url"] == (
        "https://www.sec.gov/Archives/edgar/data/320193/000032019326000026/aapl-20260926.htm"
    )
    assert value["basis"] == BASIS_ISSUER_REPORTED
