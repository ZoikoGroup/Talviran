"""UAT-16 interruption recovery (TAL-UAT-GAP-001 G15), as one user journey
on a multi-part research run.

A question with two parts is submitted; the first part is answered; the
worker holding the second part dies without a word (its lease simply
runs out). The real research worker's next sweep takes the step over and
finishes the run. The user then sees exactly what an uninterrupted run
would show: one question, one answer per part, each part computed once,
and a numbered event stream with no gaps - so a client that reconnects
(frontend/src/lib/runFollow.ts, V20) can catch up from where it left off.
A user who cancels while the worker is dead gets a canceled run and
nothing written into the chat.

The single-answer chat job's crash recovery is
test_research_worker.py::test_a_job_left_running_by_a_stopped_worker_is_answered_once
(V34); the executor-level lease takeover is
test_research_runs.py::test_a_worker_whose_lease_expired_cannot_publish.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

import scripts.run_research_worker as worker_module
from app.modules.research.runs import executor
from app.modules.research.runs import service as runs
from tests.integration.test_research_runs import (
    _WRAPPER,
    Ctx,
    _create,
    _messages,
    _setup,
    _state,
    script,  # noqa: F401 - fixture
)

_Q1 = "What is GBP/USD?"
_Q2 = "What is UK inflation?"


async def _answer_first_part_and_lose_the_worker_on_the_second(ctx: Ctx, run_id: Any) -> str:
    now = dt.datetime.now(dt.UTC)
    first = await executor.claim_step(ctx.session, run_id=run_id, dek=ctx.dek, now=now)
    await ctx.session.commit()
    assert first is not None
    await ctx.rls()
    assert await executor.execute_claim(
        ctx.session, claim=first, account_id=ctx.account_id, principal_id=ctx.principal_id,
        dek=ctx.dek, http=None,
    ) == "succeeded"
    await ctx.rls()

    # The next step is claimed by a worker that then dies: its 60 s lease
    # was taken 2 minutes ago and has run out; it never reports back.
    lost = await executor.claim_step(
        ctx.session, run_id=run_id, dek=ctx.dek, now=now - dt.timedelta(seconds=120)
    )
    await ctx.session.commit()
    assert lost is not None and lost.task_key != first.task_key
    await ctx.rls()
    return lost.task_key


async def test_a_run_whose_worker_dies_mid_step_finishes_once_for_the_user(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient, script: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(worker_module, "get_key_wrapper", lambda: _WRAPPER)
    ctx = await _setup(db_session, supabase_http)
    calls = script({})
    run = await _create(ctx, f"{_Q1} {_Q2}")
    lost_key = await _answer_first_part_and_lose_the_worker_on_the_second(ctx, run.id)

    # The restarted worker's ordinary sweep, no special recovery call.
    await worker_module._sweep_account(
        ctx.session, account_id=ctx.account_id, principal_id=ctx.principal_id
    )
    await ctx.rls()

    run, tasks = await _state(ctx, run.id)
    assert run.state == runs.PUBLISHED
    assert tasks[lost_key].state == "SUCCEEDED"
    assert tasks[lost_key].lease_token == 2  # taken over, not re-run from scratch
    # Each part's operator ran once: the finished part was kept, and the
    # dead worker never produced anything that counted.
    assert sorted(calls.calls) == sorted([_Q1, _Q2])

    messages = await _messages(ctx)
    assert [m.role for m in messages] == ["USER", "ASSISTANT", "ASSISTANT"]
    assert messages[1].content.startswith(f"**Part 1 of 2:** {_Q1}")
    assert messages[2].content.startswith(f"**Part 2 of 2:** {_Q2}")

    await ctx.rls()
    events = await runs.list_events(ctx.session, run_id=run.id)
    await ctx.session.commit()
    assert [e.seq for e in events] == list(range(1, len(events) + 1))
    assert [e.kind for e in events].count("RUN_PUBLISHED") == 1
    finished = next(e for e in events if e.kind == "RUN_PUBLISHED")
    assert finished.detail["message_ids"] == [str(messages[1].id), str(messages[2].id)]


async def test_cancelling_while_the_worker_is_dead_writes_nothing(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient, script: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(worker_module, "get_key_wrapper", lambda: _WRAPPER)
    ctx = await _setup(db_session, supabase_http)
    script({})
    run = await _create(ctx, f"{_Q1} {_Q2}")
    await _answer_first_part_and_lose_the_worker_on_the_second(ctx, run.id)

    await runs.request_cancel(ctx.session, run_id=run.id)
    await ctx.session.commit()
    await ctx.rls()
    await worker_module._sweep_account(
        ctx.session, account_id=ctx.account_id, principal_id=ctx.principal_id
    )
    await ctx.rls()

    run, _ = await _state(ctx, run.id)
    assert run.state == runs.CANCELED
    assert await _messages(ctx) == []
