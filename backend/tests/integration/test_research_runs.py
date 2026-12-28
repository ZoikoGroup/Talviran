"""Plan item 2.1: research runs executed within their limits.

V08 / IX-10: duplicate submission, a lost worker lease and a cancel racing a
commit leave one terminal state and one logical result, and a stale worker
cannot publish.
V09 / AT11: retries, the cost budget, the concurrency cap and the deadline
are enforced, and a run that cannot finish reports exactly which steps did
not, keeping the results that are valid.

Most tests swap the retrieve_evidence operator for a scripted one
(monkeypatch on the OPERATORS registry), because they are about execution,
not answer content. test_a_real_question_runs_through_the_real_operators
uses the real operators end to end.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import uuid
from collections.abc import Mapping
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

import scripts.run_research_worker as worker_module
from app.modules.evidence.models import EvidenceBundle
from app.modules.identity import service as identity_service
from app.modules.policy.models import ActivationRecord, CapabilityStatus
from app.modules.research import service as research_service
from app.modules.research.crypto import DEK_BYTES, LocalKeyWrapper
from app.modules.research.runs import executor
from app.modules.research.runs import operators as ops
from app.modules.research.runs import service as runs
from app.modules.research.runs.plan import STANDARD_LIMITS, OperatorSpec

_PASSWORD = "correct-horse-9"
_WRAPPER = LocalKeyWrapper(b"\x46" * DEK_BYTES, key_name="test/research-runs")


@dataclasses.dataclass
class Ctx:
    session: AsyncSession
    account_id: uuid.UUID
    principal_id: uuid.UUID
    conversation_id: uuid.UUID
    dek: bytes

    async def rls(self) -> None:
        await identity_service.apply_rls_context(
            self.session, account_id=self.account_id, principal_id=self.principal_id
        )


async def _setup(session: AsyncSession, http: httpx.AsyncClient) -> Ctx:
    login = await identity_service.register(
        session, email=f"runs-{uuid.uuid4().hex[:12]}@example.com", password=_PASSWORD, http=http
    )
    await session.commit()
    account_id, principal_id = login.identity.account_id, login.identity.principal_id
    await identity_service.apply_rls_context(
        session, account_id=account_id, principal_id=principal_id
    )
    session.add(
        CapabilityStatus(capability_code="research.answer", jurisdiction_code=None,
                         status="AVAILABLE")
    )
    session.add(
        ActivationRecord(
            jurisdiction_code="GB", operating_entity="Test Entity", status="ACTIVE",
            effective_from=dt.datetime.now(dt.UTC) - dt.timedelta(days=1), effective_to=None,
        )
    )
    await session.flush()
    dek = await research_service.account_dek(session, account_id=account_id, wrapper=_WRAPPER)
    conversation = await research_service.create_conversation(
        session, account_id=account_id, principal_id=principal_id, model="talvrin-go", dek=dek
    )
    await session.commit()
    ctx = Ctx(session, account_id, principal_id, conversation.id, dek)
    await ctx.rls()
    return ctx


async def _create(
    ctx: Ctx, question: str, *, limits: Any = STANDARD_LIMITS, key: str | None = None
) -> runs.ResearchRun:
    run = await runs.create_run(
        ctx.session, account_id=ctx.account_id, principal_id=ctx.principal_id,
        conversation_id=ctx.conversation_id, question=question, dek=ctx.dek,
        idempotency_key=key or f"k-{uuid.uuid4()}", limits=limits,
    )
    await ctx.session.commit()
    await ctx.rls()
    return run


async def _drive(ctx: Ctx, run_id: uuid.UUID, clock: Any = None) -> int:
    kwargs: dict[str, Any] = {} if clock is None else {"clock": clock}
    n = await executor.drive_run(
        ctx.session, run_id=run_id, account_id=ctx.account_id, principal_id=ctx.principal_id,
        dek=ctx.dek, http=None, **kwargs,
    )
    await ctx.rls()
    return n


async def _state(ctx: Ctx, run_id: uuid.UUID) -> tuple[runs.ResearchRun, dict[str, runs.RunTask]]:
    await ctx.rls()
    run = await runs.get_run(ctx.session, run_id=run_id)
    assert run is not None
    tasks = {t.task_key: t for t in await runs.list_tasks(ctx.session, run_id=run_id)}
    await ctx.session.commit()
    await ctx.rls()
    return run, tasks


class Script:
    """A scripted retrieve_evidence: per question, a list of behaviours to
    play in order ("ok", "transient", "fail"), the last one repeating."""

    def __init__(self, behaviours: Mapping[str, list[str]]) -> None:
        self.behaviours = {k: list(v) for k, v in behaviours.items()}
        self.calls: list[str] = []

    async def __call__(
        self, ctx: ops.OperatorContext, inputs: Mapping[str, str],
        upstream: Mapping[str, dict[str, Any]],
    ) -> dict[str, Any]:
        q = inputs["question"]
        self.calls.append(q)
        plan = self.behaviours.get(q, ["ok"])
        action = plan.pop(0) if len(plan) > 1 else plan[0]
        if action == "transient":
            raise ops.TransientOperatorError("busy")
        if action == "fail":
            raise ops.OperatorFailed("SCRIPTED_FAILURE")
        bundle = EvidenceBundle(
            purpose_type="FACTUAL_EXPLANATION", knowledge_time=ctx.now, status="READY"
        )
        ctx.session.add(bundle)
        await ctx.session.flush()
        return {
            "text": f"answer to {q}", "facts": None, "note": None, "unanswered": [],
            "citations": [{"label": "Source", "meta": None, "pill": "CURRENT", "kind": "link",
                           "url": None}],
            "allowed_output_type": "FACTUAL_EXPLANATION",
            "evidence_bundle_id": str(bundle.id),
        }


@pytest.fixture
def script(monkeypatch: pytest.MonkeyPatch) -> Any:
    def install(behaviours: Mapping[str, list[str]]) -> Script:
        s = Script(behaviours)
        spec = OperatorSpec(ops.RETRIEVE_EVIDENCE, 1, required_inputs=frozenset({"question"}))
        monkeypatch.setitem(ops.OPERATORS, (ops.RETRIEVE_EVIDENCE, 1), ops.Operator(spec, s))
        return s

    return install


async def test_a_real_question_runs_through_the_real_operators(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient
) -> None:
    ctx = await _setup(db_session, supabase_http)
    run = await _create(ctx, "should I buy this gilt? hello")
    assert run.state == runs.QUEUED

    await _drive(ctx, run.id)

    run, tasks = await _state(ctx, run.id)
    assert run.state == runs.PUBLISHED
    assert {t.state for t in tasks.values()} == {runs.TASK_SUCCEEDED}
    result = run.result(dek=ctx.dek)
    assert result is not None
    assert [p["outcome"] for p in result["parts"]] == [ops.PART_NO_EVIDENCE] * 2
    assert "can't tell you whether to buy" in result["parts"][0]["answer"]["text"]
    assert result["incomplete_steps"] == []
    # The validation step ran after both parts and cost one unit each: 3.
    assert run.budget_used == 3


async def test_all_parts_answered_publishes(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient, script: Any
) -> None:
    ctx = await _setup(db_session, supabase_http)
    script({})
    run = await _create(ctx, "What is GBP/USD? What is UK inflation?")
    await _drive(ctx, run.id)
    run, tasks = await _state(ctx, run.id)
    assert run.state == runs.PUBLISHED
    result = run.result(dek=ctx.dek)
    assert result is not None
    assert [p["outcome"] for p in result["parts"]] == [ops.PART_ANSWERED] * 2
    assert result["limitations"] == []


async def _messages(ctx: Ctx) -> list[research_service.Message]:
    await ctx.rls()
    messages = await research_service.list_messages(
        ctx.session, conversation_id=ctx.conversation_id, dek=ctx.dek
    )
    await ctx.session.commit()
    await ctx.rls()
    return messages


async def test_a_finished_run_is_written_into_its_chat(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient, script: Any
) -> None:
    """The chat shows a run as its question plus one answer per part, the
    same live and reopened. Each answer keeps its citations and its own
    evidence bundle, so the Evidence panel and export work on it."""
    ctx = await _setup(db_session, supabase_http)
    script({"What is UK inflation?": ["fail"]})
    run = await _create(ctx, "What is GBP/USD? What is UK inflation?")
    await _drive(ctx, run.id)
    run, _ = await _state(ctx, run.id)
    assert run.state == runs.PARTIAL

    messages = await _messages(ctx)
    assert [m.role for m in messages] == ["USER", "ASSISTANT", "ASSISTANT"]
    assert messages[0].content == "What is GBP/USD? What is UK inflation?"
    assert messages[1].content.startswith(
        "**Part 1 of 2:** What is GBP/USD?\n\nanswer to What is GBP/USD?"
    )
    assert '"citations"' in messages[1].content  # the METADATA block
    assert messages[2].content == (
        "**Part 2 of 2:** What is UK inflation?\n\n"
        "Not answered: this step failed, including its retries. "
        "Ask this part again on its own to retry it."
    )

    result = run.result(dek=ctx.dek)
    assert result is not None
    assert result["parts"][0]["message_id"] == str(messages[1].id)
    bundle = await ctx.session.get(
        EvidenceBundle, uuid.UUID(result["parts"][0]["answer"]["evidence_bundle_id"])
    )
    assert bundle is not None
    assert bundle.research_message_id == messages[1].id
    assert bundle.status == "READY"
    # The finish event names exactly the messages written, in part order,
    # so the chat binds this run to them rather than to "the last N" (V20).
    assert await _written_ids(ctx, run.id) == [str(messages[1].id), str(messages[2].id)]


async def _written_ids(ctx: Ctx, run_id: uuid.UUID) -> list[str | None]:
    await ctx.rls()
    events = await runs.list_events(ctx.session, run_id=run_id)
    await ctx.session.commit()
    await ctx.rls()
    finished = [e for e in events if e.kind in ("RUN_PUBLISHED", "RUN_PARTIAL", "RUN_FAILED")]
    assert len(finished) == 1
    return list(finished[0].detail["message_ids"])


async def test_a_failed_run_still_names_the_messages_it_wrote(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient, script: Any
) -> None:
    """A FAILED run stores no result, but it still writes each part's
    limitation into the chat; its finish event names those messages."""
    ctx = await _setup(db_session, supabase_http)
    script({"What is GBP/USD?": ["fail"], "What is UK inflation?": ["fail"]})
    run = await _create(ctx, "What is GBP/USD? What is UK inflation?")
    await _drive(ctx, run.id)
    run, _ = await _state(ctx, run.id)
    assert run.state == runs.FAILED and run.result(dek=ctx.dek) is None
    messages = await _messages(ctx)
    assert [m.role for m in messages] == ["USER", "ASSISTANT", "ASSISTANT"]
    assert await _written_ids(ctx, run.id) == [str(messages[1].id), str(messages[2].id)]


async def test_a_one_part_run_has_no_part_heading(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient, script: Any
) -> None:
    ctx = await _setup(db_session, supabase_http)
    script({})
    run = await _create(ctx, "What is GBP/USD?")
    await _drive(ctx, run.id)
    messages = await _messages(ctx)
    assert messages[1].content.startswith("answer to What is GBP/USD?")


async def test_a_canceled_run_writes_nothing_to_the_chat(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient, script: Any
) -> None:
    ctx = await _setup(db_session, supabase_http)
    script({})
    run = await _create(ctx, "What is GBP/USD? What is UK inflation?")
    await runs.request_cancel(ctx.session, run_id=run.id)
    await ctx.session.commit()
    await ctx.rls()
    await _drive(ctx, run.id)
    assert await _messages(ctx) == []


async def test_a_transient_failure_is_retried_and_counted_in_the_budget(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient, script: Any
) -> None:
    ctx = await _setup(db_session, supabase_http)
    s = script({"What is GBP/USD?": ["transient", "ok"]})
    run = await _create(ctx, "What is GBP/USD?")
    await _drive(ctx, run.id)
    run, tasks = await _state(ctx, run.id)
    assert run.state == runs.PUBLISHED
    assert tasks["part_1"].attempts == 2
    assert s.calls == ["What is GBP/USD?", "What is GBP/USD?"]
    assert run.budget_used == 3  # two attempts plus validation


async def test_retries_stop_at_two_and_the_run_reports_the_unfinished_step(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient, script: Any
) -> None:
    ctx = await _setup(db_session, supabase_http)
    script({"What is GBP/USD?": ["transient"]})
    run = await _create(ctx, "What is GBP/USD? What is UK inflation?")
    await _drive(ctx, run.id)
    run, tasks = await _state(ctx, run.id)

    assert tasks["part_1"].state == runs.TASK_FAILED
    # first attempt + 2 retries, then the run's one repair attempt, never more
    assert tasks["part_1"].attempts == 4
    assert tasks["part_1"].reason_code == executor.RETRIES_EXHAUSTED
    kinds = [e.kind for e in await runs.list_events(ctx.session, run_id=run.id)]
    assert kinds.count("RUN_REPAIR_STARTED") == 1
    assert run.state == runs.PARTIAL
    result = run.result(dek=ctx.dek)
    assert result is not None
    assert result["parts"][0]["outcome"] == "NOT_COMPLETED"
    assert "answer" not in result["parts"][0]
    assert result["parts"][1]["outcome"] == ops.PART_ANSWERED  # the valid part is kept
    assert result["incomplete_steps"] == [
        {"step": "part_1", "operator": "retrieve_evidence", "state": "FAILED",
         "reason_code": "RETRIES_EXHAUSTED"}
    ]
    assert any("What is GBP/USD?" in x for x in result["limitations"])


async def test_the_one_repair_pass_rescues_a_step_that_ran_out_of_retries(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient, script: Any
) -> None:
    """V09 / TAL-GAP-002 §3: once every step has finished, one repair pass
    returns the failed step to work within the original budget; the
    validation step checks again with it, and the run publishes whole."""
    ctx = await _setup(db_session, supabase_http)
    script({"What is GBP/USD?": ["transient", "transient", "transient", "ok"]})
    run = await _create(ctx, "What is GBP/USD? What is UK inflation?")
    await _drive(ctx, run.id)
    run, tasks = await _state(ctx, run.id)

    assert run.state == runs.PUBLISHED
    assert tasks["part_1"].state == runs.TASK_SUCCEEDED
    assert tasks["part_1"].attempts == 4
    assert tasks["validate"].state == runs.TASK_SUCCEEDED
    assert tasks["validate"].attempts == 2  # checked once without part 1, then with it
    # part_1: 4 attempts, part_2: 1, validate: 2 - all inside the same 40 units
    assert run.budget_used == 7
    result = run.result(dek=ctx.dek)
    assert result is not None
    assert [p["outcome"] for p in result["parts"]] == [ops.PART_ANSWERED] * 2
    events = await runs.list_events(ctx.session, run_id=run.id)
    repair = [e for e in events if e.kind == "RUN_REPAIR_STARTED"]
    assert [e.detail for e in repair] == [{"steps": ["part_1"], "waiting": ["validate"]}]
    assert [e.detail["step"] for e in events if e.kind == "STEP_REPAIR_SCHEDULED"] == ["part_1"]
    texts = [m.content for m in await _messages(ctx)]
    assert len(texts) == 3 and "Not answered" not in texts[1]


async def test_a_step_that_failed_for_good_is_not_repaired(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient, script: Any
) -> None:
    """A deterministic failure would fail the same way again, and a repair
    the remaining budget cannot pay for is not started."""
    ctx = await _setup(db_session, supabase_http)
    script({"What is GBP/USD?": ["fail"], "What is UK inflation?": ["transient"]})
    tight = dataclasses.replace(STANDARD_LIMITS, budget_units=5)
    run = await _create(ctx, "What is GBP/USD? What is UK inflation?", limits=tight)
    await _drive(ctx, run.id)
    run, tasks = await _state(ctx, run.id)

    assert tasks["part_1"].attempts == 1
    assert tasks["part_1"].reason_code == "SCRIPTED_FAILURE"
    # part_2 used 3 units, part_1 1 and validation 1: nothing left to repair with
    assert tasks["part_2"].attempts == 3
    assert tasks["part_2"].reason_code == executor.RETRIES_EXHAUSTED
    assert run.budget_used == 5
    events = await runs.list_events(ctx.session, run_id=run.id)
    assert not [e for e in events if e.kind == "RUN_REPAIR_STARTED"]
    assert run.state == runs.FAILED


async def test_a_permanent_failure_is_not_retried(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient, script: Any
) -> None:
    ctx = await _setup(db_session, supabase_http)
    script({"What is GBP/USD?": ["fail"]})
    run = await _create(ctx, "What is GBP/USD? What is UK inflation?")
    await _drive(ctx, run.id)
    run, tasks = await _state(ctx, run.id)
    assert tasks["part_1"].attempts == 1
    assert tasks["part_1"].reason_code == "SCRIPTED_FAILURE"
    assert run.state == runs.PARTIAL


async def test_nothing_publishable_fails_the_run_without_a_result(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient, script: Any
) -> None:
    ctx = await _setup(db_session, supabase_http)
    script({"What is GBP/USD?": ["fail"]})
    run = await _create(ctx, "What is GBP/USD?")
    await _drive(ctx, run.id)
    run, _ = await _state(ctx, run.id)
    assert run.state == runs.FAILED
    assert run.reason_code == executor.NO_VALID_RESULT
    assert run.result(dek=ctx.dek) is None


async def test_the_budget_caps_retries_and_blocks_what_it_cannot_pay_for(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient, script: Any
) -> None:
    ctx = await _setup(db_session, supabase_http)
    script({"What is GBP/USD?": ["transient"]})
    tight = dataclasses.replace(STANDARD_LIMITS, budget_units=4)
    run = await _create(ctx, "What is GBP/USD? What is UK inflation?", limits=tight)
    await _drive(ctx, run.id)
    run, tasks = await _state(ctx, run.id)

    assert run.budget_used <= run.budget_units == 4
    blocked = [t for t in tasks.values() if t.reason_code == executor.BUDGET_EXCEEDED]
    assert blocked, "something must have been stopped by the budget"
    assert run.state in (runs.PARTIAL, runs.FAILED)


async def test_the_deadline_cancels_unfinished_steps_and_keeps_finished_ones(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient, script: Any
) -> None:
    ctx = await _setup(db_session, supabase_http)
    script({})
    run = await _create(ctx, "What is GBP/USD? What is UK inflation?")
    t0 = dt.datetime.now(dt.UTC)

    # Start the run and finish one step at t0.
    claim = await executor.claim_step(ctx.session, run_id=run.id, dek=ctx.dek, now=t0)
    await ctx.session.commit()
    assert claim is not None
    await ctx.rls()
    assert await executor.execute_claim(
        ctx.session, claim=claim, account_id=ctx.account_id, principal_id=ctx.principal_id,
        dek=ctx.dek, http=None, clock=lambda: t0,
    ) == "succeeded"

    # Every later worker wakes up after the 180 s deadline.
    late = t0 + dt.timedelta(seconds=181)
    await ctx.rls()
    await _drive(ctx, run.id, clock=lambda: late)
    run, tasks = await _state(ctx, run.id)

    assert tasks["part_1"].state == runs.TASK_SUCCEEDED
    assert tasks["part_2"].state == runs.TASK_CANCELED
    assert tasks["part_2"].reason_code == executor.DEADLINE_EXCEEDED
    assert tasks["validate"].reason_code == executor.DEADLINE_EXCEEDED
    assert run.state == runs.PARTIAL
    result = run.result(dek=ctx.dek)
    assert result is not None
    assert result["parts"][0]["outcome"] == ops.PART_ANSWERED
    assert result["parts"][1]["outcome"] == "NOT_COMPLETED"


async def test_a_worker_whose_lease_expired_cannot_publish(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient, script: Any
) -> None:
    ctx = await _setup(db_session, supabase_http)
    script({})
    run = await _create(ctx, "What is GBP/USD?")
    t0 = dt.datetime.now(dt.UTC)

    stale = await executor.claim_step(ctx.session, run_id=run.id, dek=ctx.dek, now=t0)
    await ctx.session.commit()
    assert stale is not None and stale.lease_token == 1

    # Worker A goes quiet past its 60 s lease; worker B takes the step over.
    await ctx.rls()
    later = t0 + dt.timedelta(seconds=61)
    fresh = await executor.claim_step(ctx.session, run_id=run.id, dek=ctx.dek, now=later)
    await ctx.session.commit()
    assert fresh is not None and fresh.task_key == stale.task_key
    assert fresh.lease_token == 2 and fresh.attempt == 2

    # A finally finishes: its commit is refused and its writes rolled back.
    await ctx.rls()
    assert await executor.execute_claim(
        ctx.session, claim=stale, account_id=ctx.account_id, principal_id=ctx.principal_id,
        dek=ctx.dek, http=None, clock=lambda: later,
    ) == "stale"
    await ctx.rls()
    assert await executor.execute_claim(
        ctx.session, claim=fresh, account_id=ctx.account_id, principal_id=ctx.principal_id,
        dek=ctx.dek, http=None, clock=lambda: later,
    ) == "succeeded"
    await ctx.rls()
    await _drive(ctx, run.id, clock=lambda: later)

    run, tasks = await _state(ctx, run.id)
    assert run.state == runs.PUBLISHED
    assert tasks["part_1"].lease_token == 2
    events = await runs.list_events(ctx.session, run_id=run.id)
    assert [e.kind for e in events].count("STEP_SUCCEEDED") == 2  # part_1 once, validate once


async def test_cancel_racing_a_commit_leaves_one_truthful_terminal_state(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient, script: Any
) -> None:
    ctx = await _setup(db_session, supabase_http)
    script({})
    run = await _create(ctx, "What is GBP/USD? What is UK inflation?")
    now = dt.datetime.now(dt.UTC)
    claim = await executor.claim_step(ctx.session, run_id=run.id, dek=ctx.dek, now=now)
    await ctx.session.commit()
    assert claim is not None

    await ctx.rls()
    assert await runs.request_cancel(ctx.session, run_id=run.id) == runs.CANCELED
    await ctx.session.commit()

    # The in-flight step finishes after the cancel committed: refused.
    await ctx.rls()
    assert await executor.execute_claim(
        ctx.session, claim=claim, account_id=ctx.account_id, principal_id=ctx.principal_id,
        dek=ctx.dek, http=None, clock=lambda: now,
    ) == "stale"
    await ctx.rls()
    assert await _drive(ctx, run.id) == 0  # nothing more is ever dispatched

    run, tasks = await _state(ctx, run.id)
    assert run.state == runs.CANCELED
    assert run.result(dek=ctx.dek) is None
    assert {t.state for t in tasks.values()} == {runs.TASK_CANCELED}
    # Cancelling again is idempotent and reports the same real state.
    assert await runs.request_cancel(ctx.session, run_id=run.id) == runs.CANCELED
    await ctx.session.rollback()


async def test_cancelling_a_published_run_does_not_relabel_it(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient, script: Any
) -> None:
    ctx = await _setup(db_session, supabase_http)
    script({})
    run = await _create(ctx, "What is GBP/USD?")
    await _drive(ctx, run.id)
    assert await runs.request_cancel(ctx.session, run_id=run.id) == runs.PUBLISHED
    await ctx.session.commit()
    run, _ = await _state(ctx, run.id)
    assert run.state == runs.PUBLISHED and run.result(dek=ctx.dek) is not None


async def test_no_more_than_three_steps_are_leased_at_once(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient, script: Any
) -> None:
    ctx = await _setup(db_session, supabase_http)
    script({})
    run = await _create(ctx, "one one?\ntwo two?\nthree three?\nfour four?")
    now = dt.datetime.now(dt.UTC)
    claims = []
    for _ in range(4):
        await ctx.rls()
        claims.append(await executor.claim_step(ctx.session, run_id=run.id, dek=ctx.dek, now=now))
        await ctx.session.commit()
    assert [c is not None for c in claims] == [True, True, True, False]


async def test_a_plan_that_breaks_the_limits_never_runs(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient, script: Any
) -> None:
    ctx = await _setup(db_session, supabase_http)
    s = script({})
    run = await _create(ctx, "\n".join(f"question number {i}" for i in range(30)))
    assert run.state == runs.FAILED
    assert run.reason_code == "PLAN_TOO_LARGE"
    await _drive(ctx, run.id)
    _, tasks = await _state(ctx, run.id)
    assert tasks == {}
    assert s.calls == []


async def test_a_withdrawn_or_missing_source_is_withheld_at_publication(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = await _setup(db_session, supabase_http)

    async def missing_bundle(
        c: ops.OperatorContext, inputs: Mapping[str, str], upstream: Mapping[str, Any]
    ) -> dict[str, Any]:
        return {"text": "x", "facts": None, "note": None, "unanswered": [],
                "citations": [{"label": "s"}], "allowed_output_type": "FACTUAL_EXPLANATION",
                "evidence_bundle_id": str(uuid.uuid4())}

    spec = OperatorSpec(ops.RETRIEVE_EVIDENCE, 1, required_inputs=frozenset({"question"}))
    monkeypatch.setitem(
        ops.OPERATORS, (ops.RETRIEVE_EVIDENCE, 1), ops.Operator(spec, missing_bundle)
    )
    run = await _create(ctx, "What is GBP/USD?")
    await _drive(ctx, run.id)
    run, _ = await _state(ctx, run.id)
    assert run.state == runs.FAILED  # the only part was withheld: nothing to publish
    assert run.reason_code == executor.NO_VALID_RESULT


async def test_duplicate_submission_returns_the_same_run(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient
) -> None:
    ctx = await _setup(db_session, supabase_http)
    first = await _create(ctx, "What is GBP/USD?", key="same-key")
    again = await _create(ctx, "What is GBP/USD?", key="same-key")
    assert again.id == first.id
    with pytest.raises(runs.IdempotencyConflict):
        await _create(ctx, "something else", key="same-key")
    await ctx.session.rollback()


async def test_events_are_numbered_without_gaps(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient, script: Any
) -> None:
    ctx = await _setup(db_session, supabase_http)
    script({})
    run = await _create(ctx, "What is GBP/USD? What is UK inflation?")
    await _drive(ctx, run.id)
    run, _ = await _state(ctx, run.id)
    events = await runs.list_events(ctx.session, run_id=run.id)
    assert [e.seq for e in events] == list(range(1, run.last_event_seq + 1))
    kinds = [e.kind for e in events]
    assert kinds[:4] == ["RUN_RECEIVED", "RUN_PLANNED", "RUN_QUEUED", "RUN_STARTED"]
    assert kinds[-1] == "RUN_PUBLISHED"
    assert all("GBP" not in str(e.detail) for e in events)  # no question text in events
    tail = await runs.list_events(ctx.session, run_id=run.id, after_seq=run.last_event_seq - 1)
    assert [e.kind for e in tail] == ["RUN_PUBLISHED"]
    await ctx.session.commit()


async def test_the_research_worker_drives_runs(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient, script: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(worker_module, "get_key_wrapper", lambda: _WRAPPER)
    ctx = await _setup(db_session, supabase_http)
    script({})
    run = await _create(ctx, "What is GBP/USD? What is UK inflation?")
    processed = await worker_module._sweep_account(
        ctx.session, account_id=ctx.account_id, principal_id=ctx.principal_id
    )
    assert processed == 3
    run, _ = await _state(ctx, run.id)
    assert run.state == runs.PUBLISHED
