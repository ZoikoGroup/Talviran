"""The scheduled ingestion worker's pure decisions (scripts.run_ingestion_worker
and the helpers it added to scripts._connector_registry): which days a curve
run re-ingests, which markets it fetches, when a series counts as stopped,
and which bonds get re-priced. The fetch/DB plumbing around them is the
same connector and pipeline code ingest_dev_data.py already exercises.
"""

import datetime as dt
import uuid

import httpx
import pytest

from app.modules.market.models import AcceptedFact
from scripts._connector_registry import SourceRunReport, fetch_error, most_recent_dates
from scripts.run_ingestion_worker import (
    REPRICING_TARGETS,
    SOURCE_STEPS,
    UK_US_FX_QUERIES,
    UK_US_MACRO_SERIES,
    SeriesState,
    _maturity_dates,
    instruments_to_price,
    staleness_problem,
)

_NOW = dt.datetime(2026, 12, 5, 12, 15, tzinfo=dt.UTC)


# --- which curve days a run ingests ------------------------------------------


def test_most_recent_dates_keeps_the_latest_distinct_days() -> None:
    # A curve feed repeats each date once per tenor.
    days = [dt.date(2026, 12, d) for d in (1, 1, 2, 2, 3, 3, 4, 4)]
    assert most_recent_dates(days, 2) == {dt.date(2026, 12, 3), dt.date(2026, 12, 4)}
    assert most_recent_dates(days, 1) == {dt.date(2026, 12, 4)}


def test_most_recent_dates_with_fewer_days_than_asked_takes_them_all() -> None:
    days = [dt.date(2026, 12, 1), dt.date(2026, 12, 2)]
    assert most_recent_dates(days, 5) == set(days)


def test_most_recent_dates_rejects_a_count_below_one() -> None:
    with pytest.raises(ValueError):
        most_recent_dates([dt.date(2026, 12, 1)], 0)


# --- market scope: UK and US only ---------------------------------------------


def test_production_fx_queries_are_gbp_usd_only() -> None:
    currencies = {base for base, _ in UK_US_FX_QUERIES} | {
        quote for _, quotes in UK_US_FX_QUERIES for quote in quotes
    }
    assert currencies == {"GBP", "USD"}
    # GBP base is the ordering boe_fx also feeds, so the two sources reconcile.
    assert ("GBP", ("USD",)) in UK_US_FX_QUERIES


def test_production_macro_series_are_uk_and_us_gdp_and_cpi() -> None:
    world_bank = {
        (series[2].rsplit("-", 1)[1], series[3])
        for series in UK_US_MACRO_SERIES
        if series[0] == "WB"
    }
    assert world_bank == {
        ("GBR", "MACRO_GDP"),
        ("GBR", "MACRO_CPI"),
        ("USA", "MACRO_GDP"),
        ("USA", "MACRO_CPI"),
    }
    # Plus ONS's monthly UK CPI rate, so "latest UK inflation" is not a
    # years-old World Bank figure - and nothing outside the UK/US.
    assert ("ONS", "MM23", "D7G7.M", "MACRO_CPI") in UK_US_MACRO_SERIES
    assert len(UK_US_MACRO_SERIES) == 5


def test_every_source_runs_once_per_run() -> None:
    names = [step.name for step in SOURCE_STEPS]
    assert len(names) == len(set(names)) == 8
    assert "BoE gilt curve" in names
    assert "US Treasury prices" in names
    assert "DMO documents" in names


def test_only_the_annual_macro_source_is_exempt_from_paging() -> None:
    # Everything users see as a daily price or rate must page when it fails.
    assert [step.name for step in SOURCE_STEPS if not step.pages] == ["DBnomics macro"]


# --- when a series has stopped updating ----------------------------------------


def _state(*, recorded_days_ago: float | None, metric_id: str = "EQUITY_EOD_PRICE") -> SeriesState:
    recorded_at = None if recorded_days_ago is None else _NOW - dt.timedelta(days=recorded_days_ago)
    return SeriesState(
        label="NYSE:BP close",
        metric_id=metric_id,
        newest_value_date=dt.date(2026, 10, 29) if recorded_at else None,
        recorded_at=recorded_at,
    )


def test_a_value_recorded_yesterday_is_fresh() -> None:
    assert staleness_problem(_state(recorded_days_ago=1), now=_NOW) is None


def test_the_longest_holiday_gap_is_not_an_alert() -> None:
    # Easter: Wednesday's curve is recorded Thursday, Thursday's not until
    # Tuesday afternoon - about five days, plus up to six hours between runs.
    for metric_id in ("UK_GILT_NOMINAL_SPOT_CURVE", "US_TREASURY_PAR_YIELD_CURVE", "FX_SPOT_RATE"):
        assert (
            staleness_problem(_state(recorded_days_ago=5.25, metric_id=metric_id), now=_NOW) is None
        )


def test_a_value_older_than_the_stale_limit_is_an_alert() -> None:
    # The live state found 2026-12-05: the newest BP close was recorded
    # 2026-10-29, over five weeks earlier.
    problem = staleness_problem(_state(recorded_days_ago=37), now=_NOW)
    assert problem is not None
    assert "NYSE:BP close" in problem
    assert "2026-10-29" in problem
    assert "37 days ago" in problem
    assert "7-day stale limit" in problem


def test_just_past_the_limit_alerts_and_just_inside_does_not() -> None:
    assert staleness_problem(_state(recorded_days_ago=6.9), now=_NOW) is None
    assert staleness_problem(_state(recorded_days_ago=7.1), now=_NOW) is not None


def test_a_series_with_no_data_at_all_is_an_alert() -> None:
    problem = staleness_problem(_state(recorded_days_ago=None), now=_NOW)
    assert problem == "NYSE:BP close: no data held at all"


def test_an_unregistered_metric_fails_loudly() -> None:
    # Same contract as compute_freshness: no silent default.
    with pytest.raises(KeyError):
        staleness_problem(_state(recorded_days_ago=1, metric_id="NOT_A_METRIC"), now=_NOW)


# --- which bonds get re-priced ----------------------------------------------------


def test_only_instruments_priced_before_the_curve_date_and_not_yet_tried_are_queued() -> None:
    behind, current, tried = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    curve_date = dt.date(2026, 12, 4)
    queued = instruments_to_price(
        [],
        [
            (behind, dt.date(2026, 10, 27)),
            (current, curve_date),
            (tried, dt.date(2026, 10, 27)),
        ],
        curve_date=curve_date,
        already_attempted={tried},
        maturity_dates={},
    )
    assert queued == [behind]


def test_nothing_is_queued_when_every_price_is_current() -> None:
    curve_date = dt.date(2026, 12, 4)
    priced = [(uuid.uuid4(), curve_date) for _ in range(3)]
    assert (
        instruments_to_price(
            [s for s, _ in priced],
            priced,
            curve_date=curve_date,
            already_attempted=set(),
            maturity_dates={},
        )
        == []
    )


def test_bonds_matured_by_the_curve_date_are_not_queued() -> None:
    # Pricing settles on the curve date, and the bond math refuses a
    # settlement on or after maturity - these jobs could only fail.
    matured, maturing_today, live, terms_unknown = (uuid.uuid4() for _ in range(4))
    curve_date = dt.date(2026, 12, 3)
    old_price = dt.date(2026, 10, 27)
    queued = instruments_to_price(
        [],
        [(s, old_price) for s in (matured, maturing_today, live, terms_unknown)],
        curve_date=curve_date,
        already_attempted=set(),
        maturity_dates={
            matured: dt.date(2026, 11, 30),
            maturing_today: curve_date,
            live: dt.date(2027, 11, 30),
        },
    )
    # No readable maturity: queued, and the job itself decides, as before.
    assert sorted(queued) == sorted([live, terms_unknown])


def test_onboarded_bonds_never_priced_are_queued_for_their_first_price() -> None:
    # Production on 7 Dec 2026: 70 gilts onboarded, none ever priced, and
    # re-pricing queued "0 of 0". The first price is this job's too.
    never_priced, matured, tried, current = (uuid.uuid4() for _ in range(4))
    curve_date = dt.date(2026, 12, 4)
    queued = instruments_to_price(
        [never_priced, matured, tried, current],
        [(current, curve_date)],
        curve_date=curve_date,
        already_attempted={tried},
        maturity_dates={matured: dt.date(2026, 3, 7)},
    )
    assert queued == [never_priced]


def test_a_bond_priced_before_stays_queued_even_without_priceable_terms() -> None:
    # Re-pricing what was priced before never depends on today's filter.
    old = uuid.uuid4()
    queued = instruments_to_price(
        [],
        [(old, dt.date(2026, 10, 27))],
        curve_date=dt.date(2026, 12, 4),
        already_attempted=set(),
        maturity_dates={},
    )
    assert queued == [old]


def test_treasury_pricing_covers_notes_and_bonds_only() -> None:
    treasury = next(t for t in REPRICING_TARGETS if t.spec_code == "treasury_price_from_curve_v1")
    gilt = next(t for t in REPRICING_TARGETS if t.spec_code == "gilt_price_from_curve_v1")
    assert treasury.priceable({"security_type": "Note"})
    assert treasury.priceable({"security_type": "Bond"})
    for other in ("Bill", "TIPS", "FRN", None):
        assert not treasury.priceable({"security_type": other})
    # Only conventional gilts are onboarded (onboard_all_gilts.py).
    assert gilt.priceable({"coupon_rate": "4.25"})


def test_maturity_dates_are_read_from_each_reference_terms_fact() -> None:
    gilt, treasury, unreadable = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    facts = [
        AcceptedFact(subject_id=gilt, value={"redemption_date": "2036-03-07"}),
        AcceptedFact(subject_id=treasury, value={"maturity_date": "2026-11-30"}),
        AcceptedFact(subject_id=unreadable, value={"redemption_date": "not a date"}),
    ]
    assert _maturity_dates(facts, maturity_field="redemption_date") == {gilt: dt.date(2036, 3, 7)}
    assert _maturity_dates(facts, maturity_field="maturity_date") == {
        treasury: dt.date(2026, 11, 30)
    }


# --- source reports ---------------------------------------------------------------


def test_a_reported_problem_is_kept_and_printed(capsys: pytest.CaptureFixture[str]) -> None:
    report = SourceRunReport(source="BoE FX")
    report.problem("live fetch failed (timeout).")
    assert report.problems == ["live fetch failed (timeout)."]
    assert "BoE FX: live fetch failed (timeout)." in capsys.readouterr().out


def test_a_timeout_with_no_message_still_says_what_happened() -> None:
    # The first live run printed "live fetch failed ()" for two DBnomics
    # timeouts: httpx timeouts have an empty str().
    assert fetch_error(httpx.ReadTimeout("")) == "ReadTimeout"
    assert fetch_error(httpx.ConnectError("refused")) == "ConnectError: refused"


# --- The alert email ---------------------------------------------------------


def _stub_run(
    monkeypatch: pytest.MonkeyPatch,
    *,
    pages: list[str],
    stale: list[str],
    monitoring: list[str] | None = None,
) -> list[dict[str, object]]:
    from scripts import run_ingestion_worker as worker

    async def run_sources(factory: object) -> worker.SourceOutcome:
        return worker.SourceOutcome(pages=list(pages), warnings=["DBnomics: ReadTimeout"])

    async def reprice(factory: object, warnings: list[str] | None = None) -> list[str]:
        return []

    async def recompute_corrections(factory: object) -> list[str]:
        return []

    async def recheck_hypotheses(factory: object) -> list[str]:
        return []

    async def check_freshness(factory: object, *, now: dt.datetime) -> list[str]:
        return list(stale)

    async def check_monitoring(factory: object, *, now: dt.datetime) -> list[str]:
        return list(monitoring or [])

    async def check_jobs(factory: object, *, now: dt.datetime) -> list[str]:
        return []

    alerts: list[dict[str, object]] = []

    async def send_ops_alert(**kwargs: object) -> bool:
        alerts.append(kwargs)
        return True

    monkeypatch.setattr(worker, "get_session_factory", lambda: None)
    monkeypatch.setattr(worker, "run_sources", run_sources)
    monkeypatch.setattr(worker, "reprice", reprice)
    monkeypatch.setattr(worker, "recompute_corrections", recompute_corrections)
    monkeypatch.setattr(worker, "recheck_hypotheses", recheck_hypotheses)
    monkeypatch.setattr(worker, "check_freshness", check_freshness)
    monkeypatch.setattr(worker, "check_monitoring", check_monitoring)
    monkeypatch.setattr(worker, "check_jobs", check_jobs)
    monkeypatch.setattr(worker, "send_ops_alert", send_ops_alert)
    return alerts


async def test_a_failing_run_emails_every_problem(monkeypatch: pytest.MonkeyPatch) -> None:
    from scripts.run_ingestion_worker import run_once

    alerts = _stub_run(
        monkeypatch,
        pages=["Twelve Data BP: HTTPStatusError"],
        stale=["NYSE:BP close: newest value 9 days old"],
    )
    assert await run_once() == 1
    assert len(alerts) == 1
    assert alerts[0]["problems"] == [
        "Twelve Data BP: HTTPStatusError",
        "NYSE:BP close: newest value 9 days old",
    ]
    assert alerts[0]["warnings"] == ["DBnomics: ReadTimeout"]


async def test_a_clean_run_sends_no_email(monkeypatch: pytest.MonkeyPatch) -> None:
    # A DBnomics warning alone is not a problem: no email, exit 0.
    from scripts.run_ingestion_worker import run_once

    alerts = _stub_run(monkeypatch, pages=[], stale=[])
    assert await run_once() == 0
    assert alerts == []


async def test_a_dead_monitoring_evaluator_is_paged(monkeypatch: pytest.MonkeyPatch) -> None:
    # V22: the refresh job runs apart from the monitoring worker, so it is
    # where a stopped evaluator gets noticed and emailed.
    from scripts.run_ingestion_worker import run_once

    dead = "Monitoring evaluator 'monitoring-worker-1' is DEAD - last heartbeat 2h ago"
    alerts = _stub_run(monkeypatch, pages=[], stale=[], monitoring=[dead])
    assert await run_once() == 1
    assert alerts[0]["problems"] == [dead]
