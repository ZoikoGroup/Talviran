"""The scheduled production market-data refresh, and the alert for when it
stops working.

Until 2026-12-05 nothing refreshed production data on its own: no
scheduler of any kind existed, so live data was only as new as the last
time someone ran scripts/ingest_dev_data.py by hand. That day's live
check found every price five weeks old, with nothing alerting. This
script is the job a scheduler runs (infra/systemd/ has the timer).

One run does three things, in order:

1. Fetches every live UK/US source: the BoE gilt curve, the US Treasury
   curve, GBP/USD from Frankfurter and the BoE, the pilot equities from
   Twelve Data, US Treasury end-of-day prices from FedInvest, and UK/US
   GDP and CPI from DBnomics. Each source runs in
   its own session, so one failing (an HTTP error, a quarantined payload,
   an unexpected exception) never stops the others. Each source re-ingests
   its newest few days and back-fills every day of the last
   backfill.BACKFILL_DAYS (two years for monthly/yearly macro series) that
   Talvrin holds no value for, so an outage leaves no hole once the worker
   runs again (market/backfill.py). Until 2026-12-25 only the newest 5
   curve dates were taken, and longer outages stayed holes for good.
2. Prices bonds against their curve's newest date, through the
   calculation job queue (never compute_and_persist_* directly): every
   onboarded, unmatured bond its spec can price (conventional gilts;
   Treasury Notes and Bonds) whose model price is missing or older than
   that date. Onboarding decides which bonds exist; this job keeps all of
   them priced, including the first time - until 8 Dec 2026 it only
   re-priced bonds that already had a price, so a fresh production
   database never got one ("queued 0 of 0"). Nothing is queued under a
   spec that isn't APPROVED; the run says so in a WARN line instead.
3. Checks freshness. The newest value of each watched daily series (the
   UK and US 10-year curve points, GBP/USD, each pilot equity, the newest
   US Treasury price of any security) must have
   been recorded within its metric's own stale_after boundary in
   market/freshness.py, 7 days for all of them. The longest normal gap
   between two publications is about 5 days, over Easter or Christmas, so
   this never fires on a holiday and still catches a feed that froze.

Any problem goes to stderr as a "PAGE:" line, the exit code is 1, and the
same problems are emailed (scripts/_ops_alert.py: to OPS_ALERT_EMAIL, else
the SMTP mailbox in .env), since nobody reads the journal unprompted.
`--test-alert` sends one test email and exits, to check delivery.
A failed source counts, not only staleness: a fetch
that failed means this run's data did not update. The one exception is
DBnomics (annual World Bank data, see SOURCE_STEPS): its problems are
"WARN:" lines that leave the exit code alone.

Run once (what the systemd timer does, four times a day):

    uv run python -m scripts.run_ingestion_worker

Run continuously (only where nothing external schedules it):

    uv run python -m scripts.run_ingestion_worker --loop --poll-seconds 21600
"""

import argparse
import asyncio
import datetime as dt
import sys
import traceback
import uuid
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.db import get_session_factory
from app.modules.calculation import correction_recompute
from app.modules.calculation.models import (
    STATUS_APPROVED,
    CalculationJob,
    CalculationResult,
    CalculationSpecification,
)
from app.modules.calculation.pipeline.curve_pricing import (
    METRIC_MODEL_IMPLIED_CLEAN_PRICE,
    ModelImpliedPriceSkipped,
)
from app.modules.calculation.pipeline.gilt_model_risk_metrics_pricing import (
    METRIC_GILT_MODEL_RISK_METRICS,
    GiltModelRiskMetricsSkipped,
)
from app.modules.calculation.pipeline.gilt_risk_metrics_pricing import GiltRiskMetricsSkipped
from app.modules.calculation.pipeline.job_queue import (
    enqueue_gilt_model_risk_metrics_job,
    enqueue_model_implied_price_job,
    enqueue_treasury_model_implied_price_job,
    enqueue_treasury_risk_metrics_job,
    recover_stale_jobs,
    run_next_job,
)
from app.modules.calculation.pipeline.treasury_curve_pricing import (
    METRIC_TREASURY_MODEL_IMPLIED_CLEAN_PRICE,
    TreasuryModelImpliedPriceSkipped,
)
from app.modules.calculation.pipeline.treasury_risk_metrics_pricing import (
    METRIC_TREASURY_RISK_METRICS,
    TreasuryRiskMetricsSkipped,
)
from app.modules.market import backfill
from app.modules.market.freshness import DEFAULT_PROFILES
from app.modules.market.models import AcceptedFact
from app.modules.market.pipeline.curve_ingest import (
    METRIC_UK_GILT_NOMINAL_SPOT_CURVE,
    curve_point_subject_id,
)
from app.modules.market.pipeline.equity_ingest import (
    ALIAS_TYPE_TICKER,
    METRIC_EQUITY_EOD_PRICE,
    equity_alias_value,
)
from app.modules.market.pipeline.fx_ingest import METRIC_FX_SPOT_RATE, fx_pair_subject_id
from app.modules.market.pipeline.stages import METRIC_GILT_REFERENCE_TERMS
from app.modules.market.pipeline.treasury_curve_ingest import (
    METRIC_US_TREASURY_PAR_YIELD_CURVE,
    treasury_curve_point_subject_id,
)
from app.modules.market.pipeline.treasury_price_ingest import METRIC_TREASURY_EOD_PRICE
from app.modules.market.pipeline.treasury_securities_ingest import (
    METRIC_TREASURY_SECURITY_REFERENCE_TERMS,
)
from app.modules.market.queries import latest_accepted_fact
from app.modules.reference.models import InstrumentAlias
from app.modules.research import saved_hypotheses
from scripts._connector_registry import (
    MACRO_PILOT_SERIES,
    SourceRunReport,
    ingest_boe_curve_live,
    ingest_boe_fx_pilot,
    ingest_equity_pilot,
    ingest_fx_pilot,
    ingest_macro_pilot,
    ingest_treasury_curve_pilot,
    ingest_treasury_prices_live,
)
from scripts._job_health import check_job_health
from scripts._monitoring_health import check_monitoring_health
from scripts._ops_alert import send_ops_alert
from scripts.load_documents import SOURCE_NAME as DOCUMENTS_SOURCE_NAME
from scripts.load_documents import refresh_step as refresh_documents
from scripts.seed_dev import PILOT_EQUITIES

SessionFactory = async_sessionmaker[AsyncSession]

#: Talvrin covers UK and US markets only. The dev pilot lists in
#: _connector_registry.py still carry India pairs and series from an
#: earlier scope; production never fetches them.
UK_US_FX_QUERIES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("GBP", ("USD",)),
    ("USD", ("GBP",)),
)
UK_US_MACRO_SERIES: tuple[tuple[str, str, str, str], ...] = tuple(
    series
    for series in MACRO_PILOT_SERIES
    if series[0] == "ONS" or series[2].endswith(("-GBR", "-USA"))
)

#: Newest curve dates re-ingested every run (missed older ones are
#: back-filled separately, see market/backfill.py).
CURVE_RECENT_DATES = backfill.RECENT_DATES


def _since() -> dt.date:
    return backfill.backfill_since(dt.datetime.now(dt.UTC).date())


def _macro_since() -> dt.date:
    return backfill.backfill_since(
        dt.datetime.now(dt.UTC).date(), backfill.MACRO_BACKFILL_DAYS
    )

# 10 years: published whenever either curve is published at all, so its
# newest date is the curve's newest date (the same anchor
# price_all_treasury_notes_bonds.py uses).
_UK_CURVE_ANCHOR = curve_point_subject_id(Decimal(10))
_US_CURVE_ANCHOR = treasury_curve_point_subject_id("BC_10YEAR")


@dataclass(frozen=True)
class SourceStep:
    name: str
    run: Callable[[AsyncSession], Awaitable[SourceRunReport]]
    #: False only for data where a failed fetch changes nothing a user sees
    #: for months: its problems are logged as WARN lines, not paged.
    pages: bool = True


SOURCE_STEPS: tuple[SourceStep, ...] = (
    SourceStep(
        "BoE gilt curve",
        lambda s: ingest_boe_curve_live(
            s, recent_dates=CURVE_RECENT_DATES, backfill_since=_since()
        ),
    ),
    SourceStep(
        "US Treasury curve",
        lambda s: ingest_treasury_curve_pilot(
            s, recent_dates=CURVE_RECENT_DATES, backfill_since=_since()
        ),
    ),
    SourceStep(
        "Frankfurter FX",
        lambda s: ingest_fx_pilot(s, queries=UK_US_FX_QUERIES, backfill_since=_since()),
    ),
    SourceStep("BoE FX", lambda s: ingest_boe_fx_pilot(s, backfill_since=_since())),
    SourceStep(
        "Twelve Data equities", lambda s: ingest_equity_pilot(s, backfill_since=_since())
    ),
    # After the US Treasury curve: its held dates are the days FedInvest
    # should have prices for.
    SourceStep(
        "US Treasury prices",
        lambda s: ingest_treasury_prices_live(s, backfill_since=_since()),
    ),
    # World Bank annual GDP and CPI: new values arrive about twice a year,
    # and DBnomics times out and rate-limits (HTTP 429) often enough that
    # paging on it would be noise - seen on this worker's first live run,
    # 2026-12-05.
    SourceStep(
        "DBnomics macro",
        lambda s: ingest_macro_pilot(
            s, series=UK_US_MACRO_SERIES, backfill_since=_macro_since()
        ),
        pages=False,
    ),
    # The two UK DMO PDFs chat's document answers search. Re-fetched every
    # run so a new edition is picked up; unchanged bytes are a no-op. Pages
    # only if the documents end up missing (see refresh_step) - production
    # had none until this step existed (found live 2026-12-09).
    SourceStep(DOCUMENTS_SOURCE_NAME, refresh_documents),
)


def _describe(exc: BaseException) -> str:
    return f"unexpected error ({type(exc).__name__}: {exc})"


# --- 1. Sources -------------------------------------------------------------


@dataclass
class SourceOutcome:
    pages: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


async def run_sources(factory: SessionFactory) -> SourceOutcome:
    outcome = SourceOutcome()
    for step in SOURCE_STEPS:
        found = outcome.pages if step.pages else outcome.warnings
        try:
            async with factory() as session:
                report = await step.run(session)
        except Exception as exc:  # noqa: BLE001 - one source's bug must not stop the rest
            traceback.print_exc()
            found.append(f"{step.name}: {_describe(exc)}")
            continue
        found.extend(f"{report.source}: {problem}" for problem in report.problems)
    return outcome


# --- 2. Re-pricing ----------------------------------------------------------


@dataclass(frozen=True)
class RepricingTarget:
    label: str
    spec_code: str
    result_metric_id: str
    curve_metric_id: str
    #: The series whose newest date is the pricing date. None: the newest
    #: date of curve_metric_id across every subject (a per-security price
    #: file such as FedInvest, where no single security lasts for ever).
    curve_anchor_subject_id: uuid.UUID | None
    enqueue: Callable[..., Awaitable[uuid.UUID]]
    #: Where an instrument's maturity lives: its reference-terms fact.
    terms_metric_id: str
    maturity_field: str
    #: Whether the spec can price a bond with these reference terms.
    priceable: Callable[[Mapping[str, object]], bool] = lambda _terms: True


REPRICING_TARGETS: tuple[RepricingTarget, ...] = (
    RepricingTarget(
        label="Gilt model prices",
        spec_code="gilt_price_from_curve_v1",
        result_metric_id=METRIC_MODEL_IMPLIED_CLEAN_PRICE,
        curve_metric_id=METRIC_UK_GILT_NOMINAL_SPOT_CURVE,
        curve_anchor_subject_id=_UK_CURVE_ANCHOR,
        enqueue=enqueue_model_implied_price_job,
        terms_metric_id=METRIC_GILT_REFERENCE_TERMS,
        maturity_field="redemption_date",
    ),
    # After "Gilt model prices" on purpose: every job is queued before the
    # queue is drained, oldest first, so a date's model price always exists
    # by the time its duration job runs.
    RepricingTarget(
        label="Gilt duration and DV01 (model estimate)",
        spec_code="gilt_model_risk_metrics_v1",
        result_metric_id=METRIC_GILT_MODEL_RISK_METRICS,
        curve_metric_id=METRIC_UK_GILT_NOMINAL_SPOT_CURVE,
        curve_anchor_subject_id=_UK_CURVE_ANCHOR,
        enqueue=enqueue_gilt_model_risk_metrics_job,
        terms_metric_id=METRIC_GILT_REFERENCE_TERMS,
        maturity_field="redemption_date",
    ),
    RepricingTarget(
        label="Treasury model prices",
        spec_code="treasury_price_from_curve_v1",
        result_metric_id=METRIC_TREASURY_MODEL_IMPLIED_CLEAN_PRICE,
        curve_metric_id=METRIC_US_TREASURY_PAR_YIELD_CURVE,
        curve_anchor_subject_id=_US_CURVE_ANCHOR,
        enqueue=enqueue_treasury_model_implied_price_job,
        terms_metric_id=METRIC_TREASURY_SECURITY_REFERENCE_TERMS,
        maturity_field="maturity_date",
        # treasury_price_from_curve_v1 prices Notes and Bonds only (TIPS,
        # Bills and FRNs are out of its scope, see its docstring).
        priceable=lambda terms: terms.get("security_type") in {"Note", "Bond"},
    ),
    RepricingTarget(
        label="Treasury duration and DV01",
        spec_code="treasury_risk_metrics_v1",
        result_metric_id=METRIC_TREASURY_RISK_METRICS,
        curve_metric_id=METRIC_TREASURY_EOD_PRICE,
        curve_anchor_subject_id=None,
        enqueue=enqueue_treasury_risk_metrics_job,
        terms_metric_id=METRIC_TREASURY_SECURITY_REFERENCE_TERMS,
        maturity_field="maturity_date",
        priceable=lambda terms: terms.get("security_type") in {"Note", "Bond"},
    ),
)

_SKIPPED_OUTCOMES = (
    ModelImpliedPriceSkipped,
    GiltRiskMetricsSkipped,
    TreasuryModelImpliedPriceSkipped,
    TreasuryRiskMetricsSkipped,
    GiltModelRiskMetricsSkipped,
)


def instruments_to_price(
    priceable: Iterable[uuid.UUID],
    latest_priced: Iterable[tuple[uuid.UUID, dt.date]],
    *,
    curve_date: dt.date,
    already_attempted: set[uuid.UUID],
    maturity_dates: Mapping[uuid.UUID, dt.date],
) -> list[uuid.UUID]:
    """Bonds whose newest model price is missing or predates the curve's
    newest date - every priceable onboarded bond plus every bond priced
    before - minus:
      - any that already had a job for that date. A job that ran and was
        skipped or failed is not re-queued every run; its reason is on its
        calculation_job row.
      - any that have matured by that date. Both pricing specs settle on
        the curve date itself, and the bond math refuses a settlement on or
        after maturity ("settlement_date must be strictly before
        maturity_date"), so such a job could only fail - every day, for
        every bond that has ever matured. Five did on the first live run.
    """
    priced_as_of = dict(latest_priced)
    candidates = set(priceable) | set(priced_as_of)
    return sorted(
        subject_id
        for subject_id in candidates
        if (subject_id not in priced_as_of or priced_as_of[subject_id] < curve_date)
        and subject_id not in already_attempted
        and not (subject_id in maturity_dates and maturity_dates[subject_id] <= curve_date)
    )


def _maturity_dates(
    terms_facts: Iterable[AcceptedFact], *, maturity_field: str
) -> dict[uuid.UUID, dt.date]:
    dates: dict[uuid.UUID, dt.date] = {}
    for fact in terms_facts:
        raw = fact.value.get(maturity_field)
        if isinstance(raw, str):
            try:
                dates[fact.subject_id] = dt.date.fromisoformat(raw)
            except ValueError:
                continue  # unreadable: let the job decide, as before
    return dates


async def queue_repricing(
    session: AsyncSession, target: RepricingTarget, warnings: list[str] | None = None
) -> int:
    spec = (
        await session.execute(
            select(CalculationSpecification).where(
                CalculationSpecification.code == target.spec_code
            )
        )
    ).scalar_one_or_none()
    if spec is None:
        print(f"{target.label}: no {target.spec_code} specification, nothing to re-price.")
        return 0
    if spec.status != STATUS_APPROVED:
        # Every job would only be skipped by the pricing code's own
        # APPROVED gate, so queue none and say why.
        message = (
            f"{target.label}: {target.spec_code} is {spec.status}, so no bond is priced. "
            f"Approve it with: uv run python -m scripts.approve_calculation_spec "
            f"{target.spec_code}"
        )
        print(message)
        if warnings is not None:
            warnings.append(message)
        return 0

    if target.curve_anchor_subject_id is None:
        anchor = (
            await session.execute(
                select(AcceptedFact)
                .where(
                    AcceptedFact.metric_id == target.curve_metric_id,
                    AcceptedFact.status == "ACTIVE",
                )
                .order_by(func.lower(AcceptedFact.valid_range).desc())
                .limit(1)
            )
        ).scalar_one_or_none()
    else:
        anchor = await latest_accepted_fact(
            session, subject_id=target.curve_anchor_subject_id, metric_id=target.curve_metric_id
        )
    if anchor is None or anchor.valid_range.lower is None:
        print(f"{target.label}: no {target.curve_metric_id} data held, nothing to price.")
        return 0
    curve_date = anchor.valid_range.lower.date()

    latest_priced = (
        (
            await session.execute(
                select(CalculationResult.subject_id, func.max(CalculationResult.as_of_date))
                .where(
                    CalculationResult.metric_id == target.result_metric_id,
                    CalculationResult.status == "ACTIVE",
                )
                .group_by(CalculationResult.subject_id)
            )
        )
        .tuples()
        .all()
    )
    already_attempted = set(
        (
            await session.execute(
                select(CalculationJob.subject_id).where(
                    CalculationJob.calculation_specification_id == spec.id,
                    CalculationJob.as_of_date == curve_date,
                )
            )
        ).scalars()
    )
    terms_facts = (
        (
            await session.execute(
                select(AcceptedFact).where(
                    AcceptedFact.metric_id == target.terms_metric_id,
                    AcceptedFact.status == "ACTIVE",
                )
            )
        )
        .scalars()
        .all()
    )
    priceable = {fact.subject_id for fact in terms_facts if target.priceable(fact.value)}
    behind = instruments_to_price(
        priceable,
        latest_priced,
        curve_date=curve_date,
        already_attempted=already_attempted,
        maturity_dates=_maturity_dates(terms_facts, maturity_field=target.maturity_field),
    )
    for instrument_id in behind:
        await target.enqueue(
            session,
            instrument_id=instrument_id,
            as_of_date=curve_date,
            calculation_specification_id=spec.id,
        )
    await session.commit()
    print(
        f"{target.label}: queued {len(behind)} of {len(priceable | {s for s, _ in latest_priced})} "
        f"bond(s) for the {curve_date} curve ({len(latest_priced)} priced before)."
    )
    return len(behind)


async def drain_calculation_queue(factory: SessionFactory) -> None:
    """run_next_job commits each job itself and wants a fresh session per
    call (see its docstring). A job that raises comes back as a skipped
    outcome marked FAILED, never an exception, so this always terminates.
    """
    async with factory() as session:
        recovered = await recover_stale_jobs(session)
    if recovered.requeued or recovered.quarantined:
        print(
            f"Calculation queue: {recovered.requeued} job(s) left by a stopped worker "
            f"requeued, {recovered.quarantined} poison job(s) quarantined."
        )
    computed = 0
    skip_reasons: dict[str, int] = {}
    while True:
        async with factory() as session:
            run = await run_next_job(session)
        if run is None:
            break
        if isinstance(run.outcome, _SKIPPED_OUTCOMES):
            reason = run.outcome.reason.split(" - ")[0][:80]
            skip_reasons[reason] = skip_reasons.get(reason, 0) + 1
        else:
            computed += 1
    print(f"Calculation queue: computed {computed}, skipped {sum(skip_reasons.values())}.")
    for reason, count in sorted(skip_reasons.items(), key=lambda kv: -kv[1]):
        print(f"  {count:4d}  {reason}")


async def reprice(factory: SessionFactory, warnings: list[str] | None = None) -> list[str]:
    problems: list[str] = []
    for target in REPRICING_TARGETS:
        try:
            async with factory() as session:
                await queue_repricing(session, target, warnings)
        except Exception as exc:  # noqa: BLE001 - same isolation as the sources
            traceback.print_exc()
            problems.append(f"{target.label}: {_describe(exc)}")
    # Drained even when nothing new was queued: jobs a crashed earlier run
    # (or another script) left PENDING would otherwise wait forever.
    try:
        await drain_calculation_queue(factory)
    except Exception as exc:  # noqa: BLE001
        traceback.print_exc()
        problems.append(f"Calculation queue: {_describe(exc)}")
    return problems


async def recompute_corrections(factory: SessionFactory) -> list[str]:
    """Plan item 2.3: re-runs, through their own approved pipelines, the
    calculations a material correction reached, one correction per
    transaction, and retries any that stopped before (so approving a
    method clears its backlog). A calculation that still could not be
    recomputed is a WARN, not a PAGE, repeated each run until it is
    recomputed or reviewed: the answers that used it already say a fact
    behind them was corrected, and its outcome row records why."""
    warnings: list[str] = []
    async with factory() as session:
        pending = await correction_recompute.pending_corrections(session)
    for event_id in pending:
        async with factory() as session:
            rows = await correction_recompute.recompute_for_correction(
                session, correction_event_id=event_id
            )
            await session.commit()
        counts: dict[str, int] = {}
        for row in rows:
            counts[row.outcome] = counts.get(row.outcome, 0) + 1
        print(f"Correction {event_id}: " + ", ".join(f"{n} {k}" for k, n in sorted(counts.items())))
        waiting = [row for row in rows if row.outcome in ("STOPPED", "BLOCKED")]
        if waiting:
            warnings.append(
                f"Correction {event_id}: {len(waiting)} calculation(s) not recomputed - "
                + "; ".join(
                    f"{row.calculation_result_id} {row.outcome.lower()} ({row.reason})"
                    for row in waiting
                )
                + ". Approve the method, or review with "
                "`python -m scripts.review_correction_recompute`."
            )
    return warnings


async def recheck_hypotheses(factory: SessionFactory) -> list[str]:
    """Plan item 2.4: re-tests every saved hypothesis against the facts
    held now and flags those whose evidence changed (research/
    saved_hypotheses.py). One that could not be re-tested is a WARN: it
    keeps its last result, which is still shown."""
    async with factory() as session:
        summary = await saved_hypotheses.recheck_saved_hypotheses(session)
        await session.commit()
    print(
        f"Saved hypotheses: {summary.checked} re-tested, {summary.changed} with changed evidence"
    )
    return [
        f"Saved hypothesis {saved_id} not re-tested ({code})" for saved_id, code in summary.refused
    ]


# --- 3. Freshness -----------------------------------------------------------


@dataclass(frozen=True)
class SeriesState:
    label: str
    metric_id: str
    newest_value_date: dt.date | None
    recorded_at: dt.datetime | None


def staleness_problem(state: SeriesState, *, now: dt.datetime) -> str | None:
    """None if the series is fresh enough, otherwise the alert text.

    Measured from when Talvrin recorded its newest value (the
    knowledge_range lower bound), the same clock compute_freshness uses for
    the freshness pill a user sees - so this fires exactly when users would
    start seeing a series that has stopped updating, not on market dates,
    which lag publication by a business day for both curves.
    """
    if state.recorded_at is None:
        return f"{state.label}: no data held at all"
    limit = DEFAULT_PROFILES[state.metric_id].stale_after
    age = now - state.recorded_at
    if age <= limit:
        return None
    return (
        f"{state.label}: newest value is for {state.newest_value_date}, recorded "
        f"{state.recorded_at:%Y-%m-%d %H:%M} UTC, {age.days} days ago, past the "
        f"{limit.days}-day stale limit - this series has stopped updating"
    )


async def _ticker_instrument_id(session: AsyncSession, alias: str) -> uuid.UUID | None:
    # A plain read, not identity_resolution.resolve_instrument_by_alias:
    # that one writes an audit event on a miss, and a check shouldn't write.
    return (
        await session.execute(
            select(InstrumentAlias.instrument_id).where(
                InstrumentAlias.alias_type == ALIAS_TYPE_TICKER,
                InstrumentAlias.alias_value == alias,
            )
        )
    ).scalar_one_or_none()


async def _series_state(
    session: AsyncSession, *, label: str, metric_id: str, subject_id: uuid.UUID
) -> SeriesState:
    fact = await latest_accepted_fact(session, subject_id=subject_id, metric_id=metric_id)
    if fact is None:
        return SeriesState(label, metric_id, newest_value_date=None, recorded_at=None)
    valid_from = fact.valid_range.lower
    return SeriesState(
        label,
        metric_id,
        newest_value_date=valid_from.date() if valid_from is not None else None,
        recorded_at=fact.knowledge_range.lower,
    )


async def _newest_state(session: AsyncSession, *, label: str, metric_id: str) -> SeriesState:
    """The newest value of a metric across every subject - for a file
    source like FedInvest, where no single CUSIP is watched for ever
    (each one matures)."""
    fact = (
        await session.execute(
            select(AcceptedFact)
            .where(AcceptedFact.metric_id == metric_id, AcceptedFact.status == "ACTIVE")
            .order_by(func.lower(AcceptedFact.valid_range).desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if fact is None:
        return SeriesState(label, metric_id, newest_value_date=None, recorded_at=None)
    valid_from = fact.valid_range.lower
    return SeriesState(
        label,
        metric_id,
        newest_value_date=valid_from.date() if valid_from is not None else None,
        recorded_at=fact.knowledge_range.lower,
    )


async def check_freshness(factory: SessionFactory, *, now: dt.datetime) -> list[str]:
    problems: list[str] = []
    async with factory() as session:
        watched: list[tuple[str, str, uuid.UUID]] = [
            ("UK gilt spot curve 10Y", METRIC_UK_GILT_NOMINAL_SPOT_CURVE, _UK_CURVE_ANCHOR),
            ("US Treasury par curve 10Y", METRIC_US_TREASURY_PAR_YIELD_CURVE, _US_CURVE_ANCHOR),
            ("GBP/USD spot rate", METRIC_FX_SPOT_RATE, fx_pair_subject_id("GBP", "USD")),
        ]
        for _issuer, symbol, exchange_code, _country, _currency in PILOT_EQUITIES:
            alias = equity_alias_value(exchange_code, symbol)
            instrument_id = await _ticker_instrument_id(session, alias)
            if instrument_id is None:
                problems.append(f"{alias} close: not onboarded (no {ALIAS_TYPE_TICKER} alias)")
                continue
            watched.append((f"{alias} close", METRIC_EQUITY_EOD_PRICE, instrument_id))

        states = [
            await _series_state(session, label=label, metric_id=metric_id, subject_id=subject_id)
            for label, metric_id, subject_id in watched
        ]
        states.append(
            await _newest_state(
                session, label="US Treasury prices", metric_id=METRIC_TREASURY_EOD_PRICE
            )
        )
        for state in states:
            label = state.label
            problem = staleness_problem(state, now=now)
            if problem is not None:
                problems.append(problem)
            elif state.recorded_at is not None:
                hours = (now - state.recorded_at).total_seconds() / 3600
                print(
                    f"Fresh: {label}, newest value for {state.newest_value_date}, "
                    f"recorded {hours:.0f}h ago."
                )
    return problems


# --- Monitoring health ------------------------------------------------------

#: The monitoring worker heartbeats at the start of every sweep (every 30s
#: by default). Five minutes allows for a slow sweep without missing an
#: evaluator that has actually stopped.
MONITORING_HEARTBEAT_MAX_STALENESS = dt.timedelta(minutes=5)
#: Dead-lettered alert emails since roughly the previous run (runs are six
#: hours apart), so each one is reported once or twice, not forever.
MONITORING_DEAD_LETTER_LOOKBACK = dt.timedelta(hours=7)


async def check_monitoring(factory: SessionFactory, *, now: dt.datetime) -> list[str]:
    """V22: this job runs from its own timer, apart from the monitoring
    worker's service, so it is an independent place to notice that the
    evaluator stopped or that rules stopped being evaluated (and it already
    emails ops). See scripts/_monitoring_health.py.
    """
    health = await check_monitoring_health(
        factory,
        max_heartbeat_staleness=MONITORING_HEARTBEAT_MAX_STALENESS,
        dead_letter_lookback=MONITORING_DEAD_LETTER_LOOKBACK,
        now=now,
    )
    return health.problems


async def check_jobs(factory: SessionFactory, *, now: dt.datetime) -> list[str]:
    """V34: poison jobs quarantined since about the previous run, and
    research jobs nobody is draining (scripts/_job_health.py)."""
    health = await check_job_health(factory, lookback=MONITORING_DEAD_LETTER_LOOKBACK, now=now)
    return health.problems


# --- Run --------------------------------------------------------------------


async def run_once() -> int:
    factory = get_session_factory()
    print(f"Ingestion run started {dt.datetime.now(dt.UTC):%Y-%m-%d %H:%M:%S} UTC.")
    sources = await run_sources(factory)
    problems = sources.pages
    problems += await reprice(factory, sources.warnings)
    try:
        sources.warnings.extend(await recompute_corrections(factory))
    except Exception as exc:  # noqa: BLE001 - report it like any other problem
        traceback.print_exc()
        problems.append(f"Correction recompute: {_describe(exc)}")
    try:
        sources.warnings.extend(await recheck_hypotheses(factory))
    except Exception as exc:  # noqa: BLE001 - report it like any other problem
        traceback.print_exc()
        problems.append(f"Saved hypothesis re-test: {_describe(exc)}")
    try:
        problems += await check_freshness(factory, now=dt.datetime.now(dt.UTC))
    except Exception as exc:  # noqa: BLE001 - report it like any other problem
        traceback.print_exc()
        problems.append(f"Freshness check: {_describe(exc)}")
    try:
        problems += await check_monitoring(factory, now=dt.datetime.now(dt.UTC))
    except Exception as exc:  # noqa: BLE001 - report it like any other problem
        traceback.print_exc()
        problems.append(f"Monitoring check: {_describe(exc)}")
    try:
        problems += await check_jobs(factory, now=dt.datetime.now(dt.UTC))
    except Exception as exc:  # noqa: BLE001 - report it like any other problem
        traceback.print_exc()
        problems.append(f"Job queue check: {_describe(exc)}")

    for warning in sources.warnings:
        print(f"WARN: {warning}", file=sys.stderr)
    if not problems:
        print("Run finished: every paged source fetched, every watched series is fresh.")
        return 0
    for problem in problems:
        print(f"PAGE: {problem}", file=sys.stderr)
    print(f"Run finished with {len(problems)} problem(s), listed on stderr.")
    await send_ops_alert(
        job=ALERT_JOB_NAME,
        problems=problems,
        warnings=sources.warnings,
        how_to_check=ALERT_HOW_TO_CHECK,
    )
    return 1


ALERT_JOB_NAME = "Market-data refresh"
ALERT_HOW_TO_CHECK = "sudo journalctl -u talvrin-ingestion.service -n 100 --no-pager"


async def send_test_alert() -> int:
    """--test-alert: one email with a made-up problem, to prove delivery
    works end to end without waiting for a real failure."""
    sent = await send_ops_alert(
        job=ALERT_JOB_NAME,
        problems=["This is a test alert sent with --test-alert. No action needed."],
        how_to_check=ALERT_HOW_TO_CHECK,
        test=True,
    )
    return 0 if sent else 1


async def run(*, loop: bool, poll_seconds: float) -> int:
    exit_code = await run_once()
    if not loop:
        return exit_code
    try:
        while True:
            await asyncio.sleep(poll_seconds)
            exit_code = await run_once()
    except KeyboardInterrupt:
        return exit_code


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--loop", action="store_true", help="keep running instead of exiting")
    parser.add_argument("--poll-seconds", type=float, default=6 * 3600.0)
    parser.add_argument(
        "--test-alert",
        action="store_true",
        help="send one test alert email and exit, without fetching anything",
    )
    args = parser.parse_args()
    if args.test_alert:
        sys.exit(asyncio.run(send_test_alert()))
    sys.exit(asyncio.run(run(loop=args.loop, poll_seconds=args.poll_seconds)))


if __name__ == "__main__":
    main()
