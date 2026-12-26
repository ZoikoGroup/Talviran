"""Executes a research run's plan within its limits (TAL-GAP-002 §3-4, V08-V09).

One step at a time per call, in three transactions:

1. claim_step   locks the run, tidies its state (see _reconcile), then
                leases one READY step: attempts + 1, lease_token + 1, and
                the step's cost reserved from the run's budget before it
                starts. Commit.
2. the operator runs in a new transaction. Its own writes (an evidence
   bundle, say) stay uncommitted until step 3.
3. complete_step locks the run again and commits the output only if the
                run is still RUNNING, inside its deadline, and the step is
                still LEASED with the same lease_token. Otherwise the caller
                rolls everything back: a worker whose lease expired, or a
                step canceled or timed out meanwhile, cannot publish late.
   fail_step    (after a rollback) puts a transient failure back to READY
                while attempts remain, otherwise marks the step FAILED.

_reconcile, run under the lock before every claim:

- an expired lease goes back to READY if attempts remain, else FAILED;
- past the deadline, every unfinished step is CANCELED (DEADLINE_EXCEEDED)
  and the run finishes with what it has;
- a PENDING step becomes READY once its dependencies allow, or BLOCKED
  (DEPENDENCY_FAILED) when a required one failed;
- a READY step whose cost no longer fits the budget is BLOCKED
  (BUDGET_EXCEEDED): the budget only ever shrinks, so it never would.
- once every step is finished, the run gets its one repair pass if a
  step failed for a reason a second try could cure (see _repair), and is
  otherwise published (see _finalize).

Limits are enforced at claim time from the run row, which was fixed from
the server's limits profile when the run was created: no request or plan
can raise them. drive_run executes steps one after another in this worker;
max_concurrency caps how many steps all workers together hold at once.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.identity.service import apply_rls_context
from app.modules.research.runs import service as runs
from app.modules.research.runs.operators import (
    ANSWER_OPERATORS,
    INSTRUMENT_AMBIGUOUS,
    INSTRUMENT_NOT_FOUND,
    OPERATORS,
    PART_ANSWERED,
    PART_NO_EVIDENCE,
    SHOCK_VALUE_INVALID,
    VALIDATE_PUBLICATION,
    OperatorContext,
    OperatorFailed,
    TransientOperatorError,
    check_parts,
)
from app.modules.research.runs.plan import STANDARD_LIMITS
from app.modules.research.runs.transcript import write_transcript

logger = logging.getLogger(__name__)

DEADLINE_EXCEEDED = "DEADLINE_EXCEEDED"
BUDGET_EXCEEDED = "BUDGET_EXCEEDED"
DEPENDENCY_FAILED = "DEPENDENCY_FAILED"
LEASE_EXPIRED = "LEASE_EXPIRED"
RETRIES_EXHAUSTED = "RETRIES_EXHAUSTED"
OPERATOR_ERROR = "OPERATOR_ERROR"
OPERATOR_TIMEOUT = "OPERATOR_TIMEOUT"
TRANSIENT_ERROR = "TRANSIENT_ERROR"
NO_VALID_RESULT = "NO_VALID_RESULT"
RESULT_SCHEMA_VERSION = 1

Clock = Callable[[], dt.datetime]


def _utcnow() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


@dataclass(frozen=True)
class Claim:
    run_id: uuid.UUID
    task_id: uuid.UUID
    task_key: str
    operator_id: str
    operator_version: int
    lease_token: int
    attempt: int
    inputs: dict[str, str]
    upstream: dict[str, dict[str, Any]]
    deadline_at: dt.datetime


async def claim_step(
    session: AsyncSession, *, run_id: uuid.UUID, dek: bytes, now: dt.datetime
) -> Claim | None:
    """None when there is nothing this worker can start now: the run is
    finished, every remaining step is waiting on another, or the run is at
    its concurrency limit. Does not commit."""
    run = await runs.lock_run(session, run_id=run_id)
    if run is None or run.state in runs.TERMINAL_STATES:
        return None
    if run.state in (runs.RECEIVED, runs.PLANNED):
        # Not planned yet (planning.plan_received_run does that): with no
        # steps, reconciling would wrongly finish the run.
        return None
    if run.state == runs.QUEUED:
        await session.execute(
            text(
                "UPDATE research.research_run SET state = :state, started_at = :now, "
                "deadline_at = :deadline WHERE id = :id"
            ),
            {
                "state": runs.RUNNING,
                "now": now,
                "deadline": now + dt.timedelta(seconds=run.deadline_seconds),
                "id": run_id,
            },
        )
        await runs.append_event(session, run_id=run_id, kind="RUN_STARTED")
        run = await runs.lock_run(session, run_id=run_id)
        assert run is not None

    tasks = await _reconcile(session, run=run, dek=dek, now=now)
    if tasks is None:
        return None

    leased = sum(1 for t in tasks if t.state == runs.TASK_LEASED)
    if leased >= run.max_concurrency:
        return None
    ready = [t for t in tasks if t.state == runs.TASK_READY]
    if not ready:
        return None
    task = ready[0]
    lease_seconds = STANDARD_LIMITS.lease_seconds
    row = (
        await session.execute(
            text(
                "UPDATE research.research_run_task SET state = :leased, "
                "attempts = attempts + 1, lease_token = lease_token + 1, "
                "lease_expires_at = :expires, started_at = COALESCE(started_at, :now), "
                "reason_code = NULL "
                "WHERE id = :id AND state = :ready RETURNING lease_token, attempts"
            ),
            {
                "leased": runs.TASK_LEASED,
                "expires": now + dt.timedelta(seconds=lease_seconds),
                "now": now,
                "id": task.id,
                "ready": runs.TASK_READY,
            },
        )
    ).one()
    await session.execute(
        text(
            "UPDATE research.research_run SET budget_used = budget_used + :cost WHERE id = :id"
        ),
        {"cost": task.cost_units, "id": run_id},
    )
    await runs.append_event(
        session,
        run_id=run_id,
        kind="STEP_STARTED",
        detail={"step": task.task_key, "attempt": row.attempts, "cost_units": task.cost_units},
    )

    by_key = {t.task_key: t for t in tasks}
    upstream: dict[str, dict[str, Any]] = {}
    for dep in task.depends_on:
        dep_task = by_key[dep]
        if dep_task.state == runs.TASK_SUCCEEDED:
            output = dep_task.output(dek=dek, conversation_id=run.conversation_id)
            if output is not None:
                upstream[dep] = output
    assert run.deadline_at is not None
    return Claim(
        run_id=run_id,
        task_id=task.id,
        task_key=task.task_key,
        operator_id=task.operator_id,
        operator_version=task.operator_version,
        lease_token=int(row.lease_token),
        attempt=int(row.attempts),
        inputs=task.inputs(dek=dek, conversation_id=run.conversation_id),
        upstream=upstream,
        deadline_at=run.deadline_at,
    )


async def _reconcile(
    session: AsyncSession, *, run: runs.ResearchRun, dek: bytes, now: dt.datetime
) -> list[runs.RunTask] | None:
    """Applies expiry, deadline, dependency and budget rules. Returns the
    current steps, or None once the run has finished."""
    tasks = await runs.list_tasks(session, run_id=run.id)

    for task in tasks:
        if (
            task.state == runs.TASK_LEASED
            and task.lease_expires_at is not None
            and task.lease_expires_at <= now
        ):
            if task.attempts < task.max_attempts:
                await runs.set_task_state(
                    session, task=task, state=runs.TASK_READY, reason_code=LEASE_EXPIRED,
                    event_kind="STEP_RETRY_SCHEDULED",
                )
            else:
                await runs.set_task_state(
                    session, task=task, state=runs.TASK_FAILED, reason_code=LEASE_EXPIRED,
                    event_kind="STEP_FAILED",
                )

    if run.deadline_at is not None and now >= run.deadline_at:
        for task in await runs.list_tasks(session, run_id=run.id):
            if task.state not in runs.TASK_TERMINAL:
                await runs.set_task_state(
                    session, task=task, state=runs.TASK_CANCELED,
                    reason_code=DEADLINE_EXCEEDED, event_kind="STEP_CANCELED",
                )
        await _finalize(session, run=run, dek=dek)
        return None

    # Promotions can cascade (a BLOCKED step blocks its own dependants), so
    # repeat until nothing changes. At most max_steps passes.
    changed = True
    while changed:
        changed = False
        tasks = await runs.list_tasks(session, run_id=run.id)
        by_key = {t.task_key: t for t in tasks}
        for task in tasks:
            if task.state != runs.TASK_PENDING:
                continue
            dep_states = [by_key[d].state for d in task.depends_on]
            if task.dependencies_optional:
                if all(s in runs.TASK_TERMINAL for s in dep_states):
                    await runs.set_task_state(
                        session, task=task, state=runs.TASK_READY, reason_code=None,
                        event_kind="STEP_READY",
                    )
                    changed = True
            elif any(s in runs.TASK_TERMINAL - {runs.TASK_SUCCEEDED} for s in dep_states):
                await runs.set_task_state(
                    session, task=task, state=runs.TASK_BLOCKED,
                    reason_code=DEPENDENCY_FAILED, event_kind="STEP_BLOCKED",
                )
                changed = True
            elif all(s == runs.TASK_SUCCEEDED for s in dep_states):
                await runs.set_task_state(
                    session, task=task, state=runs.TASK_READY, reason_code=None,
                    event_kind="STEP_READY",
                )
                changed = True

        remaining_budget = run.budget_units - run.budget_used
        for task in tasks:
            if task.state == runs.TASK_READY and task.cost_units > remaining_budget:
                await runs.set_task_state(
                    session, task=task, state=runs.TASK_BLOCKED,
                    reason_code=BUDGET_EXCEEDED, event_kind="STEP_BLOCKED",
                )
                changed = True

    tasks = await runs.list_tasks(session, run_id=run.id)
    if all(t.state in runs.TASK_TERMINAL for t in tasks):
        if await _repair(session, run=run, tasks=tasks):
            return await runs.list_tasks(session, run_id=run.id)
        await _finalize(session, run=run, dek=dek)
        return None
    return tasks


#: Failures a second try could cure: time ran out, the worker lost its
#: lease, or a transient error outlasted the step's retries. A step that
#: failed deterministically (an identifier not found, an operator bug) would
#: fail the same way again, so it is never repaired.
REPAIRABLE_REASONS = frozenset({
    RETRIES_EXHAUSTED, LEASE_EXPIRED, OPERATOR_TIMEOUT, TRANSIENT_ERROR,
})


async def _repair(
    session: AsyncSession, *, run: runs.ResearchRun, tasks: list[runs.RunTask]
) -> bool:
    """The run's one repair pass (TAL-GAP-002 §3: "one repair pass may
    return failed tasks to RUNNING within the original budget"; V09).

    Once every step has finished, inside the deadline, and only once per
    run: each step that FAILED for a REPAIRABLE_REASONS reason gets one
    more attempt (READY, max_attempts raised by one), and every step that
    waits on it, directly or not, goes back to PENDING: those it blocked,
    and the validation step that already checked without it. Steps that
    succeeded otherwise keep their results.

    Only if the remaining budget covers one attempt of every repaired step:
    the budget is never raised, and a repair that could not run would only
    turn the real reason (retries used up) into BUDGET_EXCEEDED. Returns
    whether a repair started. Does not commit."""
    failed = [
        t for t in tasks
        if t.state == runs.TASK_FAILED and t.reason_code in REPAIRABLE_REASONS
    ]
    if not failed or await runs.has_event(session, run_id=run.id, kind="RUN_REPAIR_STARTED"):
        return False
    if sum(t.cost_units for t in failed) > run.budget_units - run.budget_used:
        return False

    repaired = {t.task_key for t in failed}
    waiting: set[str] = set()
    changed = True
    while changed:
        changed = False
        for task in tasks:
            if task.task_key in repaired or task.task_key in waiting:
                continue
            if not repaired.union(waiting).intersection(task.depends_on):
                continue
            blocked = task.state == runs.TASK_BLOCKED and task.reason_code == DEPENDENCY_FAILED
            rechecks = task.state == runs.TASK_SUCCEEDED and task.dependencies_optional
            if blocked or rechecks:
                waiting.add(task.task_key)
                changed = True

    await runs.append_event(
        session, run_id=run.id, kind="RUN_REPAIR_STARTED",
        detail={"steps": sorted(repaired), "waiting": sorted(waiting)},
    )
    for task in failed:
        await session.execute(
            text(
                "UPDATE research.research_run_task SET max_attempts = attempts + 1, "
                "finished_at = NULL WHERE id = :id"
            ),
            {"id": task.id},
        )
        await runs.set_task_state(
            session, task=task, state=runs.TASK_READY, reason_code=None,
            event_kind="STEP_REPAIR_SCHEDULED",
        )
    for task in tasks:
        if task.task_key in waiting:
            await session.execute(
                text("UPDATE research.research_run_task SET finished_at = NULL WHERE id = :id"),
                {"id": task.id},
            )
            await runs.set_task_state(
                session, task=task, state=runs.TASK_PENDING, reason_code=None,
                event_kind="STEP_PENDING",
            )
    return True


async def _finalize(session: AsyncSession, *, run: runs.ResearchRun, dek: bytes) -> None:
    """Publishes the run from whatever succeeded. The publication check
    (check_parts) runs again here, under the run lock, whatever the
    validate step said earlier: rights may have changed since, and a run
    that hit its deadline may never have reached validation at all.

    PUBLISHED  every step succeeded and every part is answered or honestly
               reports no data;
    PARTIAL    something is publishable, but a step did not finish or a
               part was withheld/uncited: those are listed, never hidden;
    FAILED     nothing publishable (NO_VALID_RESULT), or every step failed.
    """
    tasks = await runs.list_tasks(session, run_id=run.id)
    by_key = {t.task_key: t for t in tasks}
    retrieve = [t for t in tasks if t.operator_id in ANSWER_OPERATORS]
    outputs = {
        t.task_key: out
        for t in retrieve
        if t.state == runs.TASK_SUCCEEDED
        and (out := t.output(dek=dek, conversation_id=run.conversation_id)) is not None
    }
    outcome = await check_parts(session, outputs)

    parts: list[dict[str, Any]] = []
    for task in retrieve:
        question = task.inputs(dek=dek, conversation_id=run.conversation_id)["question"]
        disposition = outcome.get(task.task_key)
        part: dict[str, Any] = {"step": task.task_key, "question": question}
        if disposition is None:
            part["outcome"] = "NOT_COMPLETED"
            part["reason_code"] = task.reason_code
            if task.reason_code == DEPENDENCY_FAILED:
                part["upstream_reason_code"] = _root_failure(task, by_key)
        else:
            part["outcome"] = disposition
            if disposition in (PART_ANSWERED, PART_NO_EVIDENCE):
                part["answer"] = outputs[task.task_key]
        parts.append(part)

    incomplete = [
        {
            "step": t.task_key,
            "operator": t.operator_id,
            "state": t.state,
            "reason_code": t.reason_code,
        }
        for t in tasks
        if t.state != runs.TASK_SUCCEEDED
    ]
    limitations = [_limitation_text(p) for p in parts if p["outcome"] not in (PART_ANSWERED,)]
    validation_step = next((t for t in tasks if t.operator_id == VALIDATE_PUBLICATION), None)
    if validation_step is not None and validation_step.state != runs.TASK_SUCCEEDED:
        limitations.append(
            "The validation step did not finish; every part shown was still checked "
            "for source permissions and citations when this result was published."
        )

    publishable = [p for p in parts if p["outcome"] in (PART_ANSWERED, PART_NO_EVIDENCE)]
    if not publishable:
        state, reason = runs.FAILED, NO_VALID_RESULT
    elif not incomplete and len(publishable) == len(parts):
        state, reason = runs.PUBLISHED, None
    else:
        state, reason = runs.PARTIAL, None

    await write_transcript(
        session,
        account_id=run.account_id,
        conversation_id=run.conversation_id,
        question=run.question(dek=dek),
        parts=parts,
        limitation_text={p["step"]: _part_unavailable_text(p) for p in parts},
        dek=dek,
    )

    result = None
    if state != runs.FAILED:
        result = runs.encrypt_json(
            dek,
            {
                "schema_version": RESULT_SCHEMA_VERSION,
                "parts": parts,
                "incomplete_steps": incomplete,
                "limitations": [x for x in limitations if x],
            },
            conversation_id=run.conversation_id,
        )
    await runs.finish_run(
        session,
        run_id=run.id,
        state=state,
        reason_code=reason,
        encrypted_result=result,
        detail={
            "parts": len(parts),
            "answered": sum(1 for p in parts if p["outcome"] == PART_ANSWERED),
            "incomplete_steps": [i["step"] for i in incomplete],
            # The chat messages this run wrote, one per part in order (None
            # where the conversation was gone): the client shows exactly
            # these, never "the last N messages" of the chat (V20).
            "message_ids": [p.get("message_id") for p in parts],
        },
    )


_NOT_COMPLETED_REASONS = {
    DEADLINE_EXCEEDED: "the research run reached its time limit first",
    BUDGET_EXCEEDED: "the research run's cost budget ran out first",
    DEPENDENCY_FAILED: "a step it depends on failed",
    INSTRUMENT_NOT_FOUND: "the instrument it names was not found in Talvrin's coverage",
    INSTRUMENT_AMBIGUOUS: (
        "the instrument it names matches more than one listing; ask again with its "
        "exchange-qualified ticker or ISIN"
    ),
    SHOCK_VALUE_INVALID: "the size of the change it asks about is not a number",
}


def _root_failure(task: runs.RunTask, by_key: dict[str, runs.RunTask]) -> str | None:
    """Why a step was skipped: the reason of the first dependency, followed
    back through skipped steps, that actually failed or was stopped."""
    seen: set[str] = set()
    current = task
    while current.task_key not in seen:
        seen.add(current.task_key)
        failed = [
            by_key[d]
            for d in current.depends_on
            if d in by_key and by_key[d].state in runs.TASK_TERMINAL - {runs.TASK_SUCCEEDED}
        ]
        if not failed:
            return None
        if failed[0].reason_code != DEPENDENCY_FAILED:
            return failed[0].reason_code
        current = failed[0]
    return None


def _part_unavailable_text(part: dict[str, Any]) -> str:
    """What the chat shows for a part that has no answer to show. The part's
    question is already in the message heading."""
    outcome = part["outcome"]
    if outcome == "WITHHELD":
        return "Not shown: a source no longer allows its data to be displayed."
    if outcome == "UNCITED":
        return "Not shown: the answer did not cite its source."
    code = part.get("upstream_reason_code") or part.get("reason_code") or ""
    reason = _NOT_COMPLETED_REASONS.get(code)
    if reason is None:
        reason = (
            "a step it depends on failed"
            if part.get("reason_code") == DEPENDENCY_FAILED
            else "this step failed, including its retries"
        )
    return f"Not answered: {reason}. Ask this part again on its own to retry it."


def _limitation_text(part: dict[str, Any]) -> str:
    q = part["question"]
    outcome = part["outcome"]
    if outcome == PART_NO_EVIDENCE:
        return f'"{q}": the reply to this part cites no source data.'
    if outcome == "WITHHELD":
        return f'"{q}": not shown, because a source no longer allows its data to be displayed.'
    if outcome == "UNCITED":
        return f'"{q}": not shown, because the answer did not cite its source.'
    reason = part.get("upstream_reason_code") or part.get("reason_code") or "not completed"
    return f'"{q}": not answered ({reason}).'


async def complete_step(
    session: AsyncSession, *, claim: Claim, output: dict[str, Any], dek: bytes, now: dt.datetime
) -> bool:
    """Commits nothing itself; returns False if the caller must roll back
    (stale lease, canceled step, finished run or passed deadline)."""
    run = await runs.lock_run(session, run_id=claim.run_id)
    if run is None or run.state != runs.RUNNING:
        return False
    if run.deadline_at is not None and now >= run.deadline_at:
        return False
    updated = (
        await session.execute(
            text(
                "UPDATE research.research_run_task SET state = :done, encrypted_output = :out, "
                "lease_expires_at = NULL, finished_at = now() "
                "WHERE id = :id AND state = :leased AND lease_token = :token RETURNING id"
            ),
            {
                "done": runs.TASK_SUCCEEDED,
                "out": runs.encrypt_json(dek, output, conversation_id=run.conversation_id),
                "id": claim.task_id,
                "leased": runs.TASK_LEASED,
                "token": claim.lease_token,
            },
        )
    ).first()
    if updated is None:
        return False
    await runs.append_event(
        session, run_id=claim.run_id, kind="STEP_SUCCEEDED",
        detail={"step": claim.task_key, "attempt": claim.attempt},
    )
    return True


async def fail_step(
    session: AsyncSession, *, claim: Claim, transient: bool, reason_code: str
) -> None:
    """Records a failed attempt, if this worker still holds the lease."""
    run = await runs.lock_run(session, run_id=claim.run_id)
    if run is None or run.state != runs.RUNNING:
        return
    task = next(
        (t for t in await runs.list_tasks(session, run_id=claim.run_id) if t.id == claim.task_id),
        None,
    )
    if task is None or task.state != runs.TASK_LEASED or task.lease_token != claim.lease_token:
        return
    if transient and task.attempts < task.max_attempts:
        await runs.set_task_state(
            session, task=task, state=runs.TASK_READY, reason_code=reason_code,
            event_kind="STEP_RETRY_SCHEDULED",
        )
    else:
        await runs.set_task_state(
            session, task=task, state=runs.TASK_FAILED,
            reason_code=RETRIES_EXHAUSTED if transient else reason_code,
            event_kind="STEP_FAILED",
        )


async def execute_claim(
    session: AsyncSession,
    *,
    claim: Claim,
    account_id: uuid.UUID,
    principal_id: uuid.UUID,
    dek: bytes,
    http: httpx.AsyncClient | None,
    clock: Clock = _utcnow,
) -> str:
    """Runs one claimed step and records the outcome. Returns "succeeded",
    "stale" (rolled back: lease lost, step canceled or deadline passed),
    "retry" or "failed"."""
    operator = OPERATORS[(claim.operator_id, claim.operator_version)]
    started = clock()
    timeout = max(
        0.0,
        min(
            float(STANDARD_LIMITS.lease_seconds),
            (claim.deadline_at - started).total_seconds(),
        ),
    )
    ctx = OperatorContext(
        session=session, account_id=account_id, principal_id=principal_id, http=http,
        now=started,
    )
    transient: bool
    reason: str
    try:
        output = await asyncio.wait_for(operator.run(ctx, claim.inputs, claim.upstream), timeout)
    except TimeoutError:
        transient, reason = True, OPERATOR_TIMEOUT
    except (TransientOperatorError, OperationalError, httpx.TransportError):
        transient, reason = True, TRANSIENT_ERROR
    except OperatorFailed as exc:
        transient, reason = False, exc.reason_code
    except DBAPIError:
        transient, reason = True, TRANSIENT_ERROR
    except Exception:  # noqa: BLE001 - one bad step must not crash the worker
        logger.exception("research run %s step %s failed", claim.run_id, claim.task_key)
        transient, reason = False, OPERATOR_ERROR
    else:
        if await complete_step(session, claim=claim, output=output, dek=dek, now=clock()):
            await session.commit()
            return "succeeded"
        await session.rollback()
        return "stale"

    await session.rollback()
    await apply_rls_context(session, account_id=account_id, principal_id=principal_id)
    await fail_step(session, claim=claim, transient=transient, reason_code=reason)
    await session.commit()
    return "retry" if transient else "failed"


async def drive_run(
    session: AsyncSession,
    *,
    run_id: uuid.UUID,
    account_id: uuid.UUID,
    principal_id: uuid.UUID,
    dek: bytes,
    http: httpx.AsyncClient | None,
    clock: Clock = _utcnow,
) -> int:
    """Claims and executes steps until none can start. Returns the number of
    step attempts made. Safe to call from several workers at once."""
    attempts = 0
    while True:
        await apply_rls_context(session, account_id=account_id, principal_id=principal_id)
        claim = await claim_step(session, run_id=run_id, dek=dek, now=clock())
        await session.commit()
        if claim is None:
            return attempts
        await apply_rls_context(session, account_id=account_id, principal_id=principal_id)
        await execute_claim(
            session, claim=claim, account_id=account_id, principal_id=principal_id, dek=dek,
            http=http, clock=clock,
        )
        attempts += 1


__all__ = [
    "BUDGET_EXCEEDED",
    "DEADLINE_EXCEEDED",
    "DEPENDENCY_FAILED",
    "LEASE_EXPIRED",
    "NO_VALID_RESULT",
    "OPERATOR_ERROR",
    "OPERATOR_TIMEOUT",
    "REPAIRABLE_REASONS",
    "RETRIES_EXHAUSTED",
    "TRANSIENT_ERROR",
    "Claim",
    "claim_step",
    "complete_step",
    "drive_run",
    "execute_claim",
    "fail_step",
]
