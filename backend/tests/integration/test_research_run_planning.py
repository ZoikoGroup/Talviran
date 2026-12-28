"""Plan item 2.1, step 4: a model proposes a research run's plan, end to end
against real Postgres (runs/planning.py, gateway.propose_plan).

- an accepted proposal runs and publishes, recorded as MODEL, its call
  charged to the run's budget and logged without an evidence bundle;
- a rejected proposal gets the one repair, told why (MODEL_REPAIRED);
- two rejected proposals, no model at all, or a provider that is down:
  the deterministic plan, exactly as before;
- a run canceled while it waits to be planned stays canceled;
- a run waiting to be planned is never started or finished by the executor.

The provider is scripted (httpx.MockTransport), never called live.
"""

from __future__ import annotations

import datetime as dt
import json
import uuid

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.ai_gateway.models import (
    STATUS_PRODUCTION,
    TASK_RESEARCH_PLAN,
    AIModel,
    AIModelExecution,
    AIProvider,
)
from app.modules.research.runs import planning
from app.modules.research.runs import service as runs
from tests.integration.test_research_run_operators import (
    _ISIN,
    _allow_display,
    _curves,
    _gilt_with_model_risk,
)
from tests.integration.test_research_runs import Ctx, _drive, _messages, _setup, _state

_Q1 = f"DV01 of {_ISIN}?"
_Q2 = "UK vs US 10-year yields?"
_QUESTION = f"{_Q1} {_Q2}"


def _plan(identifier: str = _ISIN) -> str:
    return json.dumps({"steps": [
        {"key": "find", "operator": "resolve_instrument", "version": 1,
         "inputs": {"identifier": identifier}, "depends_on": []},
        {"key": "dv01", "operator": "calculate_metric", "version": 1,
         "inputs": {"question": _Q1, "instrument": "find", "measure": "dv01"},
         "depends_on": ["find"]},
        {"key": "cmp", "operator": "compare_series", "version": 1,
         "inputs": {"question": _Q2, "left": "UK 10Y Gilt", "right": "US 10Y Treasury",
                    "days": "90"},
         "depends_on": []},
        {"key": "validate", "operator": "validate_publication", "version": 1,
         "inputs": {}, "depends_on": ["dv01", "cmp"]},
    ]})


def _gemini(*replies: str, status_code: int = 200) -> tuple[httpx.AsyncClient, list[str]]:
    """A Gemini stand-in replying with `replies` in order; also returns the
    prompts it was sent."""
    queue, prompts = iter(replies), []

    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        prompts.append(body["contents"][0]["parts"][0]["text"])
        if status_code != 200:
            return httpx.Response(status_code, text="unavailable")
        return httpx.Response(200, json={
            "candidates": [{"content": {"parts": [{"text": next(queue)}]},
                            "finishReason": "STOP"}],
            "usageMetadata": {"promptTokenCount": 3, "candidatesTokenCount": 1,
                              "totalTokenCount": 4},
        })

    return httpx.AsyncClient(transport=httpx.MockTransport(handler)), prompts


async def _seed_model(session: AsyncSession) -> None:
    provider = AIProvider(code="gemini", name="gemini", status=STATUS_PRODUCTION)
    session.add(provider)
    await session.flush()
    session.add(AIModel(provider_id=provider.id, model_key="test-model",
                        task_type="talvrin-go", status=STATUS_PRODUCTION, priority=0))
    await session.commit()


async def _ready(db_session: AsyncSession, supabase_http: httpx.AsyncClient) -> Ctx:
    ctx = await _setup(db_session, supabase_http)
    await _allow_display(db_session, "boe.yield-curve", "treasury.yield-curve", "uk-dmo.gilts")
    await _gilt_with_model_risk(db_session)
    await _curves(db_session, dt.datetime.now(dt.UTC).date())
    await _seed_model(db_session)
    await ctx.rls()
    return ctx


async def _received(ctx: Ctx, question: str = _QUESTION) -> runs.ResearchRun:
    run = await runs.create_run(
        ctx.session, account_id=ctx.account_id, principal_id=ctx.principal_id,
        conversation_id=ctx.conversation_id, question=question, dek=ctx.dek,
        idempotency_key=f"k-{uuid.uuid4()}", defer_planning=True,
    )
    await ctx.session.commit()
    await ctx.rls()
    assert run.state == runs.RECEIVED
    return run


async def _plan_it(
    ctx: Ctx, run_id: uuid.UUID, http: httpx.AsyncClient | None,
    api_keys: dict[str, str] | None = None,
) -> bool:
    planned = await planning.plan_received_run(
        ctx.session, run_id=run_id, account_id=ctx.account_id,
        principal_id=ctx.principal_id, dek=ctx.dek, http=http,
        api_keys={"gemini": "fake-key"} if api_keys is None else api_keys,
    )
    await ctx.rls()
    return planned


async def _events(ctx: Ctx, run_id: uuid.UUID) -> list[runs.RunEvent]:
    await ctx.rls()
    events = await runs.list_events(ctx.session, run_id=run_id)
    await ctx.session.commit()
    await ctx.rls()
    return events


async def _plan_calls(ctx: Ctx) -> list[AIModelExecution]:
    rows = (
        await ctx.session.execute(
            select(AIModelExecution)
            .where(AIModelExecution.task_type == TASK_RESEARCH_PLAN)
            .order_by(AIModelExecution.request_started_at)
        )
    ).scalars().all()
    await ctx.session.commit()
    await ctx.rls()
    return list(rows)


async def test_an_accepted_model_plan_runs_and_is_recorded_as_the_models(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient
) -> None:
    ctx = await _ready(db_session, supabase_http)
    run = await _received(ctx)
    http, prompts = _gemini(_plan())
    async with http:
        assert await _plan_it(ctx, run.id, http)

    run, tasks = await _state(ctx, run.id)
    assert run.state == runs.QUEUED
    assert list(tasks) == ["find", "dv01", "cmp", "validate"]
    assert run.budget_used == planning.PLAN_CALL_COST_UNITS
    assert await runs.plan_source(ctx.session, run_id=run.id) == runs.PLAN_SOURCE_MODEL
    assert len(prompts) == 1 and prompts[0].endswith(f"Question: {_QUESTION}")

    calls = await _plan_calls(ctx)
    assert len(calls) == 1
    assert calls[0].evidence_bundle_id is None
    assert calls[0].response_text == _plan()

    await _drive(ctx, run.id)
    run, _ = await _state(ctx, run.id)
    assert run.state == runs.PUBLISHED
    texts = [m.content for m in await _messages(ctx)]
    assert texts[0] == _QUESTION
    assert texts[1].startswith(f"**Part 1 of 2:** {_Q1}")
    assert "DV01 (model estimate)" in texts[1]
    assert texts[2].startswith(f"**Part 2 of 2:** {_Q2}")
    # No period stated: the default 90-day window, as the deterministic plan.
    assert "Over the last 90 days: UK 10Y Gilt was" in texts[2]


async def test_a_rejected_plan_gets_one_repair_told_why(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient
) -> None:
    ctx = await _ready(db_session, supabase_http)
    run = await _received(ctx)
    http, prompts = _gemini(_plan(identifier="GB00B16NNR78"), _plan())
    async with http:
        assert await _plan_it(ctx, run.id, http)

    run, tasks = await _state(ctx, run.id)
    assert run.state == runs.QUEUED
    assert list(tasks) == ["find", "dv01", "cmp", "validate"]
    assert run.budget_used == 2 * planning.PLAN_CALL_COST_UNITS
    assert await runs.plan_source(ctx.session, run_id=run.id) == runs.PLAN_SOURCE_MODEL_REPAIRED
    assert len(prompts) == 2
    assert "Your previous plan was not accepted." in prompts[1]
    assert "Reason: step 'find' looks up an identifier the question does not contain" in (
        prompts[1]
    )
    rejected = [e for e in await _events(ctx, run.id) if e.kind == "PLAN_PROPOSAL_REJECTED"]
    assert [(e.detail["attempt"], e.detail["reason_code"]) for e in rejected] == [
        (1, planning.PLAN_NOT_FAITHFUL)
    ]
    assert "GB00B16NNR78" not in json.dumps([e.detail for e in rejected])


async def test_two_rejected_plans_fall_back_to_the_deterministic_plan(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient
) -> None:
    ctx = await _ready(db_session, supabase_http)
    run = await _received(ctx)
    cycle = _plan().replace('"depends_on": []}', '"depends_on": ["validate"]}', 1)
    http, prompts = _gemini("I cannot plan that.", cycle)
    async with http:
        assert await _plan_it(ctx, run.id, http)

    run, tasks = await _state(ctx, run.id)
    assert run.state == runs.QUEUED
    assert [t.operator_id for t in tasks.values()] == [
        "retrieve_evidence", "retrieve_evidence", "validate_publication"
    ]
    assert run.budget_used == 2 * planning.PLAN_CALL_COST_UNITS
    assert await runs.plan_source(ctx.session, run_id=run.id) == runs.PLAN_SOURCE_DETERMINISTIC
    assert len(prompts) == 2 and "Previous plan: I cannot plan that." in prompts[1]
    rejected = [e for e in await _events(ctx, run.id) if e.kind == "PLAN_PROPOSAL_REJECTED"]
    assert [(e.detail["attempt"], e.detail["reason_code"]) for e in rejected] == [
        (1, planning.PLAN_REPLY_UNUSABLE), (2, "PLAN_CYCLE")
    ]
    assert len(await _plan_calls(ctx)) == 2


async def test_without_a_model_the_deterministic_plan_is_used(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient
) -> None:
    ctx = await _ready(db_session, supabase_http)

    no_key = await _received(ctx)
    assert await _plan_it(ctx, no_key.id, None, api_keys={})

    down = await _received(ctx)
    http, prompts = _gemini(status_code=503)
    async with http:
        assert await _plan_it(ctx, down.id, http)
    assert prompts  # the model was asked, and could not answer

    for run_id in (no_key.id, down.id):
        run, tasks = await _state(ctx, run_id)
        assert run.state == runs.QUEUED
        assert run.budget_used == 0
        assert len(tasks) == 3
        assert await runs.plan_source(ctx.session, run_id=run_id) == (
            runs.PLAN_SOURCE_DETERMINISTIC
        )
        assert not [
            e for e in await _events(ctx, run_id) if e.kind == "PLAN_PROPOSAL_REJECTED"
        ]
    failed = await _plan_calls(ctx)
    assert len(failed) == 1 and failed[0].error is not None


async def test_a_run_canceled_before_it_is_planned_stays_canceled(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient
) -> None:
    ctx = await _ready(db_session, supabase_http)
    run = await _received(ctx)
    assert await runs.request_cancel(ctx.session, run_id=run.id) == runs.CANCELED
    await ctx.session.commit()
    await ctx.rls()

    http, prompts = _gemini(_plan())
    async with http:
        assert not await _plan_it(ctx, run.id, http)
    run, tasks = await _state(ctx, run.id)
    assert run.state == runs.CANCELED
    assert tasks == {}
    assert prompts == []
    assert await _messages(ctx) == []


async def test_a_run_waiting_to_be_planned_is_never_started_by_the_executor(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient
) -> None:
    ctx = await _ready(db_session, supabase_http)
    run = await _received(ctx)
    assert await _drive(ctx, run.id) == 0
    run, tasks = await _state(ctx, run.id)
    assert run.state == runs.RECEIVED
    assert tasks == {}
    assert await runs.plan_source(ctx.session, run_id=run.id) is None
    assert run.id in await runs.active_run_ids(ctx.session)
    await ctx.session.commit()
