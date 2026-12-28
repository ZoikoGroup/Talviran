"""Research runs over HTTP (plan item 2.1, TAL-GAP-002 §10).

POST /api/v1/research/runs              Idempotency-Key required. 202 with the run.
                                        The same key with a different request: 409.
GET  /api/v1/research/runs/{id}         The run, its steps and, once finished, its result.
POST /api/v1/research/runs/{id}/cancel  Idempotent. Returns the run's real state afterwards.
GET  /api/v1/research/runs/{id}/events  Events after ?after=<seq>, in order.

Runs are executed by scripts/run_research_worker.py, not in the request.
Another account's run is not found, exactly like one that does not exist
(row-level security, migration 0047). A finished result is rechecked on
every read: a part whose source no longer allows display is withheld (V26).
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

from fastapi import APIRouter, Header, Query, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.errors import ErrorCode, TalvrinAPIError
from app.modules.api.v1.deps import DekDep, IdentityDep, SessionDep
from app.modules.evidence.service import WITHHELD_FROM_DISPLAY
from app.modules.identity import service as identity_service
from app.modules.research import service as research_service
from app.modules.research.jobs_service import conversation_visible
from app.modules.research.runs import service as runs
from app.modules.research.runs.operators import PART_ANSWERED, PART_WITHHELD, check_parts

router = APIRouter(tags=["research"])


class ResearchRunIn(BaseModel):
    conversation_id: uuid.UUID
    question: str = Field(min_length=1, max_length=research_service.MAX_MESSAGE_LENGTH)


class RunLimitsOut(BaseModel):
    profile: str
    max_concurrency: int
    deadline_seconds: int
    budget_units: int
    budget_used: int


class RunStepOut(BaseModel):
    key: str
    operator: str
    operator_version: int
    depends_on: list[str]
    state: str
    attempts: int
    max_attempts: int
    reason_code: str | None
    question: str | None
    started_at: dt.datetime | None
    finished_at: dt.datetime | None


class ResearchRunOut(BaseModel):
    run_id: uuid.UUID
    conversation_id: uuid.UUID
    state: str
    reason_code: str | None
    question: str
    #: DETERMINISTIC, SUPPLIED, MODEL or MODEL_REPAIRED; null until the
    #: worker has planned a run created with model planning on.
    plan_source: str | None = None
    limits: RunLimitsOut
    steps: list[RunStepOut]
    last_event_seq: int
    created_at: dt.datetime
    started_at: dt.datetime | None
    deadline_at: dt.datetime | None
    finished_at: dt.datetime | None
    result: dict[str, Any] | None


class RunEventOut(BaseModel):
    seq: int
    kind: str
    detail: dict[str, Any]
    created_at: dt.datetime


class RunEventsOut(BaseModel):
    run_id: uuid.UUID
    state: str
    last_event_seq: int
    events: list[RunEventOut]


def _not_found() -> TalvrinAPIError:
    return TalvrinAPIError(code=ErrorCode.NOT_FOUND, message="Not found.")


async def _rechecked_result(
    db: AsyncSession, result: dict[str, Any] | None
) -> dict[str, Any] | None:
    """Withholds any answered part whose sources no longer allow display."""
    if result is None:
        return None
    answers = {
        p["step"]: p["answer"]
        for p in result.get("parts", [])
        if p.get("outcome") == PART_ANSWERED and p.get("answer")
    }
    outcome = await check_parts(db, answers)
    parts = []
    for part in result.get("parts", []):
        if part.get("step") in outcome and outcome[part["step"]] != PART_ANSWERED:
            part = {
                "step": part["step"],
                "question": part["question"],
                "outcome": PART_WITHHELD,
                "note": WITHHELD_FROM_DISPLAY,
                # Only an id: the chat rechecks the message's display itself.
                "message_id": part.get("message_id"),
            }
        parts.append(part)
    return {**result, "parts": parts}


async def _run_out(db: AsyncSession, run: runs.ResearchRun, *, dek: bytes) -> ResearchRunOut:
    steps = []
    for task in await runs.list_tasks(db, run_id=run.id):
        inputs = task.inputs(dek=dek, conversation_id=run.conversation_id)
        steps.append(
            RunStepOut(
                key=task.task_key,
                operator=task.operator_id,
                operator_version=task.operator_version,
                depends_on=list(task.depends_on),
                state=task.state,
                attempts=task.attempts,
                max_attempts=task.max_attempts,
                reason_code=task.reason_code,
                question=inputs.get("question"),
                started_at=task.started_at,
                finished_at=task.finished_at,
            )
        )
    return ResearchRunOut(
        run_id=run.id,
        conversation_id=run.conversation_id,
        state=run.state,
        reason_code=run.reason_code,
        question=run.question(dek=dek),
        plan_source=await runs.plan_source(db, run_id=run.id),
        limits=RunLimitsOut(
            profile=run.limits_profile,
            max_concurrency=run.max_concurrency,
            deadline_seconds=run.deadline_seconds,
            budget_units=run.budget_units,
            budget_used=run.budget_used,
        ),
        steps=steps,
        last_event_seq=run.last_event_seq,
        created_at=run.created_at,
        started_at=run.started_at,
        deadline_at=run.deadline_at,
        finished_at=run.finished_at,
        result=await _rechecked_result(db, run.result(dek=dek)),
    )


@router.post(
    "/research/runs", status_code=status.HTTP_202_ACCEPTED, response_model=ResearchRunOut
)
async def create_research_run(
    body: ResearchRunIn,
    db: SessionDep,
    identity: IdentityDep,
    dek: DekDep,
    idempotency_key: str = Header(alias="Idempotency-Key", min_length=1, max_length=200),
) -> ResearchRunOut:
    from app.modules.commercial.service import QuotaExceededError, enforce_quota_limit

    existing = await runs.find_by_idempotency_key(
        db, account_id=identity.account_id, idempotency_key=idempotency_key
    )
    if existing is None:
        if not await conversation_visible(db, conversation_id=body.conversation_id):
            raise _not_found()
        try:
            await enforce_quota_limit(
                db, account_id=identity.account_id, quota_key="verified_research_runs_per_month"
            )
        except QuotaExceededError as exc:
            raise TalvrinAPIError(code=ErrorCode.RIGHTS_RESTRICTED, message=str(exc)) from exc

    try:
        run = await runs.create_run(
            db,
            account_id=identity.account_id,
            principal_id=identity.principal_id,
            conversation_id=body.conversation_id,
            question=body.question,
            dek=dek,
            idempotency_key=idempotency_key,
            # The worker plans it, so this request never waits on a model.
            defer_planning=get_settings().research_run_model_planning,
        )
        out = await _run_out(db, run, dek=dek)
        await db.commit()
        return out
    except runs.IdempotencyConflict as exc:
        await db.rollback()
        raise TalvrinAPIError(
            code=ErrorCode.CONFLICT,
            message="This Idempotency-Key was already used for a different request.",
        ) from exc
    except research_service.NotFound as exc:
        await db.rollback()
        raise _not_found() from exc
    except Exception:
        # Two requests racing the same key: the unique index rejects the
        # loser, which then returns the winner's run (rollback ends the RLS
        # context, so it is applied again first).
        await db.rollback()
        await identity_service.apply_rls_context(
            db, account_id=identity.account_id, principal_id=identity.principal_id
        )
        winner = await runs.find_by_idempotency_key(
            db, account_id=identity.account_id, idempotency_key=idempotency_key
        )
        if winner is None:
            raise
        if winner.request_hash != runs.request_hash(
            conversation_id=body.conversation_id, question=body.question
        ):
            raise TalvrinAPIError(
                code=ErrorCode.CONFLICT,
                message="This Idempotency-Key was already used for a different request.",
            ) from None
        return await _run_out(db, winner, dek=dek)


@router.get("/research/runs/{run_id}", response_model=ResearchRunOut)
async def get_research_run(
    run_id: uuid.UUID, db: SessionDep, identity: IdentityDep, dek: DekDep
) -> ResearchRunOut:
    run = await runs.get_run(db, run_id=run_id)
    if run is None:
        raise _not_found()
    out = await _run_out(db, run, dek=dek)
    await db.commit()
    return out


@router.post("/research/runs/{run_id}/cancel", response_model=ResearchRunOut)
async def cancel_research_run(
    run_id: uuid.UUID, db: SessionDep, identity: IdentityDep, dek: DekDep
) -> ResearchRunOut:
    try:
        await runs.request_cancel(db, run_id=run_id)
    except research_service.NotFound as exc:
        raise _not_found() from exc
    run = await runs.get_run(db, run_id=run_id)
    assert run is not None
    out = await _run_out(db, run, dek=dek)
    await db.commit()
    return out


@router.get("/research/runs/{run_id}/events", response_model=RunEventsOut)
async def list_research_run_events(
    run_id: uuid.UUID,
    db: SessionDep,
    identity: IdentityDep,
    after: int = Query(default=0, ge=0),
    limit: int = Query(default=200, ge=1, le=500),
) -> RunEventsOut:
    run = await runs.get_run(db, run_id=run_id)
    if run is None:
        raise _not_found()
    events = await runs.list_events(db, run_id=run_id, after_seq=after, limit=limit)
    await db.commit()
    return RunEventsOut(
        run_id=run.id,
        state=run.state,
        last_event_seq=run.last_event_seq,
        events=[
            RunEventOut(seq=e.seq, kind=e.kind, detail=e.detail, created_at=e.created_at)
            for e in events
        ],
    )
