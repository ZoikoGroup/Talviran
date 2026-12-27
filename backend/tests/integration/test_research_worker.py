"""scripts/run_research_worker.py (UAT gap-analysis G15): the state-machine
guarantees that matter are "no duplicate work, wrong-thread results, or
false completion" - proven here the same way G11's monitoring crash/
restart test proves them for the monitoring worker: by actually raising
inside the worker's own call chain and checking what's left in the
database afterward, not by reading the code and trusting it.

"should I buy this gilt?" is used throughout as the query: it resolves to
the advice-redirect reply (NEUTRAL_EDUCATION, no evidence bundle), which
needs only _seed_pdp_prerequisites and makes no AI Gateway call at all
(research.py's own _try_ai_composed_text returns early when
evidence_bundle_id is None) - the fastest, most deterministic path through
compose_and_persist_research_answer, since these tests are about job
state transitions, not answer content.
"""

import datetime as dt
import uuid

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

import scripts.run_research_worker as worker_module
from app.modules.identity import service as identity_service
from app.modules.policy.models import ActivationRecord, CapabilityStatus
from app.modules.research import jobs_service
from app.modules.research import service as research_service
from app.modules.research.crypto import DEK_BYTES, LocalKeyWrapper
from scripts._job_health import _research_account

_PASSWORD = "correct-horse-9"
_QUERY = "should I buy this gilt?"
_WRAPPER = LocalKeyWrapper(b"\x44" * DEK_BYTES, key_name="test/research-worker")


def _email() -> str:
    return f"research-worker-{uuid.uuid4().hex[:12]}@example.com"


async def _seed_pdp_prerequisites(session: AsyncSession) -> None:
    session.add(
        CapabilityStatus(
            capability_code="research.answer", jurisdiction_code=None, status="AVAILABLE"
        )
    )
    session.add(
        ActivationRecord(
            jurisdiction_code="GB", operating_entity="Test Entity", status="ACTIVE",
            effective_from=dt.datetime.now(dt.UTC) - dt.timedelta(days=1), effective_to=None,
        )
    )
    await session.flush()


async def _setup(
    session: AsyncSession, http: httpx.AsyncClient
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, bytes]:
    """Returns (account_id, principal_id, conversation_id, dek)."""
    login = await identity_service.register(
        session, email=_email(), password=_PASSWORD, http=http
    )
    await session.commit()
    account_id, principal_id = login.identity.account_id, login.identity.principal_id
    await identity_service.apply_rls_context(
        session, account_id=account_id, principal_id=principal_id
    )
    await _seed_pdp_prerequisites(session)
    dek = await research_service.account_dek(session, account_id=account_id, wrapper=_WRAPPER)
    conversation = await research_service.create_conversation(
        session, account_id=account_id, principal_id=principal_id, model="talvrin-go", dek=dek
    )
    await session.commit()
    await identity_service.apply_rls_context(
        session, account_id=account_id, principal_id=principal_id
    )
    return account_id, principal_id, conversation.id, dek


async def test_a_queued_job_is_claimed_composed_and_completed(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(worker_module, "get_key_wrapper", lambda: _WRAPPER)
    account_id, principal_id, conversation_id, dek = await _setup(db_session, supabase_http)

    job = await jobs_service.create_job(
        db_session, account_id=account_id, principal_id=principal_id,
        conversation_id=conversation_id, query=_QUERY, model=None, dek=dek,
        idempotency_key=f"test-{uuid.uuid4()}",
    )
    await db_session.commit()
    await identity_service.apply_rls_context(
        db_session, account_id=account_id, principal_id=principal_id
    )

    processed = await worker_module._sweep_account(
        db_session, account_id=account_id, principal_id=principal_id
    )
    await identity_service.apply_rls_context(
        db_session, account_id=account_id, principal_id=principal_id
    )

    assert processed == 1
    finished = await jobs_service.get_job(db_session, job_id=job.id)
    assert finished is not None
    assert finished.status == jobs_service.STATUS_COMPLETED
    assert finished.result_message_id is not None
    result = finished.result(dek=dek)
    assert result is not None
    assert "can't tell you whether to buy" in result["text"]

    messages = await research_service.list_messages(
        db_session, conversation_id=conversation_id, dek=dek
    )
    assert [m.role for m in messages] == ["USER", "ASSISTANT"]
    assert messages[0].content == _QUERY


async def test_canceling_before_the_worker_ever_claims_it_leaves_no_message(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(worker_module, "get_key_wrapper", lambda: _WRAPPER)
    account_id, principal_id, conversation_id, dek = await _setup(db_session, supabase_http)

    job = await jobs_service.create_job(
        db_session, account_id=account_id, principal_id=principal_id,
        conversation_id=conversation_id, query=_QUERY, model=None, dek=dek,
        idempotency_key=f"test-{uuid.uuid4()}",
    )
    await db_session.commit()
    await identity_service.apply_rls_context(
        db_session, account_id=account_id, principal_id=principal_id
    )
    status_after_cancel = await jobs_service.request_cancel(db_session, job_id=job.id)
    await db_session.commit()
    assert status_after_cancel == jobs_service.STATUS_CANCEL_REQUESTED
    await identity_service.apply_rls_context(
        db_session, account_id=account_id, principal_id=principal_id
    )

    await worker_module._sweep_account(
        db_session, account_id=account_id, principal_id=principal_id
    )
    await identity_service.apply_rls_context(
        db_session, account_id=account_id, principal_id=principal_id
    )

    finished = await jobs_service.get_job(db_session, job_id=job.id)
    assert finished is not None
    assert finished.status == jobs_service.STATUS_CANCELED
    assert finished.result_message_id is None

    messages = await research_service.list_messages(
        db_session, conversation_id=conversation_id, dek=dek
    )
    assert messages == []


async def test_a_late_cancel_rolls_back_the_whole_composed_attempt(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cancel request arrives AFTER compose_and_persist_research_answer
    has already flushed the user's message and the composed reply, but
    BEFORE the worker's own commit - jobs_service.is_cancel_requested is
    called twice per job (once before composing, once right after); the
    first call must see no cancellation yet, the second must see one that
    arrived in between, simulating the real race without needing two
    concurrent processes."""
    monkeypatch.setattr(worker_module, "get_key_wrapper", lambda: _WRAPPER)
    account_id, principal_id, conversation_id, dek = await _setup(db_session, supabase_http)

    job = await jobs_service.create_job(
        db_session, account_id=account_id, principal_id=principal_id,
        conversation_id=conversation_id, query=_QUERY, model=None, dek=dek,
        idempotency_key=f"test-{uuid.uuid4()}",
    )
    await db_session.commit()
    await identity_service.apply_rls_context(
        db_session, account_id=account_id, principal_id=principal_id
    )

    real_is_cancel_requested = jobs_service.is_cancel_requested
    call_count = {"n": 0}

    async def _flaky_is_cancel_requested(session: AsyncSession, *, job_id: uuid.UUID) -> bool:
        call_count["n"] += 1
        if call_count["n"] == 1:
            return False  # not yet cancelled - composition proceeds
        return True  # cancel "arrived" while composing

    monkeypatch.setattr(jobs_service, "is_cancel_requested", _flaky_is_cancel_requested)
    try:
        await worker_module._sweep_account(
            db_session, account_id=account_id, principal_id=principal_id
        )
    finally:
        monkeypatch.setattr(jobs_service, "is_cancel_requested", real_is_cancel_requested)
    await identity_service.apply_rls_context(
        db_session, account_id=account_id, principal_id=principal_id
    )

    assert call_count["n"] == 2
    finished = await jobs_service.get_job(db_session, job_id=job.id)
    assert finished is not None
    assert finished.status == jobs_service.STATUS_CANCELED
    assert finished.result_message_id is None

    # The real guarantee: neither the user's own message nor the composed
    # reply survives - a late cancel must never leave a half-visible answer.
    messages = await research_service.list_messages(
        db_session, conversation_id=conversation_id, dek=dek
    )
    assert messages == []


async def test_a_composition_crash_marks_the_job_failed_with_a_safe_error(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(worker_module, "get_key_wrapper", lambda: _WRAPPER)
    account_id, principal_id, conversation_id, dek = await _setup(db_session, supabase_http)

    job = await jobs_service.create_job(
        db_session, account_id=account_id, principal_id=principal_id,
        conversation_id=conversation_id, query=_QUERY, model=None, dek=dek,
        idempotency_key=f"test-{uuid.uuid4()}",
    )
    await db_session.commit()
    await identity_service.apply_rls_context(
        db_session, account_id=account_id, principal_id=principal_id
    )

    async def _boom(*args: object, **kwargs: object) -> object:
        raise RuntimeError(
            "simulated evidence-service outage, with an internal detail: /secret/path"
        )

    monkeypatch.setattr(worker_module, "compose_and_persist_research_answer", _boom)

    await worker_module._sweep_account(
        db_session, account_id=account_id, principal_id=principal_id
    )
    await identity_service.apply_rls_context(
        db_session, account_id=account_id, principal_id=principal_id
    )

    finished = await jobs_service.get_job(db_session, job_id=job.id)
    assert finished is not None
    assert finished.status == jobs_service.STATUS_FAILED
    assert finished.error_message is not None
    assert "/secret/path" not in finished.error_message
    assert "RuntimeError" in finished.error_message

    messages = await research_service.list_messages(
        db_session, conversation_id=conversation_id, dek=dek
    )
    assert messages == []


async def test_repeat_creation_with_the_same_idempotency_key_returns_the_same_job(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient
) -> None:
    account_id, principal_id, conversation_id, dek = await _setup(db_session, supabase_http)
    key = f"test-{uuid.uuid4()}"

    first = await jobs_service.create_job(
        db_session, account_id=account_id, principal_id=principal_id,
        conversation_id=conversation_id, query=_QUERY, model=None, dek=dek,
        idempotency_key=key,
    )
    await db_session.commit()
    # research.research_job runs under FORCE ROW LEVEL SECURITY - that
    # commit ended the transaction holding app.account_id (SET LOCAL is
    # transaction-scoped), so the lookup below needs it re-applied first.
    await identity_service.apply_rls_context(
        db_session, account_id=account_id, principal_id=principal_id
    )

    existing = await jobs_service.find_existing_job(
        db_session, account_id=account_id, idempotency_key=key
    )
    assert existing is not None
    assert existing.id == first.id


async def test_two_jobs_in_one_sweep_are_both_processed_exactly_once(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(worker_module, "get_key_wrapper", lambda: _WRAPPER)
    account_id, principal_id, conversation_id, dek = await _setup(db_session, supabase_http)

    job_a = await jobs_service.create_job(
        db_session, account_id=account_id, principal_id=principal_id,
        conversation_id=conversation_id, query=_QUERY, model=None, dek=dek,
        idempotency_key=f"test-a-{uuid.uuid4()}",
    )
    job_b = await jobs_service.create_job(
        db_session, account_id=account_id, principal_id=principal_id,
        conversation_id=conversation_id, query=_QUERY, model=None, dek=dek,
        idempotency_key=f"test-b-{uuid.uuid4()}",
    )
    await db_session.commit()
    await identity_service.apply_rls_context(
        db_session, account_id=account_id, principal_id=principal_id
    )

    processed = await worker_module._sweep_account(
        db_session, account_id=account_id, principal_id=principal_id
    )
    await identity_service.apply_rls_context(
        db_session, account_id=account_id, principal_id=principal_id
    )

    assert processed == 2
    for job in (job_a, job_b):
        finished = await jobs_service.get_job(db_session, job_id=job.id)
        assert finished is not None
        assert finished.status == jobs_service.STATUS_COMPLETED

    messages = await research_service.list_messages(
        db_session, conversation_id=conversation_id, dek=dek
    )
    assert len(messages) == 4  # 2 USER + 2 ASSISTANT, one pair per job


async def _lose_the_worker(session: AsyncSession, job_id: uuid.UUID) -> None:
    """The job was claimed and its worker died: still RUNNING, 20 minutes on."""
    await session.execute(
        text(
            "UPDATE research.research_job SET started_at = now() - interval '20 minutes' "
            "WHERE id = :id"
        ),
        {"id": job_id},
    )
    await session.commit()


async def test_a_job_left_running_by_a_stopped_worker_is_answered_once(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """V34: crash after claim, before the answer was committed. The next
    sweep requeues and answers it, with exactly one question and one reply
    in the conversation - nothing duplicated, nothing half-written."""
    monkeypatch.setattr(worker_module, "get_key_wrapper", lambda: _WRAPPER)
    account_id, principal_id, conversation_id, dek = await _setup(db_session, supabase_http)
    job = await jobs_service.create_job(
        db_session, account_id=account_id, principal_id=principal_id,
        conversation_id=conversation_id, query=_QUERY, model=None, dek=dek,
        idempotency_key=f"test-{uuid.uuid4()}",
    )
    await db_session.commit()
    await identity_service.apply_rls_context(
        db_session, account_id=account_id, principal_id=principal_id
    )
    claimed = await jobs_service.claim_next_queued_job(db_session)
    assert claimed is not None and claimed.id == job.id
    await db_session.commit()
    await identity_service.apply_rls_context(
        db_session, account_id=account_id, principal_id=principal_id
    )
    await _lose_the_worker(db_session, job.id)

    processed = await worker_module._sweep_account(
        db_session, account_id=account_id, principal_id=principal_id
    )
    await identity_service.apply_rls_context(
        db_session, account_id=account_id, principal_id=principal_id
    )

    assert processed == 1
    finished = await jobs_service.get_job(db_session, job_id=job.id)
    assert finished is not None and finished.status == jobs_service.STATUS_COMPLETED
    attempts = (
        await db_session.execute(
            text("SELECT attempts FROM research.research_job WHERE id = :id"), {"id": job.id}
        )
    ).scalar_one()
    assert attempts == 2
    messages = await research_service.list_messages(
        db_session, conversation_id=conversation_id, dek=dek
    )
    assert [m.role for m in messages] == ["USER", "ASSISTANT"]


async def test_a_job_that_stops_its_worker_every_time_is_quarantined_and_reported(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient
) -> None:
    account_id, principal_id, conversation_id, dek = await _setup(db_session, supabase_http)
    job = await jobs_service.create_job(
        db_session, account_id=account_id, principal_id=principal_id,
        conversation_id=conversation_id, query=_QUERY, model=None, dek=dek,
        idempotency_key=f"test-{uuid.uuid4()}",
    )
    await db_session.commit()

    for _ in range(jobs_service.MAX_ATTEMPTS):
        await identity_service.apply_rls_context(
            db_session, account_id=account_id, principal_id=principal_id
        )
        claimed = await jobs_service.claim_next_queued_job(db_session)
        assert claimed is not None and claimed.id == job.id
        await db_session.commit()
        await identity_service.apply_rls_context(
            db_session, account_id=account_id, principal_id=principal_id
        )
        await _lose_the_worker(db_session, job.id)
        await identity_service.apply_rls_context(
            db_session, account_id=account_id, principal_id=principal_id
        )
        await jobs_service.recover_stale_jobs(db_session)
        await db_session.commit()

    await identity_service.apply_rls_context(
        db_session, account_id=account_id, principal_id=principal_id
    )
    quarantined = await jobs_service.get_job(db_session, job_id=job.id)
    assert quarantined is not None
    assert quarantined.status == jobs_service.STATUS_FAILED
    assert quarantined.error_message == jobs_service.QUARANTINED_MESSAGE
    assert await jobs_service.claim_next_queued_job(db_session) is None
    assert await research_service.list_messages(
        db_session, conversation_id=conversation_id, dek=dek
    ) == []

    now = dt.datetime.now(dt.UTC)
    problems = await _research_account(
        db_session, account_id=account_id, since=now - dt.timedelta(hours=7), now=now
    )
    await db_session.commit()
    assert len(problems) == 1 and "quarantined" in problems[0]


async def test_a_job_nobody_drains_is_reported_and_a_live_one_is_left_alone(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient
) -> None:
    """No research worker running: the chat spins with no error anywhere
    (incident 2026-12-03). A long-QUEUED job is paged; a job a worker is
    on right now is not touched by recovery."""
    account_id, principal_id, conversation_id, dek = await _setup(db_session, supabase_http)
    waiting = await jobs_service.create_job(
        db_session, account_id=account_id, principal_id=principal_id,
        conversation_id=conversation_id, query=_QUERY, model=None, dek=dek,
        idempotency_key=f"test-{uuid.uuid4()}",
    )
    await db_session.execute(
        text(
            "UPDATE research.research_job SET created_at = now() - interval '25 minutes' "
            "WHERE id = :id"
        ),
        {"id": waiting.id},
    )
    await db_session.commit()

    await identity_service.apply_rls_context(
        db_session, account_id=account_id, principal_id=principal_id
    )
    now = dt.datetime.now(dt.UTC)
    problems = await _research_account(
        db_session, account_id=account_id, since=now - dt.timedelta(hours=7), now=now
    )
    assert len(problems) == 1 and "is the research worker running?" in problems[0]

    claimed = await jobs_service.claim_next_queued_job(db_session)
    assert claimed is not None and claimed.id == waiting.id
    await db_session.commit()
    await identity_service.apply_rls_context(
        db_session, account_id=account_id, principal_id=principal_id
    )
    recovered = await jobs_service.recover_stale_jobs(db_session)
    await db_session.commit()
    assert recovered == jobs_service.RecoveredJobs(requeued=0, quarantined=0, canceled=0)


async def test_one_account_with_a_long_queue_does_not_hold_back_another(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """V36: queued jobs are taken one per account per round, so the second
    account's only question is answered before the first account's backlog
    is cleared."""
    busy = await _setup(db_session, supabase_http)
    quiet = await _setup(db_session, supabase_http)
    for (account_id, principal_id, conversation_id, dek), count in ((busy, 3), (quiet, 1)):
        await identity_service.apply_rls_context(
            db_session, account_id=account_id, principal_id=principal_id
        )
        for _ in range(count):
            await jobs_service.create_job(
                db_session, account_id=account_id, principal_id=principal_id,
                conversation_id=conversation_id, query=_QUERY, model=None, dek=dek,
                idempotency_key=f"test-{uuid.uuid4()}",
            )
        await db_session.commit()

    order: list[uuid.UUID] = []

    async def _record(session: AsyncSession, job: jobs_service.ResearchJob) -> None:
        order.append(job.account_id)

    monkeypatch.setattr(worker_module, "_process_one_job", _record)
    processed = await worker_module._sweep_accounts(
        db_session, [(busy[0], busy[1]), (quiet[0], quiet[1])]
    )

    assert processed == 4
    assert order == [busy[0], quiet[0], busy[0], busy[0]]
