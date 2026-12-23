"""research.research_run persistence: create, read, cancel, events.

Raw SQL, like jobs_service.py and the rest of this module (encrypted
content, no ORM model). Every function runs under the caller's RLS context
(research_run* are FORCE ROW LEVEL SECURITY, migration 0047), so another
account's run is simply not found.

Run states (TAL-GAP-002 §3) used so far:

    RECEIVED -> PLANNED -> QUEUED -> RUNNING -> PUBLISHED | PARTIAL | FAILED
    RECEIVED -> FAILED                       (the plan was rejected; nothing ran)
    QUEUED | RUNNING -> CANCELED             (cancel command; see request_cancel)

Every change appends a numbered event (research_run_event.seq, 1, 2, 3...
per run). The counter lives on the run row, so taking the next number also
locks the run: events are gap-free and in commit order. Event details hold
step keys, states and reason codes, never question text.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.uuid7 import new_uuid7
from app.modules.research import crypto
from app.modules.research.jobs_service import conversation_visible
from app.modules.research.runs import plan as plan_module
from app.modules.research.runs.operators import REGISTRY
from app.modules.research.runs.planner import plan_question
from app.modules.research.service import NotFound

RECEIVED = "RECEIVED"
PLANNED = "PLANNED"
QUEUED = "QUEUED"
RUNNING = "RUNNING"
CANCEL_REQUESTED = "CANCEL_REQUESTED"
PUBLISHED = "PUBLISHED"
PARTIAL = "PARTIAL"
FAILED = "FAILED"
CANCELED = "CANCELED"
TERMINAL_STATES = frozenset({PUBLISHED, PARTIAL, FAILED, CANCELED})
ACTIVE_STATES = (QUEUED, RUNNING, CANCEL_REQUESTED)

TASK_PENDING = "PENDING"
TASK_READY = "READY"
TASK_LEASED = "LEASED"
TASK_SUCCEEDED = "SUCCEEDED"
TASK_FAILED = "FAILED"
TASK_BLOCKED = "BLOCKED"
TASK_CANCELED = "CANCELED"
TASK_TERMINAL = frozenset({TASK_SUCCEEDED, TASK_FAILED, TASK_BLOCKED, TASK_CANCELED})

CANCELED_BY_USER = "CANCELED_BY_USER"

#: Where a run's plan came from, recorded on its RUN_PLANNED event.
PLAN_SOURCE_DETERMINISTIC = "DETERMINISTIC"  # planner.plan_question
PLAN_SOURCE_SUPPLIED = "SUPPLIED"  # create_run(plan=...)
PLAN_SOURCE_MODEL = "MODEL"  # proposed by a model, accepted first time
PLAN_SOURCE_MODEL_REPAIRED = "MODEL_REPAIRED"  # accepted after the one repair


class IdempotencyConflict(Exception):
    """The Idempotency-Key was already used for a different request."""


@dataclass(frozen=True)
class ResearchRun:
    id: uuid.UUID
    account_id: uuid.UUID
    principal_id: uuid.UUID
    conversation_id: uuid.UUID
    request_hash: str
    state: str
    limits_profile: str
    plan_version: int
    max_concurrency: int
    deadline_seconds: int
    budget_units: int
    budget_used: int
    reason_code: str | None
    last_event_seq: int
    created_at: dt.datetime
    started_at: dt.datetime | None
    deadline_at: dt.datetime | None
    cancel_requested_at: dt.datetime | None
    finished_at: dt.datetime | None
    _encrypted_question: bytes
    _encrypted_result: bytes | None

    def question(self, *, dek: bytes) -> str:
        return crypto.decrypt(dek, self._encrypted_question, aad=_aad(self.conversation_id))

    def result(self, *, dek: bytes) -> dict[str, Any] | None:
        if self._encrypted_result is None:
            return None
        return dict(
            json.loads(
                crypto.decrypt(dek, self._encrypted_result, aad=_aad(self.conversation_id))
            )
        )


@dataclass(frozen=True)
class RunTask:
    id: uuid.UUID
    run_id: uuid.UUID
    task_key: str
    position: int
    operator_id: str
    operator_version: int
    depends_on: tuple[str, ...]
    dependencies_optional: bool
    depth: int
    cost_units: int
    state: str
    attempts: int
    max_attempts: int
    lease_token: int
    lease_expires_at: dt.datetime | None
    reason_code: str | None
    started_at: dt.datetime | None
    finished_at: dt.datetime | None
    _encrypted_input: bytes
    _encrypted_output: bytes | None

    def inputs(self, *, dek: bytes, conversation_id: uuid.UUID) -> dict[str, str]:
        return dict(
            json.loads(crypto.decrypt(dek, self._encrypted_input, aad=_aad(conversation_id)))
        )

    def output(self, *, dek: bytes, conversation_id: uuid.UUID) -> dict[str, Any] | None:
        if self._encrypted_output is None:
            return None
        return dict(
            json.loads(crypto.decrypt(dek, self._encrypted_output, aad=_aad(conversation_id)))
        )


@dataclass(frozen=True)
class RunEvent:
    seq: int
    kind: str
    detail: dict[str, Any]
    created_at: dt.datetime


def _aad(conversation_id: uuid.UUID) -> bytes:
    return crypto.conversation_aad(conversation_id)


def encrypt_json(dek: bytes, value: Any, *, conversation_id: uuid.UUID) -> bytes:
    return crypto.encrypt(dek, json.dumps(value), aad=_aad(conversation_id))


def request_hash(*, conversation_id: uuid.UUID, question: str) -> str:
    return hashlib.sha256(f"{conversation_id}\n{question}".encode()).hexdigest()


_RUN_COLUMNS = (
    "id, account_id, principal_id, conversation_id, request_hash, state, limits_profile, "
    "plan_version, max_concurrency, deadline_seconds, budget_units, budget_used, reason_code, "
    "last_event_seq, created_at, started_at, deadline_at, cancel_requested_at, finished_at, "
    "encrypted_question, encrypted_result"
)
_TASK_COLUMNS = (
    "id, run_id, task_key, position, operator_id, operator_version, depends_on, "
    "dependencies_optional, depth, cost_units, state, attempts, max_attempts, lease_token, "
    "lease_expires_at, reason_code, started_at, finished_at, encrypted_input, encrypted_output"
)


def _row_to_run(row: Any) -> ResearchRun:
    return ResearchRun(
        id=row.id,
        account_id=row.account_id,
        principal_id=row.principal_id,
        conversation_id=row.conversation_id,
        request_hash=row.request_hash,
        state=row.state,
        limits_profile=row.limits_profile,
        plan_version=row.plan_version,
        max_concurrency=row.max_concurrency,
        deadline_seconds=row.deadline_seconds,
        budget_units=row.budget_units,
        budget_used=row.budget_used,
        reason_code=row.reason_code,
        last_event_seq=row.last_event_seq,
        created_at=row.created_at,
        started_at=row.started_at,
        deadline_at=row.deadline_at,
        cancel_requested_at=row.cancel_requested_at,
        finished_at=row.finished_at,
        _encrypted_question=bytes(row.encrypted_question),
        _encrypted_result=(
            bytes(row.encrypted_result) if row.encrypted_result is not None else None
        ),
    )


def _row_to_task(row: Any) -> RunTask:
    return RunTask(
        id=row.id,
        run_id=row.run_id,
        task_key=row.task_key,
        position=row.position,
        operator_id=row.operator_id,
        operator_version=row.operator_version,
        depends_on=tuple(row.depends_on),
        dependencies_optional=row.dependencies_optional,
        depth=row.depth,
        cost_units=row.cost_units,
        state=row.state,
        attempts=row.attempts,
        max_attempts=row.max_attempts,
        lease_token=row.lease_token,
        lease_expires_at=row.lease_expires_at,
        reason_code=row.reason_code,
        started_at=row.started_at,
        finished_at=row.finished_at,
        _encrypted_input=bytes(row.encrypted_input),
        _encrypted_output=(
            bytes(row.encrypted_output) if row.encrypted_output is not None else None
        ),
    )


async def append_event(
    session: AsyncSession, *, run_id: uuid.UUID, kind: str, detail: dict[str, Any] | None = None
) -> int:
    row = (
        await session.execute(
            text(
                "UPDATE research.research_run SET last_event_seq = last_event_seq + 1 "
                "WHERE id = :id RETURNING last_event_seq, account_id"
            ),
            {"id": run_id},
        )
    ).one()
    await session.execute(
        text(
            "INSERT INTO research.research_run_event (run_id, seq, account_id, kind, detail) "
            "VALUES (:run_id, :seq, :aid, :kind, CAST(:detail AS jsonb))"
        ),
        {
            "run_id": run_id,
            "seq": row.last_event_seq,
            "aid": row.account_id,
            "kind": kind,
            "detail": json.dumps(detail or {}),
        },
    )
    return int(row.last_event_seq)


async def find_by_idempotency_key(
    session: AsyncSession, *, account_id: uuid.UUID, idempotency_key: str
) -> ResearchRun | None:
    row = (
        await session.execute(
            text(
                f"SELECT {_RUN_COLUMNS} FROM research.research_run "
                "WHERE account_id = :aid AND idempotency_key = :key"
            ),
            {"aid": account_id, "key": idempotency_key},
        )
    ).first()
    return _row_to_run(row) if row is not None else None


async def create_run(
    session: AsyncSession,
    *,
    account_id: uuid.UUID,
    principal_id: uuid.UUID,
    conversation_id: uuid.UUID,
    question: str,
    dek: bytes,
    idempotency_key: str,
    limits: plan_module.RunLimits = plan_module.STANDARD_LIMITS,
    plan: Sequence[plan_module.PlanStep] | None = None,
    defer_planning: bool = False,
) -> ResearchRun:
    """Plans and compiles the question in the same transaction as the run
    is created, so a run is never QUEUED with a plan that failed its checks:
    a rejected plan leaves a FAILED run with the reason code and no steps.
    Does not commit.

    `plan` replaces the deterministic planner's plan (planner.plan_question)
    with one built elsewhere. It goes through exactly the same compile_plan
    checks, so it can use only registered operators within the limits.

    `defer_planning` leaves the run RECEIVED with no steps, for the worker
    to plan (runs/planning.py: a model-proposed plan, or the deterministic
    one), so the request never waits on a model call."""
    existing = await find_by_idempotency_key(
        session, account_id=account_id, idempotency_key=idempotency_key
    )
    if existing is not None:
        if existing.request_hash != request_hash(
            conversation_id=conversation_id, question=question
        ):
            raise IdempotencyConflict(idempotency_key)
        return existing
    if not await conversation_visible(session, conversation_id=conversation_id):
        raise NotFound(f"conversation {conversation_id}")

    run_id = new_uuid7()
    await session.execute(
        text(
            "INSERT INTO research.research_run "
            "(id, account_id, principal_id, conversation_id, idempotency_key, request_hash, "
            " encrypted_question, state, limits_profile, max_concurrency, deadline_seconds, "
            " budget_units) "
            "VALUES (:id, :aid, :pid, :cid, :key, :hash, :q, :state, :profile, :conc, "
            " :deadline, :budget)"
        ),
        {
            "id": run_id,
            "aid": account_id,
            "pid": principal_id,
            "cid": conversation_id,
            "key": idempotency_key,
            "hash": request_hash(conversation_id=conversation_id, question=question),
            "q": crypto.encrypt(dek, question, aad=_aad(conversation_id)),
            "state": RECEIVED,
            "profile": limits.name,
            "conc": limits.max_concurrency,
            "deadline": limits.deadline_seconds,
            "budget": limits.budget_units,
        },
    )
    await append_event(session, run_id=run_id, kind="RUN_RECEIVED")
    if not defer_planning:
        await compile_and_queue(
            session, run_id=run_id, account_id=account_id, conversation_id=conversation_id,
            steps=plan_question(question) if plan is None else plan, limits=limits, dek=dek,
            source=PLAN_SOURCE_DETERMINISTIC if plan is None else PLAN_SOURCE_SUPPLIED,
        )
    return await _get_run_or_raise(session, run_id)


async def compile_and_queue(
    session: AsyncSession,
    *,
    run_id: uuid.UUID,
    account_id: uuid.UUID,
    conversation_id: uuid.UUID,
    steps: Sequence[plan_module.PlanStep],
    limits: plan_module.RunLimits,
    dek: bytes,
    source: str,
) -> bool:
    """Compiles the plan and, if it passes, stores its steps and queues the
    run. A rejected plan leaves the run FAILED with the reason code and no
    steps. Returns whether the run was queued. Does not commit."""
    try:
        compiled = plan_module.compile_plan(steps, registry=REGISTRY, limits=limits)
    except plan_module.PlanRejected as rejected:
        await session.execute(
            text(
                "UPDATE research.research_run SET state = :state, reason_code = :reason, "
                "finished_at = now() WHERE id = :id"
            ),
            {"state": FAILED, "reason": rejected.reason_code, "id": run_id},
        )
        await append_event(
            session,
            run_id=run_id,
            kind="PLAN_REJECTED",
            detail={"reason_code": rejected.reason_code, "detail": rejected.detail},
        )
        return False

    await insert_plan(
        session, run_id=run_id, account_id=account_id, conversation_id=conversation_id,
        compiled=compiled, dek=dek, source=source,
    )
    return True


async def insert_plan(
    session: AsyncSession,
    *,
    run_id: uuid.UUID,
    account_id: uuid.UUID,
    conversation_id: uuid.UUID,
    compiled: plan_module.CompiledPlan,
    dek: bytes,
    source: str = PLAN_SOURCE_DETERMINISTIC,
) -> None:
    for compiled_step in compiled.steps:
        step = compiled_step.step
        await session.execute(
            text(
                "INSERT INTO research.research_run_task "
                "(id, run_id, account_id, task_key, position, operator_id, operator_version, "
                " depends_on, dependencies_optional, depth, cost_units, state, max_attempts, "
                " encrypted_input) "
                "VALUES (:id, :run_id, :aid, :key, :pos, :op, :ver, :deps, :optional, :depth, "
                " :cost, :state, :max_attempts, :input)"
            ),
            {
                "id": new_uuid7(),
                "run_id": run_id,
                "aid": account_id,
                "key": step.key,
                "pos": compiled_step.position,
                "op": step.operator_id,
                "ver": step.operator_version,
                "deps": list(step.depends_on),
                "optional": step.dependencies_optional,
                "depth": compiled_step.depth,
                "cost": compiled_step.cost_units,
                "state": TASK_READY if not step.depends_on else TASK_PENDING,
                "max_attempts": 1 + compiled.limits.max_retries,
                "input": encrypt_json(dek, dict(step.inputs), conversation_id=conversation_id),
            },
        )
    await session.execute(
        text("UPDATE research.research_run SET state = :state WHERE id = :id"),
        {"state": PLANNED, "id": run_id},
    )
    await append_event(
        session,
        run_id=run_id,
        kind="RUN_PLANNED",
        detail={
            "source": source,
            "steps": [
                {
                    "key": c.step.key,
                    "operator": c.step.operator_id,
                    "version": c.step.operator_version,
                    "depends_on": list(c.step.depends_on),
                }
                for c in compiled.steps
            ],
        },
    )
    await session.execute(
        text("UPDATE research.research_run SET state = :state WHERE id = :id"),
        {"state": QUEUED, "id": run_id},
    )
    await append_event(session, run_id=run_id, kind="RUN_QUEUED")


async def get_run(session: AsyncSession, *, run_id: uuid.UUID) -> ResearchRun | None:
    row = (
        await session.execute(
            text(f"SELECT {_RUN_COLUMNS} FROM research.research_run WHERE id = :id"),
            {"id": run_id},
        )
    ).first()
    return _row_to_run(row) if row is not None else None


async def lock_run(session: AsyncSession, *, run_id: uuid.UUID) -> ResearchRun | None:
    """The run row FOR UPDATE: claims, commits, cancels and publication all
    take this lock first, so they apply one at a time per run."""
    row = (
        await session.execute(
            text(f"SELECT {_RUN_COLUMNS} FROM research.research_run WHERE id = :id FOR UPDATE"),
            {"id": run_id},
        )
    ).first()
    return _row_to_run(row) if row is not None else None


async def _get_run_or_raise(session: AsyncSession, run_id: uuid.UUID) -> ResearchRun:
    run = await get_run(session, run_id=run_id)
    assert run is not None  # written in this same transaction
    return run


async def list_tasks(session: AsyncSession, *, run_id: uuid.UUID) -> list[RunTask]:
    rows = (
        await session.execute(
            text(
                f"SELECT {_TASK_COLUMNS} FROM research.research_run_task "
                "WHERE run_id = :id ORDER BY position"
            ),
            {"id": run_id},
        )
    ).all()
    return [_row_to_task(r) for r in rows]


async def list_events(
    session: AsyncSession, *, run_id: uuid.UUID, after_seq: int = 0, limit: int = 200
) -> list[RunEvent]:
    rows = (
        await session.execute(
            text(
                "SELECT seq, kind, detail, created_at FROM research.research_run_event "
                "WHERE run_id = :id AND seq > :after ORDER BY seq LIMIT :limit"
            ),
            {"id": run_id, "after": after_seq, "limit": limit},
        )
    ).all()
    return [RunEvent(seq=r.seq, kind=r.kind, detail=dict(r.detail), created_at=r.created_at)
            for r in rows]


async def set_task_state(
    session: AsyncSession,
    *,
    task: RunTask,
    state: str,
    reason_code: str | None,
    event_kind: str,
) -> None:
    await session.execute(
        text(
            "UPDATE research.research_run_task SET state = :state, reason_code = :reason, "
            "lease_expires_at = NULL, "
            "finished_at = CASE WHEN :terminal THEN now() ELSE finished_at END "
            "WHERE id = :id"
        ),
        {
            "state": state,
            "reason": reason_code,
            "terminal": state in TASK_TERMINAL,
            "id": task.id,
        },
    )
    detail: dict[str, Any] = {"step": task.task_key, "state": state}
    if reason_code is not None:
        detail["reason_code"] = reason_code
    await append_event(session, run_id=task.run_id, kind=event_kind, detail=detail)


async def finish_run(
    session: AsyncSession,
    *,
    run_id: uuid.UUID,
    state: str,
    reason_code: str | None,
    encrypted_result: bytes | None,
    detail: dict[str, Any],
) -> None:
    await session.execute(
        text(
            "UPDATE research.research_run SET state = :state, reason_code = :reason, "
            "encrypted_result = :result, finished_at = now() WHERE id = :id"
        ),
        {"state": state, "reason": reason_code, "result": encrypted_result, "id": run_id},
    )
    await append_event(session, run_id=run_id, kind=f"RUN_{state}", detail=detail)


async def request_cancel(session: AsyncSession, *, run_id: uuid.UUID) -> str:
    """Cancels at once, under the run lock, and returns the run's real state
    afterwards. Every step not yet finished is CANCELED, including one a
    worker is executing right now: that worker's commit checks its lease
    and the run state under the same lock, finds both changed, and rolls
    its work back, so nothing from it is ever published. A run that already
    finished is left alone and its final state returned; a published answer
    is never relabelled canceled (INT-01.2). Does not commit."""
    run = await lock_run(session, run_id=run_id)
    if run is None:
        raise NotFound(f"research run {run_id}")
    if run.state in TERMINAL_STATES:
        return run.state

    await session.execute(
        text("UPDATE research.research_run SET cancel_requested_at = now() WHERE id = :id"),
        {"id": run_id},
    )
    await append_event(session, run_id=run_id, kind="CANCEL_REQUESTED")
    for task in await list_tasks(session, run_id=run_id):
        if task.state not in TASK_TERMINAL:
            await set_task_state(
                session, task=task, state=TASK_CANCELED, reason_code=CANCELED_BY_USER,
                event_kind="STEP_CANCELED",
            )
    await finish_run(
        session, run_id=run_id, state=CANCELED, reason_code=CANCELED_BY_USER,
        encrypted_result=None, detail={"reason_code": CANCELED_BY_USER},
    )
    return CANCELED


async def has_event(session: AsyncSession, *, run_id: uuid.UUID, kind: str) -> bool:
    row = (
        await session.execute(
            text(
                "SELECT 1 FROM research.research_run_event "
                "WHERE run_id = :id AND kind = :kind LIMIT 1"
            ),
            {"id": run_id, "kind": kind},
        )
    ).first()
    return row is not None


async def plan_source(session: AsyncSession, *, run_id: uuid.UUID) -> str | None:
    """Where the run's plan came from (PLAN_SOURCE_*), or None before it is
    planned. A run planned before sources were recorded counts as
    DETERMINISTIC: that was the only planner then."""
    row = (
        await session.execute(
            text(
                "SELECT detail->>'source' AS source FROM research.research_run_event "
                "WHERE run_id = :id AND kind = 'RUN_PLANNED' ORDER BY seq DESC LIMIT 1"
            ),
            {"id": run_id},
        )
    ).first()
    if row is None:
        return None
    return row.source or PLAN_SOURCE_DETERMINISTIC


async def active_run_ids(session: AsyncSession) -> list[uuid.UUID]:
    """Runs a worker should drive, for the account in this session's RLS
    context, oldest first."""
    rows = (
        await session.execute(
            text(
                "SELECT id FROM research.research_run WHERE state IN (:v, :q, :r, :c) "
                "ORDER BY created_at"
            ),
            {"v": RECEIVED, "q": QUEUED, "r": RUNNING, "c": CANCEL_REQUESTED},
        )
    ).all()
    return [r.id for r in rows]
