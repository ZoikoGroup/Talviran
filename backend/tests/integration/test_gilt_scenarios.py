"""Plan item 2.2: gilt yield-shock scenarios end to end against real Postgres
(calculation/pipeline/gilt_yield_shock_scenario.py, evidence_service.
scenario_answer, the run_scenario research-run operator).

The baseline is produced by the real model-risk pipeline
(compute_and_persist_gilt_model_risk_metrics) from a seeded model price,
then shocked. Checked:

- the scenario equals the approved spec's own output on the same inputs,
  is stored once per baseline and shock, keeps the baseline's lineage, and
  never changes the baseline or what "the gilt's current DV01" reads;
- an unapproved method, a missing or unreproducible baseline, a unitless
  or out-of-range shock: refused, nothing stored;
- the answer labels the result conditional and the approximations as
  approximations, cites the stored scenario, and passes the PDP;
- a research run finds the gilt and runs the scenario as a published part.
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
    BASIS_SCENARIO,
    DEPENDENCY_BASELINE,
    DEPENDENCY_MODEL_PRICE,
    STATUS_APPROVED,
    STATUS_DRAFT,
    CalculationDependency,
    CalculationInput,
    CalculationResult,
    CalculationSpecification,
)
from app.modules.calculation.pipeline import gilt_yield_shock_scenario as scenarios
from app.modules.calculation.pipeline.curve_pricing import METRIC_MODEL_IMPLIED_CLEAN_PRICE
from app.modules.calculation.pipeline.gilt_model_risk_metrics_pricing import (
    compute_and_persist_gilt_model_risk_metrics,
)
from app.modules.calculation.specs.gilt_model_risk_metrics_v1.implementation import (
    compute_model_risk_metrics,
)
from app.modules.calculation.specs.gilt_yield_shock_v1.implementation import (
    OUT_OF_RANGE,
    UNIT_AMBIGUOUS,
    YieldShock,
    compute_scenario,
)
from app.modules.evidence import service as evidence_service
from app.modules.evidence.models import EvidenceMember
from app.modules.market.models import AcceptedFact
from app.modules.market.pipeline.stages import METRIC_GILT_REFERENCE_TERMS
from app.modules.policy.allowed_output_type import AllowedOutputType
from app.modules.reference.models import Instrument, InstrumentAlias, Issuer
from app.modules.research.runs import operators as ops
from app.modules.research.runs import service as runs
from app.modules.research.runs.plan import PlanStep
from tests.integration.test_research_run_operators import _allow_display, _sourced
from tests.integration.test_research_runs import _drive, _messages, _setup, _state

_ISIN = "GB00BSCEN001"
_NAME = "4 1/4% Treasury Gilt 2036 (scenario test)"
_AS_OF = dt.date(2026, 12, 16)
_COUPON, _MATURITY, _CLEAN = Decimal("4.25"), dt.date(2036, 3, 7), Decimal("98.50")
_UP_50 = YieldShock("add", Decimal(50), "bp")


async def _seed(
    session: AsyncSession, *, shock_spec_status: str = STATUS_APPROVED, curve: bool = True
) -> uuid.UUID:
    """A sourced gilt, its model price and the real pipeline's risk result
    (the scenario's baseline)."""
    await _allow_display(session, "uk-dmo.gilts", *(["boe.yield-curve"] if curve else []))
    issuer = Issuer(name=f"HM Treasury {uuid.uuid4().hex[:6]}", country_code="GB")
    session.add(issuer)
    await session.flush()
    gilt = Instrument(
        issuer_id=issuer.id, instrument_type="FI_SOVEREIGN", name=_NAME, currency_code="GBP"
    )
    session.add(gilt)
    await session.flush()
    session.add(InstrumentAlias(instrument_id=gilt.id, alias_type="ISIN", alias_value=_ISIN))
    terms = AcceptedFact(
        subject_type="INSTRUMENT", subject_id=gilt.id, metric_id=METRIC_GILT_REFERENCE_TERMS,
        valid_range=Range(lower=dt.datetime(2003, 2, 27, tzinfo=dt.UTC), upper=None, bounds="[)"),
        knowledge_range=Range(lower=dt.datetime.now(dt.UTC), upper=None, bounds="[)"),
        value={"instrument_name": _NAME, "coupon_rate": str(_COUPON),
               "redemption_date": _MATURITY.isoformat()},
        status="ACTIVE",
    )
    session.add(terms)
    await session.flush()
    await _sourced(session, terms, "uk-dmo.gilts")

    risk_spec = CalculationSpecification(
        code="gilt_model_risk_metrics_v1", version="1", status=STATUS_APPROVED, description="t"
    )
    price_spec = CalculationSpecification(
        code="gilt_price_from_curve_v1", version="1", status=STATUS_APPROVED, description="t"
    )
    session.add_all([
        risk_spec, price_spec,
        CalculationSpecification(
            code=scenarios.SPEC_CODE, version="1", status=shock_spec_status, description="t"
        ),
    ])
    await session.flush()
    session.add(
        CalculationResult(
            calculation_specification_id=price_spec.id, subject_type="INSTRUMENT",
            subject_id=gilt.id, metric_id=METRIC_MODEL_IMPLIED_CLEAN_PRICE, as_of_date=_AS_OF,
            basis=BASIS_MODEL_IMPLIED, value={"clean_price": str(_CLEAN)}, status="ACTIVE",
        )
    )
    await session.flush()
    computed = await compute_and_persist_gilt_model_risk_metrics(
        session, instrument_id=gilt.id, as_of_date=_AS_OF,
        calculation_specification_id=risk_spec.id,
    )
    assert computed.decision == "ACCEPTED"  # type: ignore[union-attr]
    await session.commit()
    return gilt.id


async def _baseline(session: AsyncSession, gilt_id: uuid.UUID) -> CalculationResult:
    baseline = await scenarios.latest_baseline(session, instrument_id=gilt_id)
    assert baseline is not None
    return baseline


def _expected(shock: YieldShock) -> Any:
    rebuilt = compute_model_risk_metrics(
        coupon_per_100=_COUPON, maturity_date=_MATURITY, settlement_date=_AS_OF,
        model_clean_price=_CLEAN,
    )
    return compute_scenario(rebuilt.inputs, rebuilt.yield_decimal, shock)


async def _scenario_rows(session: AsyncSession) -> list[CalculationResult]:
    return list(
        (
            await session.execute(
                select(CalculationResult).where(
                    CalculationResult.metric_id == scenarios.METRIC_GILT_YIELD_SHOCK_SCENARIO
                )
            )
        ).scalars()
    )


async def test_a_scenario_is_the_approved_specs_output_stored_once_beside_its_baseline(
    db_session: AsyncSession,
) -> None:
    gilt_id = await _seed(db_session)
    baseline = await _baseline(db_session, gilt_id)
    before = dict(baseline.value)

    first = await scenarios.run_gilt_yield_shock(db_session, instrument_id=gilt_id, shock=_UP_50)
    await db_session.commit()
    assert isinstance(first, scenarios.ScenarioComputed) and first.decision == "ACCEPTED"
    again = await scenarios.run_gilt_yield_shock(db_session, instrument_id=gilt_id, shock=_UP_50)
    assert isinstance(again, scenarios.ScenarioComputed)
    assert (again.decision, again.calculation_result_id) == (
        "EXISTING", first.calculation_result_id
    )

    row = await db_session.get(CalculationResult, first.calculation_result_id)
    assert row is not None
    assert (row.metric_id, row.basis, row.as_of_date) == (
        scenarios.METRIC_GILT_YIELD_SHOCK_SCENARIO, BASIS_SCENARIO, _AS_OF
    )
    expected = _expected(_UP_50)
    out = row.value["outputs"]
    assert out["scenario_dirty_price"] == f"{expected.scenario_dirty_price:.6f}"
    assert out["baseline_dirty_price"] == f"{expected.baseline_dirty_price:.6f}"
    assert out["absolute_change"] == f"{expected.absolute_change:.6f}"
    assert Decimal(out["absolute_change"]) < 0  # yields up, price down
    assert Decimal(out["scenario_yield_pct"]) - Decimal(baseline.value["outputs"]["yield_pct"]) == (
        Decimal("0.5")
    )
    assert row.value["is_conditional"] is True
    assert row.value["baseline"]["calculation_result_id"] == str(baseline.id)
    assert row.value["shock"] == {"operation": "add", "value": "50", "unit": "bp"}
    assert any("not a forecast" in x for x in row.value["limitations"])
    assert any("model estimate" in x for x in row.value["limitations"])

    roles = (
        await db_session.execute(
            select(CalculationInput.role).where(
                CalculationInput.calculation_result_id == row.id
            )
        )
    ).scalars().all()
    assert list(roles) == ["REFERENCE_TERMS"]
    # the dependency graph (item 2.3): scenario <- baseline <- model price
    edges = {
        (d.calculation_result_id, d.input_calculation_result_id, d.role)
        for d in (await db_session.execute(select(CalculationDependency))).scalars()
    }
    model_price_id = uuid.UUID(baseline.value["inputs"]["model_price_calculation_result_id"])
    assert edges == {
        (row.id, baseline.id, DEPENDENCY_BASELINE),
        (baseline.id, model_price_id, DEPENDENCY_MODEL_PRICE),
    }

    # the baseline is untouched, and is still what the gilt's DV01 reads
    await db_session.refresh(baseline)
    assert baseline.status == "ACTIVE" and baseline.value == before
    assert (await _baseline(db_session, gilt_id)).id == baseline.id
    market, model = await evidence_service._gilt_risk_results(db_session, gilt_id)
    assert market is None and model is not None and model.id == baseline.id


async def test_refused_scenarios_store_nothing(db_session: AsyncSession) -> None:
    gilt_id = await _seed(db_session, shock_spec_status=STATUS_DRAFT)
    refused = await scenarios.run_gilt_yield_shock(
        db_session, instrument_id=gilt_id, shock=_UP_50
    )
    assert isinstance(refused, scenarios.ScenarioRefused)
    assert refused.reason_code == scenarios.METHOD_UNAPPROVED

    spec = (
        await db_session.execute(
            select(CalculationSpecification).where(
                CalculationSpecification.code == scenarios.SPEC_CODE
            )
        )
    ).scalar_one()
    spec.status = STATUS_APPROVED
    await db_session.flush()

    for shock, code in [
        (YieldShock("add", Decimal(1), None), UNIT_AMBIGUOUS),
        (YieldShock("add", Decimal(600), "bp"), OUT_OF_RANGE),
    ]:
        refused = await scenarios.run_gilt_yield_shock(
            db_session, instrument_id=gilt_id, shock=shock
        )
        assert isinstance(refused, scenarios.ScenarioRefused) and refused.reason_code == code

    refused = await scenarios.run_gilt_yield_shock(
        db_session, instrument_id=uuid.uuid4(), shock=_UP_50
    )
    assert isinstance(refused, scenarios.ScenarioRefused)
    assert refused.reason_code == scenarios.NO_BASELINE

    baseline = await _baseline(db_session, gilt_id)
    baseline.value = {
        **baseline.value, "outputs": {**baseline.value["outputs"], "dirty_price": "99.000000"}
    }
    await db_session.flush()
    refused = await scenarios.run_gilt_yield_shock(
        db_session, instrument_id=gilt_id, shock=_UP_50
    )
    assert isinstance(refused, scenarios.ScenarioRefused)
    assert refused.reason_code == scenarios.BASELINE_INCONSISTENT
    assert await _scenario_rows(db_session) == []


async def test_the_answer_is_labelled_conditional_and_cites_the_scenario(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient
) -> None:
    ctx = await _setup(db_session, supabase_http)
    gilt_id = await _seed(db_session)
    await ctx.rls()
    shock = YieldShock("add", Decimal(-25), "bp")
    answer = await evidence_service.scenario_answer(
        db_session, instrument_id=gilt_id, shock=shock,
        principal_id=ctx.principal_id, account_id=ctx.account_id,
    )
    expected = _expected(shock)
    assert answer.allowed_output_type == AllowedOutputType.CALCULATION_RESULT
    assert answer.text.startswith(f"If {_NAME}'s yield fell by 25 bp, from ")
    assert f"its dirty price would rise from £{expected.baseline_dirty_price:.2f} to " in (
        answer.text
    )
    assert f"£{expected.scenario_dirty_price:.2f} per £100 nominal" in answer.text
    assert answer.facts is not None
    labels = [label for label, _ in answer.facts.rows]
    assert "Baseline (model estimate)" in labels
    assert dict(answer.facts.rows)["ISIN"] == _ISIN  # the scenario editor asks by it
    assert "Duration estimate (approximation)" in labels
    assert "Duration + convexity estimate (approximation)" in labels
    assert answer.note is not None and "not a forecast" in answer.note
    assert "model estimate from the Bank of England curve" in answer.note
    # The chat keeps this exact wording: no model rewrites it (2026-12-25 E2E, D1).
    assert evidence_service.is_scenario_or_hypothesis_answer(answer)

    members = (
        await db_session.execute(
            select(EvidenceMember).where(
                EvidenceMember.evidence_bundle_id == answer.evidence_bundle_id
            )
        )
    ).scalars().all()
    [row] = await _scenario_rows(db_session)
    assert answer.evidence_bundle_id is not None
    assert [(m.kind, m.calculation_result_id) for m in members] == [("CALCULATION", row.id)]
    assert await evidence_service.bundles_permitting(
        db_session, bundle_ids=[answer.evidence_bundle_id], action="display"
    ) == {answer.evidence_bundle_id: True}

    unitless = await evidence_service.scenario_answer(
        db_session, instrument_id=gilt_id, shock=YieldShock("add", Decimal(1), None),
        principal_id=ctx.principal_id, account_id=ctx.account_id,
    )
    assert unitless.evidence_bundle_id is None
    assert unitless.text == (
        f"No scenario is available for {_NAME}: the change needs a unit - for example "
        '+50 bp, -0.25 percentage points, or "a yield of 5%".'
    )


async def test_no_scenario_runs_when_its_curve_baseline_may_not_be_shown(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient
) -> None:
    ctx = await _setup(db_session, supabase_http)
    gilt_id = await _seed(db_session, curve=False)
    await ctx.rls()
    answer = await evidence_service.scenario_answer(
        db_session, instrument_id=gilt_id, shock=_UP_50,
        principal_id=ctx.principal_id, account_id=ctx.account_id,
    )
    assert answer.evidence_bundle_id is None
    assert answer.text == (
        f"No scenario is available for {_NAME}: the curve data its starting price comes "
        "from may not be shown."
    )
    assert await _scenario_rows(db_session) == []


async def test_a_research_run_finds_the_gilt_and_runs_the_scenario(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient
) -> None:
    ctx = await _setup(db_session, supabase_http)
    await _seed(db_session)
    await ctx.rls()
    question = f"What if {_ISIN} yields rose 50bp?"
    run = await runs.create_run(
        ctx.session, account_id=ctx.account_id, principal_id=ctx.principal_id,
        conversation_id=ctx.conversation_id, question=question, dek=ctx.dek,
        idempotency_key=f"k-{uuid.uuid4()}",
        plan=[
            PlanStep(key="find", operator_id=ops.RESOLVE_INSTRUMENT, operator_version=1,
                     inputs={"identifier": _ISIN}),
            PlanStep(key="shock", operator_id=ops.RUN_SCENARIO, operator_version=1,
                     inputs={"question": question, "instrument": "find", "operation": "add",
                             "value": "50", "unit": "bp"},
                     depends_on=("find",)),
            PlanStep(key="validate", operator_id=ops.VALIDATE_PUBLICATION, operator_version=1,
                     inputs={}, depends_on=("shock",), dependencies_optional=True),
        ],
    )
    await ctx.session.commit()
    await ctx.rls()
    await _drive(ctx, run.id)
    run, tasks = await _state(ctx, run.id)

    assert run.state == runs.PUBLISHED, {k: t.reason_code for k, t in tasks.items()}
    texts = [m.content for m in await _messages(ctx)]
    assert texts[0] == question
    assert texts[1].startswith(f"If {_NAME}'s yield rose by 50 bp, from ")
    assert len(await _scenario_rows(db_session)) == 1


async def test_a_bad_shock_value_fails_the_step_and_says_why(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient
) -> None:
    ctx = await _setup(db_session, supabase_http)
    await _seed(db_session)
    await ctx.rls()
    run = await runs.create_run(
        ctx.session, account_id=ctx.account_id, principal_id=ctx.principal_id,
        conversation_id=ctx.conversation_id, question="What if yields rose a lot?",
        dek=ctx.dek, idempotency_key=f"k-{uuid.uuid4()}",
        plan=[
            PlanStep(key="find", operator_id=ops.RESOLVE_INSTRUMENT, operator_version=1,
                     inputs={"identifier": _ISIN}),
            PlanStep(key="shock", operator_id=ops.RUN_SCENARIO, operator_version=1,
                     inputs={"question": "What if yields rose a lot?", "instrument": "find",
                             "operation": "add", "value": "a lot", "unit": "bp"},
                     depends_on=("find",)),
            PlanStep(key="validate", operator_id=ops.VALIDATE_PUBLICATION, operator_version=1,
                     inputs={}, depends_on=("shock",), dependencies_optional=True),
        ],
    )
    await ctx.session.commit()
    await ctx.rls()
    await _drive(ctx, run.id)
    run, tasks = await _state(ctx, run.id)
    assert tasks["shock"].reason_code == ops.SHOCK_VALUE_INVALID
    assert tasks["shock"].attempts == 1  # deterministic: never retried or repaired
    assert run.state == runs.FAILED
    assert await _scenario_rows(db_session) == []


async def _ask(ctx: Any, question: str) -> evidence_service.ResearchAnswer:
    answer = await evidence_service.assemble_research_answer(
        ctx.session, query_text=question, principal_id=ctx.principal_id,
        account_id=ctx.account_id,
    )
    await ctx.session.commit()
    await ctx.rls()
    return answer


async def test_a_typed_scenario_question_is_answered_in_the_chat(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient
) -> None:
    ctx = await _setup(db_session, supabase_http)
    await _seed(db_session)
    await ctx.rls()

    for question in (
        "What if the 4 1/4% 2036 gilt's yield rose 50bp?",
        f"Suppose {_ISIN} yields rose by 50 basis points",
    ):
        answer = await _ask(ctx, question)
        assert answer.text.startswith(f"If {_NAME}'s yield rose by 50 bp, from "), answer.text
        assert answer.allowed_output_type == AllowedOutputType.CALCULATION_RESULT
        assert answer.unanswered == ()  # the scenario is the answer, not a gap
    assert len(await _scenario_rows(db_session)) == 1  # same baseline, same shock

    # the scenario editor's own questions (frontend/src/lib/scenario.ts)
    fell = await _ask(ctx, f"What if {_ISIN}'s yield fell by 25 bp?")
    assert fell.text.startswith(f"If {_NAME}'s yield fell by 25 bp, from "), fell.text
    level = await _ask(ctx, f"What if {_ISIN} had a yield of 5%?")
    assert level.text.startswith(f"If {_NAME}'s yield were 5%, from "), level.text
    assert len(await _scenario_rows(db_session)) == 3

    unitless = await _ask(ctx, "What if the 2036 gilt's yield rose by 1?")
    assert "the change needs a unit" in unitless.text
    nameless = await _ask(ctx, "What if gilt yields rose 50bp?")
    assert nameless.text.startswith("Which gilt should the scenario use?")
    assert len(await _scenario_rows(db_session)) == 3
