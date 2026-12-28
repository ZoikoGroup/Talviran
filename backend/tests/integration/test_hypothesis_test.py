"""Plan item 2.4: hypotheses tested against real accepted facts
(calculation/pipeline/hypothesis_test.py).

The facts are the US Treasury's real January 2026 10-year par yields,
ingested from the captured fixture through the real connector and ingest
path: 2 Jan 4.19, 5 Jan 4.17, ... 14 Jan 4.15, 15 Jan 4.17, 16 Jan 4.24,
(19 Jan Martin Luther King Day - no value), 20 Jan 4.30, ...
"""

from __future__ import annotations

import datetime as dt
import json
import uuid
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import Range
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.calculation import correction_recompute
from app.modules.calculation.models import (
    BASIS_HYPOTHESIS_OUTCOME,
    RECOMPUTE_RECOMPUTED,
    STATUS_APPROVED,
    STATUS_DRAFT,
    CalculationInput,
    CalculationResult,
    CalculationSpecification,
)
from app.modules.calculation.pipeline import hypothesis_test as ht
from app.modules.calculation.specs.hypothesis_test_v1 import implementation as spec
from app.modules.evidence import service as evidence_service
from app.modules.market.connectors.dbnomics_macro.mapping import (
    MacroObservationCandidate,
    parse_series_response,
)
from app.modules.market.connectors.twelve_data_equity.mapping import (
    EquityEodPriceCandidate,
    parse_time_series,
)
from app.modules.market.models import AcceptedFact
from app.modules.market.pipeline.correction_propagation import record_correction_and_propagate
from app.modules.market.pipeline.equity_ingest import ingest_equity_eod_price_candidate
from app.modules.market.pipeline.macro_ingest import ingest_macro_observation_candidate
from app.modules.market.pipeline.reconciliation_policy import MACRO_CPI_POLICY
from app.modules.market.pipeline.treasury_curve_ingest import (
    METRIC_US_TREASURY_PAR_YIELD_CURVE,
    ingest_treasury_curve_point_candidate,
    treasury_curve_point_subject_id,
)
from app.modules.reference.models import Instrument, InstrumentAlias, Issuer
from app.modules.research.runs import service as runs
from app.modules.research.runs.planner import plan_question
from app.modules.rights.models import RightsGrant
from tests.integration.test_research_runs import _drive, _messages, _setup, _state
from tests.integration.test_treasury_curve_ingest import (
    _parse_fixture,
    _seed_rights_profile,
    _seed_source_artifact,
)

_TEN_YEAR = ht.Series(ht.SERIES_UST_PAR, "BC_10YEAR")


async def _seed(
    session: AsyncSession, *, spec_status: str = STATUS_APPROVED, display: bool = True
) -> None:
    """January 2026's 10-year par yields, as the real pipeline stores them."""
    profile_id = await _seed_rights_profile(session)
    if display:
        session.add(
            RightsGrant(rights_profile_id=profile_id, action="display", permission_state="ALLOW")
        )
    artifact = await _seed_source_artifact(session)
    for point in _parse_fixture():
        if point.tenor_field == "BC_10YEAR" and point.curve_date.month == 1:
            await ingest_treasury_curve_point_candidate(
                session, candidate=point, source_artifact_id=artifact.id,
                source_code="treasury", dataset_code="par-yield-curve",
                rights_profile_id=profile_id, fetched_at=dt.datetime.now(dt.UTC),
            )
    session.add(
        CalculationSpecification(
            code=ht.SPEC_CODE, version="1", status=spec_status, description="t"
        )
    )
    await session.flush()


def _ask(
    condition: str, start: int, end: int, threshold: str | None = None
) -> ht.HypothesisRequest:
    return ht.HypothesisRequest(
        series=_TEN_YEAR, condition=condition,
        start=dt.date(2026, 1, start), end=dt.date(2026, 1, end),
        threshold=Decimal(threshold) if threshold is not None else None,
    )


async def _run(session: AsyncSession, request: ht.HypothesisRequest) -> CalculationResult:
    outcome = await ht.run_hypothesis_test(session, request)
    assert isinstance(outcome, ht.HypothesisComputed), outcome
    result = await session.get(CalculationResult, outcome.calculation_result_id)
    assert result is not None
    return result


async def test_a_supported_hypothesis_records_its_evidence(db_session: AsyncSession) -> None:
    await _seed(db_session)
    result = await _run(db_session, _ask(spec.RISES_EVERY_PERIOD, 14, 16))
    assert (result.metric_id, result.basis) == (ht.METRIC_HYPOTHESIS_TEST, BASIS_HYPOTHESIS_OUTCOME)
    assert result.value["outcome"] == spec.SUPPORTED
    assert result.value["net_change"] == "0.09"
    assert [f["values"] for f in result.value["supporting"]] == [
        ["4.15", "4.17"], ["4.17", "4.24"]
    ]
    assert result.value["series_label"] == "US Treasury 10-year par yield"
    inputs = (
        await db_session.execute(
            select(CalculationInput).where(CalculationInput.calculation_result_id == result.id)
        )
    ).scalars().all()
    assert len(inputs) == 3 and {i.role for i in inputs} == {ht.INPUT_ROLE_OBSERVATION}

    again = await ht.run_hypothesis_test(db_session, _ask(spec.RISES_EVERY_PERIOD, 14, 16))
    assert again == ht.HypothesisComputed(result.id, "EXISTING")


async def test_contradicted_and_inconclusive_on_real_data(db_session: AsyncSession) -> None:
    await _seed(db_session)
    contradicted = await _run(db_session, _ask(spec.RISES_EVERY_PERIOD, 2, 9))
    assert contradicted.value["outcome"] == spec.CONTRADICTED
    assert contradicted.value["opposing"][0]["periods"] == ["2026-01-02", "2026-01-05"]

    # 19 January was a US market holiday: no value is held, so "every day"
    # cannot be decided - the date is named, never filled in.
    holiday = await _run(db_session, _ask(spec.RISES_EVERY_PERIOD, 15, 20))
    assert holiday.value["outcome"] == spec.INCONCLUSIVE
    assert holiday.value["missing_periods"] == ["2026-01-19"]
    assert holiday.value["limitations"] == [spec.MISSING_PERIODS]

    # But a level test is contradicted by the days it does have.
    below = await _run(db_session, _ask(spec.ALWAYS_BELOW, 2, 30, threshold="4.25"))
    assert below.value["outcome"] == spec.CONTRADICTED
    assert [f["periods"][0] for f in below.value["opposing"]] == [
        "2026-01-20", "2026-01-21", "2026-01-22", "2026-01-28", "2026-01-30"
    ]
    net = await _run(db_session, _ask(spec.NET_RISE, 2, 30))
    assert (net.value["outcome"], net.value["net_change"]) == (spec.SUPPORTED, "0.07")


async def test_refusals(db_session: AsyncSession) -> None:
    await _seed(db_session, spec_status=STATUS_DRAFT)
    refused = await ht.run_hypothesis_test(db_session, _ask(spec.NET_RISE, 2, 30))
    assert isinstance(refused, ht.HypothesisRefused) and refused.reason_code == "METHOD_UNAPPROVED"

    approved = (
        await db_session.execute(
            select(CalculationSpecification).where(CalculationSpecification.code == ht.SPEC_CODE)
        )
    ).scalar_one()
    approved.status = STATUS_APPROVED
    await db_session.flush()
    for request, code in [
        (ht.HypothesisRequest(ht.Series(ht.SERIES_UST_PAR, "BC_11YEAR"), spec.NET_RISE,
                              dt.date(2026, 1, 2), dt.date(2026, 1, 30)), ht.UNKNOWN_SERIES),
        (ht.HypothesisRequest(ht.Series(ht.SERIES_FX, "GBP/INR"), spec.NET_RISE,
                              dt.date(2026, 1, 2), dt.date(2026, 1, 30)), ht.UNKNOWN_SERIES),
        (_ask(spec.NET_RISE, 30, 2), ht.INVALID_RANGE),
        (ht.HypothesisRequest(_TEN_YEAR, spec.NET_RISE, dt.date(2025, 1, 2),
                              dt.date(2025, 1, 30)), ht.NO_OBSERVATIONS),
        (_ask(spec.ALWAYS_ABOVE, 2, 30), "THRESHOLD_REQUIRED"),
    ]:
        refused = await ht.run_hypothesis_test(db_session, request)
        assert isinstance(refused, ht.HypothesisRefused), request
        assert refused.reason_code == code
    assert (
        await db_session.execute(
            select(CalculationResult).where(
                CalculationResult.metric_id == ht.METRIC_HYPOTHESIS_TEST
            )
        )
    ).first() is None  # nothing stored


async def test_a_correction_re_tests_the_hypothesis(db_session: AsyncSession) -> None:
    """Item 2.3 meets 2.4: 16 January corrected from 4.24 to 4.16 - below
    15 January's 4.17 - turns 'rose every day 14-16 Jan' from supported
    into contradicted, as a new result; the old one is kept, superseded."""
    await _seed(db_session)
    original = await _run(db_session, _ask(spec.RISES_EVERY_PERIOD, 14, 16))
    assert original.value["outcome"] == spec.SUPPORTED

    old = (
        await db_session.execute(
            select(AcceptedFact).where(
                AcceptedFact.subject_id == treasury_curve_point_subject_id("BC_10YEAR"),
                AcceptedFact.metric_id == METRIC_US_TREASURY_PAR_YIELD_CURVE,
                AcceptedFact.status == "ACTIVE",
                func.lower(AcceptedFact.valid_range)
                == dt.datetime(2026, 1, 16, tzinfo=dt.UTC),
            )
        )
    ).scalar_one()
    now = dt.datetime.now(dt.UTC)
    assert old.knowledge_range.lower is not None
    old.knowledge_range = Range(lower=old.knowledge_range.lower, upper=now, bounds="[)")
    old.status = "SUPERSEDED"
    await db_session.flush()
    new = AcceptedFact(
        subject_type=old.subject_type, subject_id=old.subject_id, metric_id=old.metric_id,
        valid_range=old.valid_range, knowledge_range=Range(lower=now, upper=None, bounds="[)"),
        value={**old.value, "par_yield_pct": "4.16"}, status="ACTIVE",
    )
    db_session.add(new)
    await db_session.flush()
    old.superseded_by_id = new.id
    event = await record_correction_and_propagate(db_session, old_fact=old, new_fact=new)
    assert event.is_material

    [row] = await correction_recompute.recompute_for_correction(
        db_session, correction_event_id=event.id
    )
    assert (row.calculation_result_id, row.outcome) == (original.id, RECOMPUTE_RECOMPUTED)
    retested = await db_session.get(CalculationResult, row.new_calculation_result_id)
    assert retested is not None
    assert retested.value["outcome"] == spec.CONTRADICTED
    assert retested.value["opposing"][0]["values"] == ["4.17", "4.16"]
    await db_session.refresh(original)
    assert (original.status, original.superseded_by_id) == ("SUPERSEDED", retested.id)
    assert original.value["outcome"] == spec.SUPPORTED  # what was said is kept


async def _chat(ctx: Any, question: str) -> evidence_service.ResearchAnswer:
    answer = await evidence_service.assemble_research_answer(
        ctx.session, query_text=question, principal_id=ctx.principal_id,
        account_id=ctx.account_id,
    )
    await ctx.session.commit()
    await ctx.rls()
    return answer


async def test_the_chat_tests_a_stated_hypothesis(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient
) -> None:
    ctx = await _setup(db_session, supabase_http)
    await _seed(db_session)
    await ctx.rls()
    answer = await _chat(
        ctx,
        "Did the US 10-year Treasury yield rise every day from 14 January to 16 January 2026?",
    )
    assert answer.text.startswith(
        "Supported, for the stated conditions. All 2 checks agree with it; over the whole "
        "range it moved 0.09 percentage points."
    ), answer.text
    assert "not an investment view" in answer.text
    assert answer.facts is not None
    rows = dict(answer.facts.rows)
    assert rows["Your hypothesis"] == (
        "The US Treasury 10-year par yield rose every day from 14 Jan 2026 to 16 Jan 2026."
    )
    assert rows["Evidence for"] == "2"
    assert [v for k, v in answer.facts.rows if k == "For"] == [
        "2026-01-14 4.15% → 2026-01-15 4.17%",
        "2026-01-15 4.17% → 2026-01-16 4.24%",
    ]
    assert rows["Evidence against"] == "0"
    assert "Against" not in rows
    assert answer.evidence_bundle_id is not None
    # Never reworded by a model: one rewrite turned INCONCLUSIVE into "No"
    # (2026-12-25 E2E, D1).
    assert evidence_service.is_scenario_or_hypothesis_answer(answer)

    holiday = await _chat(
        ctx,
        "Did the US 10-year Treasury yield rise every day from 15 January to 20 January 2026?",
    )
    assert holiday.text.startswith("Inconclusive. Talvrin holds no value for 2026-01-19")
    assert holiday.facts is not None and dict(holiday.facts.rows)["No value held"] == "2026-01-19"

    against = await _chat(
        ctx,
        "Did the US 10-year Treasury yield rise every day from 2 January to 30 January 2026?",
    )
    assert against.text.startswith("Contradicted, for the stated conditions. "), against.text
    assert "an overall move is not a move on every day" in against.text
    # AT04: the contradiction is shown, not just named - each opposing day
    # is listed with both values, and each one is a day the yield did not rise.
    assert against.facts is not None
    against_rows = [v for k, v in against.facts.rows if k == "Against"]
    assert against_rows
    assert dict(against.facts.rows)["Evidence against"] == str(len(against_rows))
    for row in against_rows:
        before, after = (part.split()[1].rstrip("%") for part in row.split(" → "))
        assert Decimal(after) <= Decimal(before), row
    assert against_rows[0].startswith("2026-01-02 "), against_rows

    causal = await _chat(
        ctx,
        "Did the US 10-year Treasury yield rise because of the jobs report, from 14 January "
        "to 16 January 2026?",
    )
    assert causal.text.startswith("Inconclusive. Talvrin has no approved method for testing "
                                  "a cause."), causal.text


async def test_the_chat_shows_nothing_a_source_may_not_display(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient
) -> None:
    ctx = await _setup(db_session, supabase_http)
    await _seed(db_session, display=False)
    await ctx.rls()
    answer = await _chat(
        ctx,
        "Did the US 10-year Treasury yield rise every day from 14 January to 16 January 2026?",
    )
    assert answer.facts is None and answer.evidence_bundle_id is None
    assert answer.text == (
        "Your hypothesis about the US Treasury 10-year par yield cannot be shown: a source "
        "behind its values does not allow them to be displayed."
    )


async def test_the_chat_says_when_the_method_is_not_approved(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient
) -> None:
    ctx = await _setup(db_session, supabase_http)
    await _seed(db_session, spec_status=STATUS_DRAFT)
    await ctx.rls()
    answer = await _chat(
        ctx,
        "Did the US 10-year Treasury yield rise every day from 14 January to 16 January 2026?",
    )
    assert answer.text.startswith("Hypothesis tests are not available yet")


async def test_a_research_run_tests_the_hypothesis_part_as_a_typed_step(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient
) -> None:
    """Two parts: a hypothesis (planned as evaluate_hypothesis) and a
    question Talvrin does not answer from data. The run publishes both, and
    the hypothesis part reads exactly as the chat's answer does."""
    ctx = await _setup(db_session, supabase_http)
    await _seed(db_session)
    await ctx.rls()
    question = (
        "Did the US 10-year Treasury yield rise every day from 14 January to 16 January "
        "2026? Did the US 10-year Treasury yield fall from 2 January to 30 January 2026?"
    )
    plan = plan_question(question)
    assert [s.operator_id for s in plan] == [
        "evaluate_hypothesis", "evaluate_hypothesis", "validate_publication"
    ]
    run = await runs.create_run(
        ctx.session, account_id=ctx.account_id, principal_id=ctx.principal_id,
        conversation_id=ctx.conversation_id, question=question, dek=ctx.dek,
        idempotency_key=f"k-{uuid.uuid4()}", plan=plan,
    )
    await ctx.session.commit()
    await ctx.rls()
    await _drive(ctx, run.id)
    run, tasks = await _state(ctx, run.id)
    assert run.state == runs.PUBLISHED, {k: t.reason_code for k, t in tasks.items()}
    texts = [m.content for m in await _messages(ctx)]
    # Each part is stored under its "Part n of 2" heading.
    assert "\n\nSupported, for the stated conditions." in texts[1], texts[1]
    # 4.19 on 2 Jan, 4.26 on 30 Jan: it rose, so "fell" is contradicted.
    assert "\n\nContradicted, for the stated conditions." in texts[2], texts[2]


async def _seed_apple(session: AsyncSession) -> None:
    """Apple's real closes from the captured Twelve Data fixture (16 Sep
    2026 332.41, 17 Sep 2026 337), through the real equity ingest path."""
    issuer = Issuer(name="Apple Inc.", country_code="US", status="ACTIVE")
    session.add(issuer)
    await session.flush()
    instrument = Instrument(
        issuer_id=issuer.id, instrument_type="EQUITY_COMMON", name="Apple Inc.",
        currency_code="USD", status="ACTIVE",
    )
    session.add(instrument)
    await session.flush()
    session.add(
        InstrumentAlias(instrument_id=instrument.id, alias_type="TICKER", alias_value="NASDAQ:AAPL")
    )
    profile_id = await _seed_rights_profile(session)
    session.add(
        RightsGrant(rights_profile_id=profile_id, action="display", permission_state="ALLOW")
    )
    artifact = await _seed_source_artifact(session)
    payload = json.loads(
        (Path(__file__).parent.parent / "fixtures" / "twelvedata_aapl_demo.json").read_text()
    )
    for candidate in parse_time_series(payload, symbol="AAPL", exchange="NASDAQ"):
        assert isinstance(candidate, EquityEodPriceCandidate)
        await ingest_equity_eod_price_candidate(
            session, candidate=candidate, source_artifact_id=artifact.id,
            source_code="twelve-data", dataset_code="eod-price",
            rights_profile_id=profile_id, fetched_at=dt.datetime.now(dt.UTC),
        )
    session.add(
        CalculationSpecification(
            code=ht.SPEC_CODE, version="1", status=STATUS_APPROVED, description="t"
        )
    )
    await session.flush()


async def test_a_share_price_hypothesis_on_real_closes(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient
) -> None:
    ctx = await _setup(db_session, supabase_http)
    await _seed_apple(db_session)
    await ctx.rls()

    rose = await _chat(
        ctx, "Did Apple shares rise every day from 16 September to 17 September 2026?"
    )
    assert rose.text.startswith(
        "Supported, for the stated conditions. All 1 checks agree with it; over the whole "
        "range it moved 4.59 USD."
    ), rose.text
    assert rose.facts is not None
    assert rose.facts.title == "Hypothesis test - Apple Inc. (NASDAQ:AAPL) closing price"
    rows = dict(rose.facts.rows)
    assert rows["Your hypothesis"] == (
        "The Apple Inc. (NASDAQ:AAPL) closing price rose every day from 16 Sep 2026 to "
        "17 Sep 2026."
    )
    assert ("For", "2026-09-16 332.41 USD → 2026-09-17 337.00 USD") in rose.facts.rows

    above = await _chat(
        ctx, "Did AAPL stay above 335 from 16 September to 17 September 2026?"
    )
    assert above.text.startswith("Contradicted, for the stated conditions. "), above.text
    assert above.facts is not None
    assert ("Against", "2026-09-16: 332.41 USD") in above.facts.rows

    # A name Talvrin holds no listing for is not tested - it falls through.
    other = await _chat(
        ctx, "Did Zzyzx Corp shares rise every day from 16 September to 17 September 2026?"
    )
    assert other.facts is None or not other.facts.title.startswith("Hypothesis test")


async def _seed_uk_cpi(
    session: AsyncSession, *, periods: set[str] | None = None, with_spec: bool = True,
    profile_id: uuid.UUID | None = None,
) -> uuid.UUID:
    """ONS's real monthly UK CPI 12-month rate from the captured DBnomics
    fixture (Aug 2026 3.1, Sep 3.5, Oct 3.6), through the real macro ingest;
    only the given periods when named. Returns the rights profile."""
    if profile_id is None:
        profile_id = await _seed_rights_profile(session)
        session.add(
            RightsGrant(rights_profile_id=profile_id, action="display", permission_state="ALLOW")
        )
    artifact = await _seed_source_artifact(session)
    payload = json.loads(
        (Path(__file__).parent.parent / "fixtures" / "dbnomics_uk_cpi_monthly.json").read_text()
    )
    for candidate in parse_series_response(payload):
        if isinstance(candidate, MacroObservationCandidate) and (
            periods is None or candidate.period in periods
        ):
            await ingest_macro_observation_candidate(
                session, candidate=candidate, metric_id="MACRO_CPI", policy=MACRO_CPI_POLICY,
                source_artifact_id=artifact.id, source_code="dbnomics", dataset_code="MM23",
                rights_profile_id=profile_id, fetched_at=dt.datetime.now(dt.UTC),
            )
    if with_spec:
        session.add(
            CalculationSpecification(
                code=ht.SPEC_CODE, version="1", status=STATUS_APPROVED, description="t"
            )
        )
    await session.flush()
    return profile_id


async def test_uk_inflation_is_tested_month_by_month_on_real_data(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient
) -> None:
    ctx = await _setup(db_session, supabase_http)
    await _seed_uk_cpi(db_session)
    await ctx.rls()

    rose = await _chat(ctx, "Did UK inflation rise every month from August to October 2026?")
    assert rose.text.startswith(
        "Supported, for the stated conditions. All 2 checks agree with it; over the whole "
        "range it moved 0.5 percentage points."
    ), rose.text
    assert rose.facts is not None
    rows = dict(rose.facts.rows)
    assert rows["Dates"] == "2026-08 to 2026-10: 3 months, 3 values held"
    assert [v for k, v in rose.facts.rows if k == "For"] == [
        "2026-08 3.1% → 2026-09 3.5%", "2026-09 3.5% → 2026-10 3.6%"
    ]

    below = await _chat(
        ctx, "Did UK CPI inflation stay below 3.5% from August 2026 to October 2026?"
    )
    assert below.text.startswith("Contradicted, for the stated conditions. "), below.text
    assert below.facts is not None
    assert [v for k, v in below.facts.rows if k == "Against"] == [
        "2026-09: 3.5%", "2026-10: 3.6%"
    ]

    # November is not published in the capture: named, never filled in.
    later = await _chat(ctx, "Did UK inflation rise every month from September to November 2026?")
    assert later.text.startswith("Inconclusive. Talvrin holds no value for 2026-11 "), later.text
    assert "not yet published, or a gap" in later.text
