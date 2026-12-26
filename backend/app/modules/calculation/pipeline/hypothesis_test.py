"""Tests a user's hypothesis about a real series under hypothesis_test_v1
(plan item 2.4, TAL-GAP-002 §6 INT-03.1).

The pipeline's job is the evidence plan: which series, which periods, and
which accepted facts - then the approved spec decides. Periods are every
weekday from the start date to the end date plus any other date the
series has a value for (FX sources publish some weekend dates). A weekday
with no value held is reported as missing - a holiday and a gap in
Talvrin's data look the same, and the result says which dates they were
rather than guessing. Facts are the ones Talvrin holds now (ACTIVE).

The outcome is stored once as a calculation_result (metric
HYPOTHESIS_TEST, basis HYPOTHESIS_OUTCOME): never an accepted fact and
never a rating. Every fact it read is a CalculationInput, so a correction
to any of them reaches the result through the dependency graph and
calculation/correction_recompute.py re-tests it (item 2.3).

Rights are checked where the result is shown (evidence/service.py), per
fact and fail-closed, against the evidence bundle the answer cites.

A monthly series (ONS's UK CPI 12-month rate) has one period per calendar
month ("2026-10"), every month from the start date's to the end date's; a
month with no value held (not yet published, or a gap) is named missing.

An equity is named by its exact exchange ticker alias ("NASDAQ:AAPL"),
the same TICKER alias ingestion resolves by - never a company-name match
here; the chat resolves a name to one listing first, or asks which one.
"""

from __future__ import annotations

import datetime as dt
import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.calculation.models import (
    BASIS_HYPOTHESIS_OUTCOME,
    CalculationInput,
    CalculationResult,
    CalculationSupersession,
)
from app.modules.calculation.pipeline.yield_shock_scenario import ScenarioRefused, approved_spec
from app.modules.calculation.specs.hypothesis_test_v1 import implementation as spec_impl
from app.modules.market.models import AcceptedFact
from app.modules.market.pipeline.curve_ingest import (
    METRIC_UK_GILT_NOMINAL_SPOT_CURVE,
    SUBJECT_TYPE_YIELD_CURVE_POINT,
    curve_point_subject_id,
)
from app.modules.market.pipeline.equity_ingest import (
    ALIAS_TYPE_TICKER,
    METRIC_EQUITY_EOD_PRICE,
    SUBJECT_TYPE_INSTRUMENT,
)
from app.modules.market.pipeline.fx_ingest import (
    METRIC_FX_SPOT_RATE,
    SUBJECT_TYPE_FX_PAIR,
    fx_pair_subject_id,
)
from app.modules.market.pipeline.macro_ingest import (
    SUBJECT_TYPE_MACRO_SERIES,
    macro_series_subject_id,
)
from app.modules.market.pipeline.treasury_curve_ingest import (
    METRIC_US_TREASURY_PAR_YIELD_CURVE,
    SUBJECT_TYPE_TREASURY_CURVE_POINT,
    treasury_curve_point_subject_id,
)
from app.modules.reference.models import Instrument, InstrumentAlias

SPEC_CODE = "hypothesis_test_v1"
METRIC_HYPOTHESIS_TEST = "HYPOTHESIS_TEST"
INPUT_ROLE_OBSERVATION = "OBSERVATION"

UNKNOWN_SERIES = "UNKNOWN_SERIES"
INVALID_RANGE = "INVALID_RANGE"
NO_OBSERVATIONS = "NO_OBSERVATIONS"

#: A test covers at most this many periods (about a year and a half of
#: weekdays) - beyond that the evidence table stops being readable.
MAX_PERIODS = 400

SERIES_GILT_SPOT = "GILT_SPOT"
SERIES_UST_PAR = "UST_PAR"
SERIES_FX = "FX"
SERIES_EQUITY = "EQUITY"
SERIES_MACRO_MONTHLY = "MACRO_MONTHLY"

#: Monthly macro series Talvrin may test: key -> (provider, dataset,
#: series, metric, label). Only ONS's UK CPI rate is monthly and current;
#: DBnomics' copy of US CPI stopped in January 2025 (CLAUDE.md).
MONTHLY_SERIES = {
    "UK_CPI": (
        "ONS", "MM23", "D7G7.M", "MACRO_CPI", "UK CPI inflation, 12-month rate (ONS)",
    ),
}

#: The Treasury par curve's tenors, as the source names them.
UST_TENORS = {
    "BC_1MONTH": "1-month", "BC_2MONTH": "2-month", "BC_3MONTH": "3-month",
    "BC_4MONTH": "4-month", "BC_6MONTH": "6-month", "BC_1YEAR": "1-year",
    "BC_2YEAR": "2-year", "BC_3YEAR": "3-year", "BC_5YEAR": "5-year",
    "BC_7YEAR": "7-year", "BC_10YEAR": "10-year", "BC_20YEAR": "20-year",
    "BC_30YEAR": "30-year",
}
#: Currencies whose pairs Talvrin may test (UK/US scope).
FX_CURRENCIES = ("GBP", "USD", "EUR")


@dataclass(frozen=True)
class Series:
    kind: str
    #: Gilt: tenor in years ("10"); Treasury: tenor field ("BC_10YEAR");
    #: FX: "GBP/USD"; equity: its ticker alias ("NASDAQ:AAPL").
    key: str


@dataclass(frozen=True)
class _Resolved:
    subject_type: str
    subject_id: uuid.UUID
    metric_id: str
    value_key: str
    label: str
    unit: str
    monthly: bool = False


def resolve_series(series: Series) -> _Resolved | None:
    """The identity of a series that needs no lookup (curves and FX), or
    None. An equity needs one: resolve_series_in."""
    if series.kind == SERIES_GILT_SPOT:
        try:
            tenor = Decimal(series.key)
        except ArithmeticError:
            return None
        if not (Decimal("0.5") <= tenor <= Decimal("40")) or tenor % Decimal("0.5") != 0:
            return None
        return _Resolved(
            SUBJECT_TYPE_YIELD_CURVE_POINT, curve_point_subject_id(tenor),
            METRIC_UK_GILT_NOMINAL_SPOT_CURVE, "spot_rate_pct",
            f"UK gilt {tenor.normalize()}-year nominal spot rate", "%",
        )
    if series.kind == SERIES_UST_PAR:
        label = UST_TENORS.get(series.key)
        if label is None:
            return None
        return _Resolved(
            SUBJECT_TYPE_TREASURY_CURVE_POINT, treasury_curve_point_subject_id(series.key),
            METRIC_US_TREASURY_PAR_YIELD_CURVE, "par_yield_pct",
            f"US Treasury {label} par yield", "%",
        )
    if series.kind == SERIES_MACRO_MONTHLY:
        found = MONTHLY_SERIES.get(series.key)
        if found is None:
            return None
        provider, dataset, code, metric, label = found
        return _Resolved(
            SUBJECT_TYPE_MACRO_SERIES, macro_series_subject_id(provider, dataset, code), metric,
            "value", label, "%", monthly=True,
        )
    if series.kind == SERIES_FX:
        base, _, quote = series.key.partition("/")
        if base == quote or base not in FX_CURRENCIES or quote not in FX_CURRENCIES:
            return None
        return _Resolved(
            SUBJECT_TYPE_FX_PAIR, fx_pair_subject_id(base, quote), METRIC_FX_SPOT_RATE,
            "rate", f"{base}/{quote} spot rate", f"{quote} per {base}",
        )
    return None


async def resolve_series_in(session: AsyncSession, series: Series) -> _Resolved | None:
    """The series' identity, or None if Talvrin has no such series. An
    equity is found by its exact TICKER alias, never by name."""
    if series.kind != SERIES_EQUITY:
        return resolve_series(series)
    row = (
        await session.execute(
            select(Instrument.id, Instrument.name, Instrument.currency_code)
            .join(InstrumentAlias, InstrumentAlias.instrument_id == Instrument.id)
            .where(
                InstrumentAlias.alias_type == ALIAS_TYPE_TICKER,
                InstrumentAlias.alias_value == series.key,
            )
        )
    ).one_or_none()
    if row is None:
        return None
    return _Resolved(
        SUBJECT_TYPE_INSTRUMENT, row.id, METRIC_EQUITY_EOD_PRICE, "close_price",
        f"{row.name} ({series.key}) closing price", row.currency_code,
    )


@dataclass(frozen=True)
class HypothesisRequest:
    series: Series
    condition: str
    start: dt.date
    end: dt.date
    threshold: Decimal | None = None
    analysis_type: str = spec_impl.DESCRIPTIVE


@dataclass(frozen=True)
class HypothesisComputed:
    calculation_result_id: uuid.UUID
    decision: str  # ACCEPTED (new) | EXISTING (the same test was already stored)


@dataclass(frozen=True)
class HypothesisRefused:
    reason_code: str
    detail: str


def _weekdays(start: dt.date, end: dt.date) -> list[dt.date]:
    days, day = [], start
    while day <= end:
        if day.weekday() < 5:
            days.append(day)
        day += dt.timedelta(days=1)
    return days


def _months(start: dt.date, end: dt.date) -> list[dt.date]:
    months, month = [], start.replace(day=1)
    while month <= end:
        months.append(month)
        month = (month + dt.timedelta(days=32)).replace(day=1)
    return months


def _period(day: dt.date, monthly: bool) -> str:
    return day.strftime("%Y-%m") if monthly else day.isoformat()


def _definition(resolved: _Resolved) -> str:
    return f"{resolved.metric_id}|{resolved.subject_id}|{resolved.value_key}"


def request_to_value(request: HypothesisRequest) -> dict[str, Any]:
    return {
        "series": {"kind": request.series.kind, "key": request.series.key},
        "condition": request.condition,
        "start": request.start.isoformat(),
        "end": request.end.isoformat(),
        "threshold": str(request.threshold) if request.threshold is not None else None,
        "analysis_type": request.analysis_type,
    }


def request_from_value(value: dict[str, Any]) -> HypothesisRequest:
    raw = value["request"]
    return HypothesisRequest(
        series=Series(raw["series"]["kind"], raw["series"]["key"]),
        condition=raw["condition"],
        start=dt.date.fromisoformat(raw["start"]),
        end=dt.date.fromisoformat(raw["end"]),
        threshold=Decimal(raw["threshold"]) if raw["threshold"] is not None else None,
        analysis_type=raw["analysis_type"],
    )


async def run_hypothesis_test(
    session: AsyncSession, request: HypothesisRequest
) -> HypothesisComputed | HypothesisRefused:
    """Tests the hypothesis and stores the outcome once. Does not commit."""
    spec = await approved_spec(session, SPEC_CODE)
    if isinstance(spec, ScenarioRefused):
        return HypothesisRefused(spec.reason_code, spec.detail)
    resolved = await resolve_series_in(session, request.series)
    if resolved is None:
        return HypothesisRefused(UNKNOWN_SERIES, f"{request.series.kind} {request.series.key}")
    if request.end < request.start:
        return HypothesisRefused(INVALID_RANGE, "the end date is before the start date")

    first_day = request.start.replace(day=1) if resolved.monthly else request.start
    lower = func.lower(AcceptedFact.valid_range)
    facts = list(
        (
            await session.execute(
                select(AcceptedFact).where(
                    AcceptedFact.subject_id == resolved.subject_id,
                    AcceptedFact.metric_id == resolved.metric_id,
                    AcceptedFact.status == "ACTIVE",
                    lower >= dt.datetime.combine(first_day, dt.time(), dt.UTC),
                    lower < dt.datetime.combine(
                        request.end + dt.timedelta(days=1), dt.time(), dt.UTC
                    ),
                )
            )
        ).scalars()
    )
    by_date: dict[dt.date, AcceptedFact] = {}
    for fact in facts:
        assert fact.valid_range.lower is not None
        by_date.setdefault(fact.valid_range.lower.date(), fact)
    expected = (
        _months(request.start, request.end) if resolved.monthly
        else _weekdays(request.start, request.end)
    )
    periods = sorted(set(expected) | set(by_date))
    if len(periods) > MAX_PERIODS:
        return HypothesisRefused(INVALID_RANGE, f"more than {MAX_PERIODS} periods")
    if not by_date:
        return HypothesisRefused(NO_OBSERVATIONS, f"no {resolved.label} held for these dates")

    definition = _definition(resolved)
    observations = []
    for day, fact in sorted(by_date.items()):
        raw = fact.value.get(resolved.value_key)
        observations.append(
            spec_impl.Observation(
                period=_period(day, resolved.monthly),
                value=Decimal(str(raw)) if raw is not None else None,
                definition=definition,
                ref=str(fact.id),
            )
        )
    proposition = spec_impl.Proposition(
        condition=request.condition,
        periods=tuple(_period(p, resolved.monthly) for p in periods),
        definition=definition,
        analysis_type=request.analysis_type,
        threshold=request.threshold,
    )
    try:
        outcome = spec_impl.evaluate(proposition, observations)
    except spec_impl.HypothesisRejected as exc:
        return HypothesisRefused(exc.code, exc.detail)

    def findings(items: tuple[spec_impl.Finding, ...]) -> list[dict[str, Any]]:
        return [
            {
                "kind": f.kind,
                "periods": list(f.periods),
                "values": [str(v) for v in f.values],
                "fact_ids": list(f.refs),
            }
            for f in items
        ]

    value: dict[str, Any] = {
        "request": request_to_value(request),
        "series_label": resolved.label,
        "unit": resolved.unit,
        "outcome": outcome.outcome,
        "falsification_rule": outcome.falsification_rule,
        "net_change": str(outcome.net_change) if outcome.net_change is not None else None,
        "supporting": findings(outcome.supporting),
        "opposing": findings(outcome.opposing),
        "missing_periods": list(outcome.missing_periods),
        "comparability_breaks": list(outcome.comparability_breaks),
        "limitations": list(outcome.limitations),
        "periods": len(periods),
        "observations": len(observations),
    }

    for existing in (
        await session.execute(
            select(CalculationResult).where(
                CalculationResult.calculation_specification_id == spec.id,
                CalculationResult.subject_id == resolved.subject_id,
                CalculationResult.metric_id == METRIC_HYPOTHESIS_TEST,
                CalculationResult.as_of_date == request.end,
                CalculationResult.status == "ACTIVE",
            )
        )
    ).scalars():
        if existing.value == value:
            return HypothesisComputed(calculation_result_id=existing.id, decision="EXISTING")

    result = CalculationResult(
        calculation_specification_id=spec.id,
        subject_type=resolved.subject_type,
        subject_id=resolved.subject_id,
        metric_id=METRIC_HYPOTHESIS_TEST,
        as_of_date=request.end,
        basis=BASIS_HYPOTHESIS_OUTCOME,
        value=value,
        status="ACTIVE",
    )
    session.add(result)
    await session.flush()
    session.add_all(
        CalculationInput(
            calculation_result_id=result.id, accepted_fact_id=fact.id,
            role=INPUT_ROLE_OBSERVATION,
        )
        for fact in by_date.values()
    )
    await session.flush()
    return HypothesisComputed(calculation_result_id=result.id, decision="ACCEPTED")


async def current_result(session: AsyncSession, result_id: uuid.UUID) -> CalculationResult:
    """The result a stored one stands at now: itself, or the newest result
    that replaced it (a correction's re-test, or retest below)."""
    result = await session.get(CalculationResult, result_id)
    assert result is not None
    seen = {result.id}
    while result.superseded_by_id is not None and result.superseded_by_id not in seen:
        newer = await session.get(CalculationResult, result.superseded_by_id)
        if newer is None:
            break
        seen.add(newer.id)
        result = newer
    return result


async def retest(
    session: AsyncSession, result_id: uuid.UUID
) -> CalculationResult | HypothesisRefused:
    """Re-tests a stored hypothesis over the same dates against the facts
    held now - a value published late for a missing date, or a corrected
    one, changes the evidence. A different outcome or evidence replaces
    the stored result (supersession recorded); the same returns it.
    Does not commit."""
    old = await current_result(session, result_id)
    outcome = await run_hypothesis_test(session, request_from_value(old.value))
    if isinstance(outcome, HypothesisRefused):
        return outcome
    if outcome.calculation_result_id == old.id:
        return old
    old.status = "SUPERSEDED"
    old.superseded_by_id = outcome.calculation_result_id
    session.add(
        CalculationSupersession(
            old_calculation_result_id=old.id,
            new_calculation_result_id=outcome.calculation_result_id,
            reason="re-tested against the facts held now",
        )
    )
    await session.flush()
    new = await session.get(CalculationResult, outcome.calculation_result_id)
    assert new is not None
    return new
