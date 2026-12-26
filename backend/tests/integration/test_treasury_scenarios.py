"""Plan item 2.2: US Treasury yield-shock scenarios end to end against real
Postgres (calculation/pipeline/treasury_yield_shock_scenario.py,
evidence_service.scenario_answer, the chat, the run_scenario operator).

The baseline is produced by the real Treasury risk pipeline
(compute_and_persist_treasury_risk_metrics) from a seeded FedInvest price,
then shocked. Checked:

- the scenario equals the approved spec's own output on the same inputs,
  is stored once per baseline and shock, keeps the baseline's lineage (terms
  and price), and never changes the baseline;
- an unapproved method, an unreproducible baseline, a unitless shock:
  refused, nothing stored; no scenario without the price's display right;
- the answer is in dollars, labelled conditional, and cites the scenario;
- the chat finds the Treasury by CUSIP or by coupon and maturity (a stated
  yield level is never read as the coupon), and asks when none is named;
- a research run finds the Treasury by CUSIP and runs the scenario.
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
    BASIS_SCENARIO,
    STATUS_APPROVED,
    STATUS_DRAFT,
    CalculationInput,
    CalculationResult,
    CalculationSpecification,
)
from app.modules.calculation.pipeline import treasury_yield_shock_scenario as scenarios
from app.modules.calculation.pipeline.treasury_risk_metrics_pricing import (
    compute_and_persist_treasury_risk_metrics,
)
from app.modules.calculation.specs.gilt_yield_shock_v1.implementation import (
    UNIT_AMBIGUOUS,
    YieldShock,
)
from app.modules.calculation.specs.treasury_risk_metrics_v1.implementation import (
    accrued_interest,
    compute_risk_metrics,
    inputs_from_dates,
)
from app.modules.calculation.specs.treasury_yield_shock_v1.implementation import (
    compute_scenario,
)
from app.modules.evidence import service as evidence_service
from app.modules.market.models import AcceptedFact
from app.modules.market.pipeline.treasury_price_ingest import METRIC_TREASURY_EOD_PRICE
from app.modules.market.pipeline.treasury_securities_ingest import (
    METRIC_TREASURY_SECURITY_REFERENCE_TERMS,
)
from app.modules.policy.allowed_output_type import AllowedOutputType
from app.modules.reference.models import Instrument, InstrumentAlias, Issuer
from app.modules.research.runs import operators as ops
from app.modules.research.runs import service as runs
from app.modules.research.runs.plan import PlanStep
from tests.integration.test_research_run_operators import _allow_display, _sourced
from tests.integration.test_research_runs import _drive, _messages, _setup, _state

_CUSIP = "91282CSC6"
_NAME = "4.625% Treasury Note (scenario test)"
_AS_OF = dt.date(2026, 12, 16)
_COUPON, _MATURITY, _CLEAN = Decimal("4.625"), dt.date(2028, 11, 30), Decimal("100.250000")
_UP_50 = YieldShock("add", Decimal(50), "bp")
_PRICE_RIGHT = "treasurydirect.fedinvest-prices"


def _fact(
    subject_id: uuid.UUID, metric_id: str, value: dict[str, Any], *, day: bool
) -> AcceptedFact:
    if day:
        start = dt.datetime.combine(_AS_OF, dt.time.min, tzinfo=dt.UTC)
        valid = Range(lower=start, upper=start + dt.timedelta(days=1), bounds="[)")
    else:
        valid = Range(lower=dt.datetime(2020, 1, 1, tzinfo=dt.UTC), upper=None, bounds="[)")
    return AcceptedFact(
        subject_type="INSTRUMENT", subject_id=subject_id, metric_id=metric_id,
        valid_range=valid,
        knowledge_range=Range(lower=dt.datetime.now(dt.UTC), upper=None, bounds="[)"),
        value=value, status="ACTIVE",
    )


async def _seed(
    session: AsyncSession, *, shock_spec_status: str = STATUS_APPROVED, price_right: bool = True
) -> uuid.UUID:
    """A sourced Treasury Note, its FedInvest price and the real pipeline's
    risk result (the scenario's baseline)."""
    await _allow_display(
        session, "treasurydirect.securities", *([_PRICE_RIGHT] if price_right else [])
    )
    issuer = Issuer(name=f"US Treasury {uuid.uuid4().hex[:6]}", country_code="US")
    session.add(issuer)
    await session.flush()
    note = Instrument(
        issuer_id=issuer.id, instrument_type="FI_SOVEREIGN", name=_NAME, currency_code="USD"
    )
    session.add(note)
    await session.flush()
    session.add(InstrumentAlias(instrument_id=note.id, alias_type="CUSIP", alias_value=_CUSIP))
    terms = _fact(note.id, METRIC_TREASURY_SECURITY_REFERENCE_TERMS, {
        "issue_date": "2026-11-30", "coupon_rate": str(_COUPON),
        "maturity_date": _MATURITY.isoformat(), "security_term": "2-Year",
        "security_type": "Note",
    }, day=False)
    price = _fact(note.id, METRIC_TREASURY_EOD_PRICE, {
        "cusip": _CUSIP, "security_type": "MARKET BASED NOTE", "coupon_rate_pct": str(_COUPON),
        "maturity_date": _MATURITY.isoformat(), "price_date": _AS_OF.isoformat(),
        "clean_price": str(_CLEAN), "buy_price": str(_CLEAN), "sell_price": str(_CLEAN),
    }, day=True)
    session.add_all([terms, price])
    await session.flush()
    await _sourced(session, terms, "treasurydirect.securities")
    if price_right:
        await _sourced(session, price, _PRICE_RIGHT)

    risk_spec = CalculationSpecification(
        code="treasury_risk_metrics_v1", version="1", status=STATUS_APPROVED, description="t"
    )
    session.add_all([
        risk_spec,
        CalculationSpecification(
            code=scenarios.SPEC_CODE, version="1", status=shock_spec_status, description="t"
        ),
    ])
    await session.flush()
    computed = await compute_and_persist_treasury_risk_metrics(
        session, instrument_id=note.id, as_of_date=_AS_OF,
        calculation_specification_id=risk_spec.id,
    )
    assert computed.decision == "ACCEPTED"  # type: ignore[union-attr]
    await session.commit()
    return note.id


def _expected(shock: YieldShock) -> Any:
    inputs = inputs_from_dates(
        coupon_per_100=_COUPON, maturity_date=_MATURITY, settlement_date=_AS_OF
    )
    y = compute_risk_metrics(inputs, _CLEAN + accrued_interest(inputs)).yield_decimal
    return compute_scenario(inputs, y, shock)


async def _scenario_rows(session: AsyncSession) -> list[CalculationResult]:
    return list(
        (
            await session.execute(
                select(CalculationResult).where(
                    CalculationResult.metric_id
                    == scenarios.METRIC_TREASURY_YIELD_SHOCK_SCENARIO
                )
            )
        ).scalars()
    )


async def test_a_treasury_scenario_is_the_approved_specs_output_stored_once(
    db_session: AsyncSession,
) -> None:
    note_id = await _seed(db_session)
    baseline = await scenarios.latest_baseline(db_session, instrument_id=note_id)
    assert baseline is not None
    before = dict(baseline.value)

    first = await scenarios.run_treasury_yield_shock(
        db_session, instrument_id=note_id, shock=_UP_50
    )
    await db_session.commit()
    assert isinstance(first, scenarios.ScenarioComputed) and first.decision == "ACCEPTED"
    again = await scenarios.run_treasury_yield_shock(
        db_session, instrument_id=note_id, shock=_UP_50
    )
    assert isinstance(again, scenarios.ScenarioComputed)
    assert (again.decision, again.calculation_result_id) == (
        "EXISTING", first.calculation_result_id
    )

    row = await db_session.get(CalculationResult, first.calculation_result_id)
    assert row is not None
    assert (row.metric_id, row.basis, row.as_of_date) == (
        scenarios.METRIC_TREASURY_YIELD_SHOCK_SCENARIO, BASIS_SCENARIO, _AS_OF
    )
    expected = _expected(_UP_50)
    out = row.value["outputs"]
    assert out["scenario_dirty_price"] == f"{expected.scenario_dirty_price:.6f}"
    assert out["baseline_dirty_price"] == f"{expected.baseline_dirty_price:.6f}"
    assert out["baseline_dirty_price"] == baseline.value["outputs"]["dirty_price"]
    assert Decimal(out["absolute_change"]) < 0
    assert row.value["is_conditional"] is True and row.value["is_model_estimate"] is False
    assert row.value["baseline"]["calculation_result_id"] == str(baseline.id)
    assert row.value["inputs"]["cusip"] == _CUSIP
    assert not any("model estimate" in x for x in row.value["limitations"])

    roles = (
        await db_session.execute(
            select(CalculationInput.role).where(CalculationInput.calculation_result_id == row.id)
        )
    ).scalars().all()
    assert sorted(roles) == ["OBSERVED_PRICE", "REFERENCE_TERMS"]

    await db_session.refresh(baseline)
    assert baseline.status == "ACTIVE" and baseline.value == before
    latest = await scenarios.latest_baseline(db_session, instrument_id=note_id)
    assert latest is not None and latest.id == baseline.id


async def test_refused_treasury_scenarios_store_nothing(db_session: AsyncSession) -> None:
    note_id = await _seed(db_session, shock_spec_status=STATUS_DRAFT)
    refused = await scenarios.run_treasury_yield_shock(
        db_session, instrument_id=note_id, shock=_UP_50
    )
    assert isinstance(refused, scenarios.ScenarioRefused)
    assert refused.reason_code == "METHOD_UNAPPROVED"

    spec = (
        await db_session.execute(
            select(CalculationSpecification).where(
                CalculationSpecification.code == scenarios.SPEC_CODE
            )
        )
    ).scalar_one()
    spec.status = STATUS_APPROVED
    await db_session.flush()

    refused = await scenarios.run_treasury_yield_shock(
        db_session, instrument_id=note_id, shock=YieldShock("add", Decimal(1), None)
    )
    assert isinstance(refused, scenarios.ScenarioRefused)
    assert refused.reason_code == UNIT_AMBIGUOUS

    baseline = await scenarios.latest_baseline(db_session, instrument_id=note_id)
    assert baseline is not None
    baseline.value = {
        **baseline.value, "outputs": {**baseline.value["outputs"], "yield_pct": "9.000000"}
    }
    await db_session.flush()
    refused = await scenarios.run_treasury_yield_shock(
        db_session, instrument_id=note_id, shock=_UP_50
    )
    assert isinstance(refused, scenarios.ScenarioRefused)
    assert refused.reason_code == scenarios.BASELINE_INCONSISTENT
    assert await _scenario_rows(db_session) == []


async def test_the_treasury_answer_is_in_dollars_and_labelled_conditional(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient
) -> None:
    ctx = await _setup(db_session, supabase_http)
    note_id = await _seed(db_session)
    await ctx.rls()
    shock = YieldShock("add", Decimal("-0.25"), "pct")
    answer = await evidence_service.scenario_answer(
        db_session, instrument_id=note_id, shock=shock,
        principal_id=ctx.principal_id, account_id=ctx.account_id,
    )
    expected = _expected(shock)
    assert answer.allowed_output_type == AllowedOutputType.CALCULATION_RESULT
    assert answer.text.startswith(f"If {_NAME}'s yield fell by 0.25 percentage points, from ")
    assert (
        f"its dirty price would rise from ${expected.baseline_dirty_price:.2f} to "
        f"${expected.scenario_dirty_price:.2f} per $100 face"
    ) in answer.text
    assert "US Treasury price/yield formula" in answer.text
    assert answer.facts is not None
    labels = [label for label, _ in answer.facts.rows]
    assert "Baseline" in labels and "Baseline (model estimate)" not in labels
    assert dict(answer.facts.rows)["CUSIP"] == _CUSIP  # the scenario editor asks by it
    assert "Duration + convexity estimate (approximation)" in labels
    assert answer.note is not None and "not a forecast" in answer.note
    assert "treasury_yield_shock_v1" in answer.citations[0].label
    assert "FedInvest" in (answer.citations[0].meta or "")
    assert evidence_service.is_scenario_or_hypothesis_answer(answer)  # never reworded
    assert answer.evidence_bundle_id is not None
    assert await evidence_service.bundles_permitting(
        db_session, bundle_ids=[answer.evidence_bundle_id], action="display"
    ) == {answer.evidence_bundle_id: True}


async def test_no_treasury_scenario_when_its_price_may_not_be_shown(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient
) -> None:
    ctx = await _setup(db_session, supabase_http)
    note_id = await _seed(db_session, price_right=False)
    await ctx.rls()
    answer = await evidence_service.scenario_answer(
        db_session, instrument_id=note_id, shock=_UP_50,
        principal_id=ctx.principal_id, account_id=ctx.account_id,
    )
    assert answer.evidence_bundle_id is None
    assert answer.text == (
        f"No scenario is available for {_NAME}: the price its starting yield comes from "
        "may not be shown."
    )
    assert await _scenario_rows(db_session) == []


async def _ask(ctx: Any, question: str) -> evidence_service.ResearchAnswer:
    answer = await evidence_service.assemble_research_answer(
        ctx.session, query_text=question, principal_id=ctx.principal_id,
        account_id=ctx.account_id,
    )
    await ctx.session.commit()
    await ctx.rls()
    return answer


async def test_a_treasury_scenario_question_is_answered_in_the_chat(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient
) -> None:
    ctx = await _setup(db_session, supabase_http)
    await _seed(db_session)
    await ctx.rls()

    for question in (
        f"What if {_CUSIP}'s yield rose 50bp?",
        "Suppose the 4.625% November 2028 Treasury note's yield rose by 50 basis points",
    ):
        answer = await _ask(ctx, question)
        assert answer.text.startswith(f"If {_NAME}'s yield rose by 50 bp, from "), answer.text
        assert answer.allowed_output_type == AllowedOutputType.CALCULATION_RESULT
        assert answer.unanswered == ()
    assert len(await _scenario_rows(db_session)) == 1  # same baseline, same shock

    # the scenario editor's own question (frontend/src/lib/scenario.ts)
    fell = await _ask(ctx, f"What if {_CUSIP}'s yield fell by 25 bp?")
    assert fell.text.startswith(f"If {_NAME}'s yield fell by 25 bp, from "), fell.text
    level = await _ask(ctx, "What if the 4.625% 2028 Treasury note had a yield of 5%?")
    assert level.text.startswith(f"If {_NAME}'s yield were 5%, from "), level.text
    nameless = await _ask(ctx, "What if Treasury yields rose 50bp?")
    assert nameless.text.startswith("Which Treasury should the scenario use?"), nameless.text
    assert len(await _scenario_rows(db_session)) == 3


async def test_a_research_run_finds_the_treasury_and_runs_the_scenario(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient
) -> None:
    ctx = await _setup(db_session, supabase_http)
    await _seed(db_session)
    await ctx.rls()
    question = f"What if {_CUSIP} yields rose 50bp?"
    run = await runs.create_run(
        ctx.session, account_id=ctx.account_id, principal_id=ctx.principal_id,
        conversation_id=ctx.conversation_id, question=question, dek=ctx.dek,
        idempotency_key=f"k-{uuid.uuid4()}",
        plan=[
            PlanStep(key="find", operator_id=ops.RESOLVE_INSTRUMENT, operator_version=1,
                     inputs={"identifier": _CUSIP}),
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
    assert texts[1].startswith(f"If {_NAME}'s yield rose by 50 bp, from ")
    assert len(await _scenario_rows(db_session)) == 1
