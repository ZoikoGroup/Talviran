"""Plan item 2.1, step 3: the research-run operators beyond retrieve_evidence,
end to end against real Postgres.

- resolve_instrument -> calculate_metric: a later step reads the instrument
  an earlier step found, and answers from the latest approved calculation
  result with an evidence bundle (never computing anything itself);
- an identifier that matches nothing fails the lookup, skips the
  calculation, and the part says why - nothing is guessed;
- compare_series: two benchmark series side by side, with the gap between
  them, every value cited;
- a mixed plan publishes each answering step as its own part.

Plans are supplied directly (create_run's `plan`), the way a model-proposed
plan will be: through the same compiler as the deterministic planner's.
"""

from __future__ import annotations

import datetime as dt
import uuid
from decimal import Decimal
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import Range
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.calculation.models import (
    BASIS_MODEL_IMPLIED,
    CalculationInput,
    CalculationResult,
    CalculationSpecification,
)
from app.modules.calculation.pipeline.gilt_model_risk_metrics_pricing import (
    METRIC_GILT_MODEL_RISK_METRICS,
)
from app.modules.evidence.models import EvidenceMember
from app.modules.market.models import (
    AcceptedFact,
    Dataset,
    FactObservationLink,
    Source,
    SourceArtifact,
    SourceObservation,
)
from app.modules.market.pipeline.curve_ingest import (
    METRIC_UK_GILT_NOMINAL_SPOT_CURVE,
    SUBJECT_TYPE_YIELD_CURVE_POINT,
    curve_point_subject_id,
)
from app.modules.market.pipeline.stages import METRIC_GILT_REFERENCE_TERMS
from app.modules.market.pipeline.treasury_curve_ingest import (
    METRIC_US_TREASURY_PAR_YIELD_CURVE,
    SUBJECT_TYPE_TREASURY_CURVE_POINT,
    treasury_curve_point_subject_id,
)
from app.modules.reference.models import Instrument, InstrumentAlias, Issuer
from app.modules.research.runs import executor
from app.modules.research.runs import operators as ops
from app.modules.research.runs import service as runs
from app.modules.research.runs.plan import STANDARD_LIMITS, PlanStep
from app.modules.rights.models import RightsGrant, RightsProfile
from tests.integration.test_research_runs import Ctx, _drive, _messages, _setup, _state

_ISIN = "GB00TESTRUN1"


async def _allow_display(session: AsyncSession, *codes: str) -> None:
    for code in codes:
        existing = (
            await session.execute(select(RightsProfile).where(RightsProfile.code == code))
        ).scalar_one_or_none()
        if existing is not None:
            continue
        profile = RightsProfile(code=code, status="ACTIVE")
        session.add(profile)
        await session.flush()
        session.add(
            RightsGrant(rights_profile_id=profile.id, action="display", permission_state="ALLOW")
        )
    await session.flush()


async def _sourced(session: AsyncSession, fact: AcceptedFact, rights_code: str) -> None:
    """Gives a seeded fact the lineage the pipeline gives a real one: a
    source observation under `rights_code`. Without it the publication
    check cannot trace the fact's source and withholds it (fail closed)."""
    profile_id = (
        await session.execute(select(RightsProfile.id).where(RightsProfile.code == rights_code))
    ).scalar_one()
    source = Source(code=f"test-{uuid.uuid4().hex[:8]}", name="Test source")
    session.add(source)
    await session.flush()
    dataset = Dataset(source_id=source.id, code="test", name="Test")
    session.add(dataset)
    await session.flush()
    artifact = SourceArtifact(
        dataset_id=dataset.id, sha256=uuid.uuid4().hex + uuid.uuid4().hex,
        storage_ref="test://fixture", media_type="application/json", byte_length=1,
        retrieved_at=dt.datetime.now(dt.UTC),
    )
    session.add(artifact)
    await session.flush()
    observation = SourceObservation(
        source_artifact_id=artifact.id, rights_profile_id=profile_id,
        subject_type=fact.subject_type, subject_id=fact.subject_id, metric_id=fact.metric_id,
        semantic_observation_key=uuid.uuid4().hex, raw_value=fact.value,
        valid_from=dt.date(2026, 1, 1), observed_at=dt.datetime.now(dt.UTC),
    )
    session.add(observation)
    await session.flush()
    session.add(
        FactObservationLink(
            accepted_fact_id=fact.id, source_observation_id=observation.id, role="PRIMARY"
        )
    )
    await session.flush()


async def _gilt_with_model_risk(session: AsyncSession) -> uuid.UUID:
    issuer = Issuer(name=f"HM Treasury {uuid.uuid4().hex[:6]}", country_code="GB")
    session.add(issuer)
    await session.flush()
    gilt = Instrument(
        issuer_id=issuer.id, instrument_type="FI_SOVEREIGN",
        name="4 1/4% Treasury Stock 2036 (run test)", currency_code="GBP",
    )
    session.add(gilt)
    await session.flush()
    session.add(InstrumentAlias(instrument_id=gilt.id, alias_type="ISIN", alias_value=_ISIN))
    spec = CalculationSpecification(
        code=f"gilt_model_risk_metrics_v1.test.{uuid.uuid4().hex[:8]}", version="1",
        status="APPROVED", description="t",
    )
    session.add(spec)
    await session.flush()
    terms = AcceptedFact(
        subject_type="INSTRUMENT", subject_id=gilt.id, metric_id=METRIC_GILT_REFERENCE_TERMS,
        valid_range=Range(lower=dt.datetime(2003, 2, 27, tzinfo=dt.UTC), upper=None, bounds="[)"),
        knowledge_range=Range(lower=dt.datetime.now(dt.UTC), upper=None, bounds="[)"),
        value={"instrument_name": gilt.name, "coupon_rate": "4.25",
               "redemption_date": "2036-03-07"},
        status="ACTIVE",
    )
    session.add(terms)
    await session.flush()
    await _sourced(session, terms, "uk-dmo.gilts")
    result = CalculationResult(
            calculation_specification_id=spec.id,
            subject_type="INSTRUMENT",
            subject_id=gilt.id,
            metric_id=METRIC_GILT_MODEL_RISK_METRICS,
            as_of_date=dt.date(2026, 12, 16),
            basis=BASIS_MODEL_IMPLIED,
            value={
                "is_model_estimate": True,
                "outputs": {
                    "yield_pct": "4.859000", "modified_duration": "7.410000",
                    "macaulay_duration": "7.590000", "dv01": "0.07170000",
                    "convexity": "65.9500",
                },
            },
            status="ACTIVE",
        )
    session.add(result)
    await session.flush()
    session.add(
        CalculationInput(
            calculation_result_id=result.id, accepted_fact_id=terms.id, role="REFERENCE_TERMS"
        )
    )
    await session.flush()
    return gilt.id


def _day(d: dt.date) -> Range[dt.datetime]:
    start = dt.datetime.combine(d, dt.time.min, tzinfo=dt.UTC)
    return Range(lower=start, upper=start + dt.timedelta(days=1), bounds="[)")


async def _curves(session: AsyncSession, today: dt.date) -> None:
    """UK 10Y and US 10Y on two days inside a 30-day window."""
    added: list[tuple[AcceptedFact, str]] = []
    for offset, uk, us in ((20, "4.80", "4.30"), (1, "4.97", "4.12")):
        day = today - dt.timedelta(days=offset)
        known = Range(
            lower=dt.datetime.combine(day, dt.time(18), tzinfo=dt.UTC), upper=None, bounds="[)"
        )
        added.append((
            AcceptedFact(
                subject_type=SUBJECT_TYPE_YIELD_CURVE_POINT,
                subject_id=curve_point_subject_id(Decimal("10")),
                metric_id=METRIC_UK_GILT_NOMINAL_SPOT_CURVE,
                valid_range=_day(day), knowledge_range=known,
                value={"tenor_years": "10", "spot_rate_pct": uk}, status="ACTIVE",
            ),
            "boe.yield-curve",
        ))
        added.append((
            AcceptedFact(
                subject_type=SUBJECT_TYPE_TREASURY_CURVE_POINT,
                subject_id=treasury_curve_point_subject_id("BC_10YEAR"),
                metric_id=METRIC_US_TREASURY_PAR_YIELD_CURVE,
                valid_range=_day(day), knowledge_range=known,
                value={"tenor": "BC_10YEAR", "par_yield_pct": us}, status="ACTIVE",
            ),
            "treasury.yield-curve",
        ))
    for fact, _ in added:
        session.add(fact)
    await session.flush()
    for fact, code in added:
        await _sourced(session, fact, code)


async def _run(ctx: Ctx, question: str, plan: list[PlanStep]) -> runs.ResearchRun:
    run = await runs.create_run(
        ctx.session, account_id=ctx.account_id, principal_id=ctx.principal_id,
        conversation_id=ctx.conversation_id, question=question, dek=ctx.dek,
        idempotency_key=f"k-{uuid.uuid4()}", limits=STANDARD_LIMITS, plan=plan,
    )
    await ctx.session.commit()
    await ctx.rls()
    return run


def _lookup(key: str, identifier: str) -> PlanStep:
    return PlanStep(key, ops.RESOLVE_INSTRUMENT, 1, {"identifier": identifier})


def _measure(key: str, lookup: str, measure: str, question: str) -> PlanStep:
    return PlanStep(
        key, ops.CALCULATE_METRIC, 1,
        {"question": question, "instrument": lookup, "measure": measure},
        depends_on=(lookup,),
    )


def _compare(key: str, question: str) -> PlanStep:
    return PlanStep(
        key, ops.COMPARE_SERIES, 1,
        {"question": question, "left": "UK 10Y Gilt", "right": "US 10Y Treasury", "days": "30"},
    )


def _validate(*deps: str) -> PlanStep:
    return PlanStep(
        "validate", ops.VALIDATE_PUBLICATION, 1, {}, depends_on=deps, dependencies_optional=True
    )


async def test_a_calculation_step_reads_the_instrument_an_earlier_step_found(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient
) -> None:
    ctx = await _setup(db_session, supabase_http)
    await _allow_display(db_session, "boe.yield-curve", "uk-dmo.gilts")
    gilt_id = await _gilt_with_model_risk(db_session)
    await db_session.commit()
    await ctx.rls()

    question = f"What is the DV01 of {_ISIN}?"
    run = await _run(
        ctx, question,
        [_lookup("find", _ISIN), _measure("dv01", "find", "dv01", question), _validate("dv01")],
    )
    await _drive(ctx, run.id)
    run, tasks = await _state(ctx, run.id)

    assert run.state == runs.PUBLISHED
    found = tasks["find"].output(dek=ctx.dek, conversation_id=ctx.conversation_id)
    assert found is not None and found["instrument_id"] == str(gilt_id)
    assert found["matched_on"] == f"ISIN {_ISIN}"
    result = run.result(dek=ctx.dek)
    assert result is not None
    assert [p["step"] for p in result["parts"]] == ["dv01"]  # the lookup is not a part
    part = result["parts"][0]
    assert part["outcome"] == ops.PART_ANSWERED
    answer = part["answer"]
    assert "DV01 (model estimate) £0.0717 per £100 nominal, as of 2026-12-16." in answer["text"]
    assert dict(map(tuple, answer["facts"]["rows"]))["DV01 (model estimate)"] == (
        "£0.0717 per £100 nominal"
    )
    assert "model estimate" in answer["citations"][0]["label"].lower()

    members = (
        await db_session.execute(
            select(EvidenceMember).where(
                EvidenceMember.evidence_bundle_id == uuid.UUID(answer["evidence_bundle_id"])
            )
        )
    ).scalars().all()
    assert [m.kind for m in members] == ["CALCULATION"]
    await db_session.commit()
    await ctx.rls()

    messages = await _messages(ctx)
    assert [m.role for m in messages] == ["USER", "ASSISTANT"]
    assert messages[1].content.startswith(f"{answer['text']}")


async def test_an_unknown_identifier_is_never_guessed(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient
) -> None:
    ctx = await _setup(db_session, supabase_http)
    await _allow_display(db_session, "boe.yield-curve", "uk-dmo.gilts")
    await _gilt_with_model_risk(db_session)
    await db_session.commit()
    await ctx.rls()

    question = "What is the DV01 of GB00NOSUCH01?"
    run = await _run(
        ctx, question,
        [_lookup("find", "GB00NOSUCH01"), _measure("dv01", "find", "dv01", question),
         _validate("dv01")],
    )
    await _drive(ctx, run.id)
    run, tasks = await _state(ctx, run.id)

    assert tasks["find"].state == runs.TASK_FAILED
    assert tasks["find"].reason_code == ops.INSTRUMENT_NOT_FOUND
    assert tasks["find"].attempts == 1  # not found is not worth retrying
    assert tasks["dv01"].state == runs.TASK_BLOCKED
    assert run.state == runs.FAILED
    assert run.reason_code == executor.NO_VALID_RESULT

    messages = await _messages(ctx)
    assert messages[1].content == (
        "Not answered: the instrument it names was not found in Talvrin's coverage. "
        "Ask this part again on its own to retry it."
    )


async def test_two_series_are_compared_with_every_value_cited(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient
) -> None:
    ctx = await _setup(db_session, supabase_http)
    await _allow_display(db_session, "boe.yield-curve", "treasury.yield-curve")
    await _curves(db_session, dt.datetime.now(dt.UTC).date())
    await db_session.commit()
    await ctx.rls()

    question = "How do the UK and US 10-year yields compare over the last month?"
    run = await _run(ctx, question, [_compare("cmp", question), _validate("cmp")])
    await _drive(ctx, run.id)
    run, _ = await _state(ctx, run.id)

    assert run.state == runs.PUBLISHED
    result = run.result(dek=ctx.dek)
    assert result is not None
    answer: dict[str, Any] = result["parts"][0]["answer"]
    assert "UK 10Y Gilt was 4.970%" in answer["text"]
    assert "+0.170 percentage points" in answer["text"]  # 4.80 -> 4.97
    assert "US 10Y Treasury was 4.120%" in answer["text"]
    # Taken on the latest date both series have (here the newest of each).
    shared_day = (dt.datetime.now(dt.UTC).date() - dt.timedelta(days=1)).isoformat()
    assert (
        f"On {shared_day}, the latest date both have, UK 10Y Gilt minus US 10Y Treasury "
        "was 0.850 percentage points."
    ) in answer["text"]
    assert len(answer["citations"]) == 2
    members = (
        await db_session.execute(
            select(EvidenceMember).where(
                EvidenceMember.evidence_bundle_id == uuid.UUID(answer["evidence_bundle_id"])
            )
        )
    ).scalars().all()
    assert sorted(m.kind for m in members) == ["FACT"] * 4  # first and latest of each


async def test_a_series_that_is_not_displayable_is_named_not_shown(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient
) -> None:
    ctx = await _setup(db_session, supabase_http)
    await _allow_display(db_session, "boe.yield-curve")
    # The Treasury curve's profile exists but grants no display.
    db_session.add(RightsProfile(code="treasury.yield-curve", status="ACTIVE"))
    await db_session.flush()
    await _curves(db_session, dt.datetime.now(dt.UTC).date())
    await db_session.commit()
    await ctx.rls()

    question = "Compare the UK and US 10-year yields"
    run = await _run(ctx, question, [_compare("cmp", question), _validate("cmp")])
    await _drive(ctx, run.id)
    run, _ = await _state(ctx, run.id)
    result = run.result(dek=ctx.dek)
    assert result is not None
    part = result["parts"][0]
    assert part["outcome"] == ops.PART_NO_EVIDENCE
    assert part["answer"]["text"] == (
        'No comparison is available: no data for "US 10Y Treasury" in the last 30 days.'
    )


async def test_a_mixed_plan_publishes_each_answering_step_as_a_part(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient
) -> None:
    ctx = await _setup(db_session, supabase_http)
    await _allow_display(db_session, "boe.yield-curve", "treasury.yield-curve", "uk-dmo.gilts")
    await _gilt_with_model_risk(db_session)
    await _curves(db_session, dt.datetime.now(dt.UTC).date())
    await db_session.commit()
    await ctx.rls()

    q1, q2 = f"Modified duration of {_ISIN}?", "UK vs US 10-year yields?"
    run = await _run(
        ctx, f"{q1} {q2}",
        [
            _lookup("find", _ISIN),
            _measure("duration", "find", "modified_duration", q1),
            _compare("cmp", q2),
            _validate("duration", "cmp"),
        ],
    )
    await _drive(ctx, run.id)
    run, _ = await _state(ctx, run.id)

    assert run.state == runs.PUBLISHED
    result = run.result(dek=ctx.dek)
    assert result is not None
    assert [(p["step"], p["outcome"]) for p in result["parts"]] == [
        ("duration", ops.PART_ANSWERED), ("cmp", ops.PART_ANSWERED),
    ]
    messages = await _messages(ctx)
    assert messages[1].content.startswith(f"**Part 1 of 2:** {q1}\n\n")
    assert "modified duration (model estimate) 7.41 yrs" in messages[1].content
    assert messages[2].content.startswith(f"**Part 2 of 2:** {q2}\n\n")
