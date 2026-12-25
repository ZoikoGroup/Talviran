"""Ingests the live trusted-data-layer connectors (Frankfurter FX, BoE FX,
DBnomics macro, Twelve Data equities, the US Treasury curve, and - for
the scheduled worker - the BoE gilt curve) into the database.

Two callers:
  - scripts/ingest_dev_data.py, the manually-invoked dev script, through
    ingest_all() (it does its own BoE curve block, with a captured-fixture
    fallback and the seed gilt's pricing job, so ingest_all() leaves the
    BoE curve out).
  - scripts/run_ingestion_worker.py, the scheduled production job (see its
    docstring and infra/systemd/), which calls each function on its own,
    in its own session, and uses the SourceRunReport each returns to raise
    an alert when a source fails.

Every function prints the same progress lines either way. The leading
underscore on this module's filename is deliberate: these are those two
scripts' own internal helpers, not a general-purpose connector framework
to import from app code.
"""

import asyncio
import datetime as dt
import hashlib
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.modules.market.connectors.base import AcquiredPayload, Quarantined, validate_and_parse
from app.modules.market.connectors.boe_fx.reference_connector import BoEFxConnector
from app.modules.market.connectors.boe_yield_curve.mapping import (
    CurvePointCandidate as BoECurvePointCandidate,
)
from app.modules.market.connectors.boe_yield_curve.reference_connector import (
    BoEYieldCurveConnector,
)
from app.modules.market.connectors.dbnomics_macro.mapping import MacroObservationCandidate
from app.modules.market.connectors.dbnomics_macro.reference_connector import (
    DBnomicsMacroConnector,
)
from app.modules.market.connectors.frankfurter_fx.mapping import FxRateCandidate
from app.modules.market.connectors.frankfurter_fx.reference_connector import (
    FrankfurterFxConnector,
)
from app.modules.market.connectors.treasury_fedinvest.client import FedInvestFlowError
from app.modules.market.connectors.treasury_fedinvest.mapping import TreasuryPriceCandidate
from app.modules.market.connectors.treasury_fedinvest.reference_connector import (
    DATASET_CODE as FEDINVEST_DATASET_CODE,
)
from app.modules.market.connectors.treasury_fedinvest.reference_connector import (
    TreasuryFedInvestConnector,
)
from app.modules.market.connectors.treasury_yield_curve.mapping import (
    CurvePointCandidate as TreasuryCurvePointCandidate,
)
from app.modules.market.connectors.treasury_yield_curve.reference_connector import (
    TreasuryYieldCurveConnector,
)
from app.modules.market.connectors.twelve_data_equity.mapping import EquityEodPriceCandidate
from app.modules.market.connectors.twelve_data_equity.reference_connector import (
    TwelveDataEquityConnector,
)
from app.modules.market.models import Dataset, Source, SourceArtifact
from app.modules.market.pipeline.curve_ingest import (
    CurveIngestSkipped,
    ingest_curve_point_candidate,
)
from app.modules.market.pipeline.equity_ingest import (
    EquityIngestSkipped,
    ingest_equity_eod_price_candidate,
)
from app.modules.market.pipeline.fx_ingest import FxIngestSkipped, ingest_fx_rate_candidate
from app.modules.market.pipeline.macro_ingest import (
    MacroIngestSkipped,
    ingest_macro_observation_candidate,
)
from app.modules.market.pipeline.reconciliation_policy import (
    MACRO_CPI_POLICY,
    MACRO_GDP_POLICY,
    ReconciliationPolicy,
)
from app.modules.market.pipeline.treasury_curve_ingest import (
    TreasuryCurveIngestSkipped,
    ingest_treasury_curve_point_candidate,
)
from app.modules.market.pipeline.treasury_price_ingest import (
    TreasuryPriceIngestSkipped,
    ingest_treasury_price_candidate,
)
from app.modules.rights.models import RightsProfile
from scripts.seed_dev import (
    BOE_FX_RIGHTS_PROFILE_CODE,
    DBNOMICS_MACRO_RIGHTS_PROFILE_CODE,
    FRANKFURTER_FX_RIGHTS_PROFILE_CODE,
    PILOT_EQUITIES,
    TREASURY_FEDINVEST_PRICES_RIGHTS_PROFILE_CODE,
    TWELVE_DATA_EQUITY_RIGHTS_PROFILE_CODE,
    US_TREASURY_YIELD_CURVE_RIGHTS_PROFILE_CODE,
)

#: (base currency, quote currencies) — covers the 5 pilot pairs (GBP/INR,
#: GBP/USD, USD/GBP, USD/INR, EUR/INR) across 3 acquisitions, since
#: Frankfurter serves several quote currencies per base in one call.
#: GBP->USD (added to the GBP query, not the existing USD->GBP one)
#: deliberately matches boe_fx's own base/quote convention (GBP base, USD
#: quote): fx_pair_subject_id is order-sensitive, USD->GBP and GBP->USD
#: are different subjects, and only the GBP-base ordering is what boe_fx
#: also feeds - only that one actually reconciles against it.
FX_PILOT_QUERIES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("GBP", ("INR", "USD")),
    ("USD", ("GBP", "INR")),
    ("EUR", ("INR",)),
)

#: (provider_code, dataset_code, series_code, metric_id) — confirmed real
#: against DBnomics' live API (2026-09-18), not guessed.
MACRO_PILOT_SERIES: tuple[tuple[str, str, str, str], ...] = (
    ("WB", "WDI", "A-NY.GDP.MKTP.CD-IND", "MACRO_GDP"),
    ("WB", "WDI", "A-FP.CPI.TOTL.ZG-IND", "MACRO_CPI"),
    ("WB", "WDI", "A-NY.GDP.MKTP.CD-GBR", "MACRO_GDP"),
    ("WB", "WDI", "A-FP.CPI.TOTL.ZG-GBR", "MACRO_CPI"),
    ("WB", "WDI", "A-NY.GDP.MKTP.CD-USA", "MACRO_GDP"),
    ("WB", "WDI", "A-FP.CPI.TOTL.ZG-USA", "MACRO_CPI"),
    # ONS's monthly UK CPI 12-month rate (verified live 2026-12-17: latest
    # 2026-10 = 3.6). The World Bank series above stop at 2023.
    ("ONS", "MM23", "D7G7.M", "MACRO_CPI"),
)

_MACRO_POLICIES: dict[str, ReconciliationPolicy] = {
    "MACRO_GDP": MACRO_GDP_POLICY,
    "MACRO_CPI": MACRO_CPI_POLICY,
}

# Twelve Data's free tier allows ~8 requests/minute - a plain sleep
# between calls is a script-level throttle, not production rate-limiting
# (no retry/rate-limit machinery exists in any connector).
_TWELVE_DATA_THROTTLE_SECONDS = 8

BOE_CURVE_RIGHTS_PROFILE_CODE = "boe.yield-curve"


@dataclass
class SourceRunReport:
    """What one source's run achieved. `problems` lists anything that kept
    data from arriving at all (a failed fetch, a quarantined payload, a
    missing API key) - the scheduled worker alerts on it; ingest_dev_data.py
    ignores the report. `skipped` counts single records the pipeline
    declined (e.g. an unresolved ticker): printed, not alerted on, since
    the worker's freshness check catches a series that stops updating.
    """

    source: str
    ingested: int = 0
    skipped: int = 0
    problems: list[str] = field(default_factory=list)

    def problem(self, message: str) -> None:
        print(f"{self.source}: {message}")
        self.problems.append(message)


def fetch_error(exc: httpx.HTTPError) -> str:
    """An httpx error as readable text. A timeout's str() is empty, which
    printed as "live fetch failed ()" - the type is the useful part."""
    text = str(exc)
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


def most_recent_dates(dates: Iterable[dt.date], count: int) -> set[dt.date]:
    """The `count` latest distinct dates. A curve feed carries many days;
    the dev script only ever wanted the latest one (count=1), while the
    scheduled worker takes the last few so a missed run (server down over
    a weekend) leaves no hole in the history. Re-ingesting a day already
    held is a NO_CHANGE re-confirmation, not a duplicate.
    """
    if count < 1:
        raise ValueError(f"count must be at least 1, got {count}")
    return set(sorted(set(dates))[-count:])


async def _rights_profile_id(session: AsyncSession, code: str) -> uuid.UUID:
    profile = (
        await session.execute(select(RightsProfile).where(RightsProfile.code == code))
    ).scalar_one()
    return profile.id


async def _seed_source_artifact(
    session: AsyncSession,
    *,
    source_code: str,
    source_name: str,
    dataset_code: str,
    dataset_name: str,
    media_type: str,
    raw_bytes: bytes,
    source_modified_at: dt.datetime | None = None,
) -> SourceArtifact:
    # Stable, idempotent Source.code == source_code (find-or-create), not a
    # randomized suffix per run - a real gap found while wiring boe_fx:
    # ingest_and_reconcile's cross-source gathering now joins BACK through
    # Source.code to resolve each sibling observation's source for
    # reconciliation-policy precedence matching. A randomized code here
    # would silently break that match (ordered_source_codes=("frankfurter",
    # "boe") would never equal "frankfurter-a1b2c3"), even though nothing
    # depended on this table's exact code before that gathering existed.
    source = (
        await session.execute(select(Source).where(Source.code == source_code))
    ).scalar_one_or_none()
    if source is None:
        source = Source(code=source_code, name=source_name)
        session.add(source)
        await session.flush()

    dataset = (
        await session.execute(
            select(Dataset).where(Dataset.source_id == source.id, Dataset.code == dataset_code)
        )
    ).scalar_one_or_none()
    if dataset is None:
        dataset = Dataset(source_id=source.id, code=dataset_code, name=dataset_name)
        session.add(dataset)
        await session.flush()
    artifact = SourceArtifact(
        dataset_id=dataset.id,
        sha256=hashlib.sha256(raw_bytes).hexdigest(),
        storage_ref=f"dev-live://{source_code}",
        media_type=media_type,
        byte_length=len(raw_bytes),
        retrieved_at=dt.datetime.now(dt.UTC),
        source_modified_at=source_modified_at,
    )
    session.add(artifact)
    await session.flush()
    return artifact


async def ingest_fx_pilot(
    session: AsyncSession,
    queries: tuple[tuple[str, tuple[str, ...]], ...] = FX_PILOT_QUERIES,
) -> SourceRunReport:
    report = SourceRunReport(source="Frankfurter FX")
    rights_id = await _rights_profile_id(session, FRANKFURTER_FX_RIGHTS_PROFILE_CODE)
    async with httpx.AsyncClient() as client:
        for base_currency, quotes in queries:
            connector = FrankfurterFxConnector(
                client, base_currency=base_currency, quote_currencies=quotes
            )
            try:
                payload = await connector.acquire()
            except httpx.HTTPError as exc:
                report.problem(
                    f"{base_currency}->{quotes} live fetch failed ({fetch_error(exc)})."
                )
                continue

            candidates_or_quarantine = validate_and_parse(connector, payload)
            if isinstance(candidates_or_quarantine, Quarantined):
                report.problem(
                    f"{base_currency}->{quotes} quarantined ({candidates_or_quarantine.reasons})."
                )
                continue

            artifact = await _seed_source_artifact(
                session,
                source_code="frankfurter",
                source_name="Frankfurter (dev)",
                dataset_code="rates",
                dataset_name="Frankfurter Rates",
                media_type="application/json",
                raw_bytes=payload.raw_bytes,
                source_modified_at=payload.source_modified_at,
            )
            ingested = 0
            for candidate in candidates_or_quarantine:
                if not isinstance(candidate, FxRateCandidate):
                    continue
                result = await ingest_fx_rate_candidate(
                    session,
                    candidate=candidate,
                    source_artifact_id=artifact.id,
                    source_code="frankfurter",
                    dataset_code="rates",
                    rights_profile_id=rights_id,
                    fetched_at=payload.fetched_at,
                )
                if isinstance(result, FxIngestSkipped):
                    report.skipped += 1
                    print(
                        f"  FX {candidate.base_currency}/{candidate.quote_currency}: "
                        f"skipped ({result.reason})."
                    )
                else:
                    ingested += 1
            await session.commit()
            report.ingested += ingested
            print(f"Frankfurter {base_currency}->{quotes}: ingested {ingested} rate(s).")
    return report


async def ingest_boe_fx_pilot(session: AsyncSession) -> SourceRunReport:
    """The second real FX_SPOT_RATE source (alongside frankfurter) - see
    reconciliation_policy.FX_SPOT_RATE_POLICY's own docstring. Ingests
    every day the feed returns (up to boe_fx.client._LOOKBACK_DAYS back),
    not just the latest - each is its own day-scoped fact, same reasoning
    as the BoE yield curve's own multi-point-per-acquisition handling.
    """
    report = SourceRunReport(source="BoE FX")
    rights_id = await _rights_profile_id(session, BOE_FX_RIGHTS_PROFILE_CODE)
    async with httpx.AsyncClient() as client:
        connector = BoEFxConnector(client)
        try:
            payload = await connector.acquire()
        except httpx.HTTPError as exc:
            report.problem(f"live fetch failed ({fetch_error(exc)}).")
            return report

        candidates_or_quarantine = validate_and_parse(connector, payload)
        if isinstance(candidates_or_quarantine, Quarantined):
            report.problem(f"quarantined ({candidates_or_quarantine.reasons}).")
            return report

        artifact = await _seed_source_artifact(
            session,
            source_code="boe",
            source_name="Bank of England (dev)",
            dataset_code="fx-daily-spot-rates",
            dataset_name="BoE Daily GBP/USD Spot Rate",
            media_type="text/csv",
            raw_bytes=payload.raw_bytes,
            source_modified_at=payload.source_modified_at,
        )
        for candidate in candidates_or_quarantine:
            if not isinstance(candidate, FxRateCandidate):
                continue
            result = await ingest_fx_rate_candidate(
                session,
                candidate=candidate,
                source_artifact_id=artifact.id,
                source_code="boe",
                dataset_code="fx-daily-spot-rates",
                rights_profile_id=rights_id,
                fetched_at=payload.fetched_at,
            )
            if isinstance(result, FxIngestSkipped):
                report.skipped += 1
                print(f"  BoE FX {candidate.as_of}: skipped ({result.reason}).")
            else:
                report.ingested += 1
        await session.commit()
        print(f"BoE FX: ingested {report.ingested} day(s).")
    return report


async def ingest_macro_pilot(
    session: AsyncSession,
    series: tuple[tuple[str, str, str, str], ...] = MACRO_PILOT_SERIES,
) -> SourceRunReport:
    report = SourceRunReport(source="DBnomics macro")
    rights_id = await _rights_profile_id(session, DBNOMICS_MACRO_RIGHTS_PROFILE_CODE)
    async with httpx.AsyncClient() as client:
        for provider_code, dataset_code, series_code, metric_id in series:
            connector = DBnomicsMacroConnector(
                client,
                provider_code=provider_code,
                dataset_code=dataset_code,
                series_code=series_code,
            )
            try:
                payload = await connector.acquire()
            except httpx.HTTPError as exc:
                report.problem(f"{series_code} live fetch failed ({fetch_error(exc)}).")
                continue

            candidates_or_quarantine = validate_and_parse(connector, payload)
            if isinstance(candidates_or_quarantine, Quarantined):
                report.problem(f"{series_code} quarantined ({candidates_or_quarantine.reasons}).")
                continue

            observations = [
                c for c in candidates_or_quarantine if isinstance(c, MacroObservationCandidate)
            ]
            if not observations:
                report.problem(f"{series_code} returned no observations.")
                continue
            # DBnomics' `observations=1` param means "include observations"
            # (a boolean flag), not a limit - a real response carries the
            # series' full history, so picking the latest is this script's
            # job, same as it filters the BoE curve feed to its latest date.
            latest = max(observations, key=lambda c: c.period_start_day)

            artifact = await _seed_source_artifact(
                session,
                source_code="dbnomics",
                source_name="DBnomics (dev)",
                dataset_code=f"{provider_code}.{dataset_code}",
                dataset_name=f"{provider_code} {dataset_code}",
                media_type="application/json",
                raw_bytes=payload.raw_bytes,
                source_modified_at=payload.source_modified_at,
            )
            result = await ingest_macro_observation_candidate(
                session,
                candidate=latest,
                metric_id=metric_id,
                policy=_MACRO_POLICIES[metric_id],
                source_artifact_id=artifact.id,
                source_code="dbnomics",
                dataset_code=f"{provider_code}.{dataset_code}",
                rights_profile_id=rights_id,
                fetched_at=payload.fetched_at,
            )
            await session.commit()
            if isinstance(result, MacroIngestSkipped):
                report.skipped += 1
                print(f"DBnomics {series_code}: skipped ({result.reason}).")
            else:
                report.ingested += 1
                print(f"DBnomics {series_code}: ingested {latest.period} = {latest.value}.")
    return report


async def ingest_equity_pilot(session: AsyncSession) -> SourceRunReport:
    report = SourceRunReport(source="Twelve Data equities")
    settings = get_settings()
    if not settings.twelve_data_api_key:
        report.problem("TWELVE_DATA_API_KEY not set - skipping equity ingestion.")
        return report

    rights_id = await _rights_profile_id(session, TWELVE_DATA_EQUITY_RIGHTS_PROFILE_CODE)
    async with httpx.AsyncClient() as client:
        for _issuer_name, symbol, exchange_code, _country_code, _currency_code in PILOT_EQUITIES:
            connector = TwelveDataEquityConnector(
                client,
                symbol=symbol,
                exchange=exchange_code,
                api_key=settings.twelve_data_api_key.get_secret_value(),
            )
            # A failed fetch still waits out the throttle below: it may have
            # counted against the per-minute limit all the same.
            payload: AcquiredPayload | None
            try:
                payload = await connector.acquire()
            except httpx.HTTPError as exc:
                report.problem(f"{symbol} live fetch failed ({fetch_error(exc)}).")
                payload = None

            if payload is not None:
                candidates_or_quarantine = validate_and_parse(connector, payload)
                if isinstance(candidates_or_quarantine, Quarantined):
                    report.problem(f"{symbol} quarantined ({candidates_or_quarantine.reasons}).")
                else:
                    artifact = await _seed_source_artifact(
                        session,
                        source_code="twelve-data",
                        source_name="Twelve Data (dev)",
                        dataset_code="eod-price",
                        dataset_name="Equity EOD Price",
                        media_type="application/json",
                        raw_bytes=payload.raw_bytes,
                        source_modified_at=payload.source_modified_at,
                    )
                    ingested = 0
                    for candidate in candidates_or_quarantine:
                        if not isinstance(candidate, EquityEodPriceCandidate):
                            continue
                        result = await ingest_equity_eod_price_candidate(
                            session,
                            candidate=candidate,
                            source_artifact_id=artifact.id,
                            source_code="twelve-data",
                            dataset_code="eod-price",
                            rights_profile_id=rights_id,
                            fetched_at=payload.fetched_at,
                        )
                        if isinstance(result, EquityIngestSkipped):
                            report.skipped += 1
                            print(f"  {symbol} {candidate.trade_date}: skipped ({result.reason}).")
                        else:
                            ingested += 1
                    await session.commit()
                    report.ingested += ingested
                    print(f"Twelve Data {symbol}: ingested {ingested} day(s).")

            if symbol != PILOT_EQUITIES[-1][1]:
                await asyncio.sleep(_TWELVE_DATA_THROTTLE_SECONDS)
    return report


async def ingest_treasury_curve_pilot(
    session: AsyncSession, recent_dates: int = 1
) -> SourceRunReport:
    """Ingests the latest `recent_dates` published dates' points (just the
    latest by default, the dev script's "one acquisition, pick the latest
    day" pattern) - never every day in the feed, which would mean
    re-walking the whole year's history on every run.
    """
    report = SourceRunReport(source="US Treasury curve")
    rights_id = await _rights_profile_id(session, US_TREASURY_YIELD_CURVE_RIGHTS_PROFILE_CODE)
    async with httpx.AsyncClient() as client:
        connector = TreasuryYieldCurveConnector(client)
        try:
            payload = await connector.acquire()
        except httpx.HTTPError as exc:
            report.problem(f"live fetch failed ({fetch_error(exc)}).")
            return report

        candidates_or_quarantine = validate_and_parse(connector, payload)
        if isinstance(candidates_or_quarantine, Quarantined):
            report.problem(f"quarantined ({candidates_or_quarantine.reasons}).")
            return report

        points = [
            c for c in candidates_or_quarantine if isinstance(c, TreasuryCurvePointCandidate)
        ]
        if not points:
            # The feed is per calendar year, so it is legitimately empty in
            # the first business days of January. Not a problem on its own:
            # if it persists, the worker's freshness check alerts.
            print("US Treasury curve: no points in the feed yet.")
            return report
        wanted_dates = most_recent_dates((p.curve_date for p in points), recent_dates)
        wanted_points = [p for p in points if p.curve_date in wanted_dates]

        artifact = await _seed_source_artifact(
            session,
            source_code="treasury",
            source_name="US Department of the Treasury (dev)",
            dataset_code="par-yield-curve",
            dataset_name="US Treasury Par Yield Curve",
            media_type="text/xml",
            raw_bytes=payload.raw_bytes,
            source_modified_at=payload.source_modified_at,
        )
        for point in wanted_points:
            result = await ingest_treasury_curve_point_candidate(
                session,
                candidate=point,
                source_artifact_id=artifact.id,
                source_code="treasury",
                dataset_code="par-yield-curve",
                rights_profile_id=rights_id,
                fetched_at=payload.fetched_at,
            )
            if isinstance(result, TreasuryCurveIngestSkipped):
                report.skipped += 1
                print(f"  {point.curve_date} {point.tenor_label}: skipped ({result.reason}).")
            else:
                report.ingested += 1
        await session.commit()
        print(
            f"US Treasury curve: ingested {report.ingested} point(s) for "
            f"{', '.join(d.isoformat() for d in sorted(wanted_dates))}."
        )
    return report


#: FedInvest lists a date before its end-of-day column is filled: early on
#: 2026-12-09 UTC, 2026-12-08 was the default date with buy/sell prices but
#: 0.000000 end-of-day for all 465 securities. Step back this many weekdays,
#: at most, to the newest complete file.
FEDINVEST_MAX_LOOKBACK_DAYS = 5


def _previous_weekday(day: dt.date) -> dt.date:
    day -= dt.timedelta(days=1)
    while day.weekday() >= 5:
        day -= dt.timedelta(days=1)
    return day


async def ingest_treasury_prices_live(session: AsyncSession) -> SourceRunReport:
    """US Treasury end-of-day prices from FedInvest, for the newest date that
    has them. Every marketable CUSIP is in the file; only onboarded ones are
    stored, the rest are counted as skipped (not a problem: Talvrin
    onboards Notes, Bonds, TIPS and FRNs, not every Bill)."""
    report = SourceRunReport(source="US Treasury prices (FedInvest)")
    rights_id = await _rights_profile_id(session, TREASURY_FEDINVEST_PRICES_RIGHTS_PROFILE_CODE)
    async with httpx.AsyncClient() as client:
        price_date: dt.date | None = None
        not_ready: list[dt.date] = []
        for _ in range(FEDINVEST_MAX_LOOKBACK_DAYS + 1):
            connector = TreasuryFedInvestConnector(client, price_date=price_date)
            try:
                payload = await connector.acquire()
            except httpx.HTTPError as exc:
                report.problem(f"live fetch failed ({fetch_error(exc)}).")
                return report
            except FedInvestFlowError as exc:
                report.problem(f"the TreasuryDirect page flow changed ({exc}).")
                return report

            candidates_or_quarantine = validate_and_parse(connector, payload)
            if isinstance(candidates_or_quarantine, Quarantined):
                report.problem(f"quarantined ({candidates_or_quarantine.reasons}).")
                return report
            prices = [c for c in candidates_or_quarantine if isinstance(c, TreasuryPriceCandidate)]
            if prices:
                break
            assert connector.price_date is not None  # set by acquire()
            not_ready.append(connector.price_date)
            price_date = _previous_weekday(connector.price_date)
        else:
            report.problem(
                "no end-of-day prices in any file from "
                f"{not_ready[-1]} to {not_ready[0]} - FedInvest's end-of-day column is empty."
            )
            return report
        if not_ready:
            print(
                "US Treasury prices: no end-of-day prices yet for "
                f"{', '.join(d.isoformat() for d in not_ready)}; using {connector.price_date}."
            )

        artifact = await _seed_source_artifact(
            session,
            source_code="fedinvest",
            source_name="US Treasury FedInvest (TreasuryDirect)",
            dataset_code=FEDINVEST_DATASET_CODE,
            dataset_name="FedInvest end-of-day security prices",
            media_type="text/csv",
            raw_bytes=payload.raw_bytes,
            source_modified_at=payload.source_modified_at,
        )
        for price in prices:
            result = await ingest_treasury_price_candidate(
                session,
                candidate=price,
                source_artifact_id=artifact.id,
                source_code="fedinvest",
                dataset_code=FEDINVEST_DATASET_CODE,
                rights_profile_id=rights_id,
                fetched_at=payload.fetched_at,
            )
            if isinstance(result, TreasuryPriceIngestSkipped):
                report.skipped += 1
            else:
                report.ingested += 1
        await session.commit()
        print(
            f"US Treasury prices: {report.ingested} onboarded security price(s) for "
            f"{connector.price_date}, {report.skipped} not onboarded (skipped)."
        )
    if prices and report.ingested == 0:
        report.problem(
            f"none of {len(prices)} prices matched an onboarded CUSIP - "
            "is onboard_all_treasury_securities run?"
        )
    return report


async def ingest_boe_curve_live(session: AsyncSession, recent_dates: int = 1) -> SourceRunReport:
    """The BoE gilt nominal spot curve, live only. Unlike ingest_dev_data.py's
    own BoE block it never falls back to the captured fixture (in production
    that would hide a broken feed behind months-old data), and it records
    the payload under the stable "boe" Source with its real sha256 rather
    than a new random dev Source each run.
    """
    report = SourceRunReport(source="BoE gilt curve")
    rights_id = await _rights_profile_id(session, BOE_CURVE_RIGHTS_PROFILE_CODE)
    async with httpx.AsyncClient() as client:
        connector = BoEYieldCurveConnector(client)
        try:
            payload = await connector.acquire()
        except httpx.HTTPError as exc:
            report.problem(f"live fetch failed ({fetch_error(exc)}).")
            return report

        # validate_and_parse runs verify_transport/identify_schema first,
        # so a non-zip error page quarantines here instead of mis-parsing.
        candidates_or_quarantine = validate_and_parse(connector, payload)
        if isinstance(candidates_or_quarantine, Quarantined):
            report.problem(f"quarantined ({candidates_or_quarantine.reasons}).")
            return report

        points = [c for c in candidates_or_quarantine if isinstance(c, BoECurvePointCandidate)]
        if not points:
            # The workbook holds the current month only, so it can be empty
            # right after a month rollover. Not a problem on its own: if it
            # persists, the worker's freshness check alerts.
            print("BoE gilt curve: no points in the feed yet.")
            return report
        wanted_dates = most_recent_dates((p.curve_date for p in points), recent_dates)
        wanted_points = [p for p in points if p.curve_date in wanted_dates]

        artifact = await _seed_source_artifact(
            session,
            source_code="boe",
            source_name="Bank of England (dev)",
            dataset_code="gilt-nominal-spot-curve",
            dataset_name="Gilt Nominal Spot Curve",
            media_type="application/x-zip-compressed",
            raw_bytes=payload.raw_bytes,
            source_modified_at=payload.source_modified_at,
        )
        for point in wanted_points:
            result = await ingest_curve_point_candidate(
                session,
                candidate=point,
                source_artifact_id=artifact.id,
                source_code="boe",
                dataset_code="gilt-nominal-spot-curve",
                rights_profile_id=rights_id,
                fetched_at=payload.fetched_at,
            )
            if isinstance(result, CurveIngestSkipped):
                report.skipped += 1
                print(f"  {point.curve_date} {point.tenor_years}Y: skipped ({result.reason}).")
            else:
                report.ingested += 1
        await session.commit()
        print(
            f"BoE gilt curve: ingested {report.ingested} point(s) for "
            f"{', '.join(d.isoformat() for d in sorted(wanted_dates))}."
        )
    return report


async def ingest_all(session: AsyncSession) -> None:
    await ingest_fx_pilot(session)
    await ingest_boe_fx_pilot(session)
    await ingest_macro_pilot(session)
    await ingest_equity_pilot(session)
    await ingest_treasury_curve_pilot(session)
