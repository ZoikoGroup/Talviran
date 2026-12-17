"""The research-run routes over real HTTP (plan item 2.1, TAL-GAP-002 §10):
202 on create with an Idempotency-Key, the same run for a repeated key, 409
for a reused key with a different request, 404 for another account's run
(IX-01), an idempotent cancel that reports the real state, and events
fetched after a sequence number.

Fixtures copied from test_research_jobs_api.py (self-contained per file,
this codebase's convention).
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Any

import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from redis.asyncio import from_url as redis_from_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.core.db import get_session
from app.core.redis_client import get_redis
from app.main import app
from app.modules.policy.models import ActivationRecord, CapabilityStatus
from app.modules.research.crypto import DEK_BYTES, LocalKeyWrapper

PASSWORD = "correct-horse-9"
TEST_WRAPPER = LocalKeyWrapper(b"\x57" * DEK_BYTES, key_name="test/research-runs-api")


def _email() -> str:
    return f"research-runs-{uuid.uuid4().hex[:12]}@example.com"


ClientFactory = Callable[[], AbstractAsyncContextManager[AsyncClient]]


@pytest_asyncio.fixture
async def make_client(supabase_http: AsyncClient) -> AsyncIterator[ClientFactory]:
    from app.modules.api.v1 import auth as auth_module
    from app.modules.api.v1 import deps

    settings = get_settings()
    engine = create_async_engine(settings.test_database_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    redis_client = redis_from_url(settings.redis_url, decode_responses=True)

    async def _session_override() -> AsyncIterator[AsyncSession]:
        async with factory() as session:
            yield session

    app.dependency_overrides[get_session] = _session_override
    app.dependency_overrides[deps.key_wrapper] = lambda: TEST_WRAPPER
    app.dependency_overrides[get_redis] = lambda: redis_client
    app.dependency_overrides[auth_module._http] = lambda: supabase_http

    @asynccontextmanager
    async def _client() -> AsyncIterator[AsyncClient]:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            yield c

    yield _client

    app.dependency_overrides.clear()
    await engine.dispose()
    await redis_client.aclose()


async def _signed_in(client: AsyncClient) -> str:
    email = _email()
    r = await client.post("/api/v1/auth/signup", json={"email": email, "password": PASSWORD})
    assert r.status_code == 201, r.text
    return email


async def _new_chat(client: AsyncClient) -> str:
    r = await client.post("/api/v1/chats", json={"model": "talvrin-pro", "title": "Gilts"})
    assert r.status_code == 201, r.text
    return str(r.json()["id"])


async def _seed_pdp_prerequisites(db_session: AsyncSession) -> None:
    db_session.add(
        CapabilityStatus(
            capability_code="research.answer", jurisdiction_code=None, status="AVAILABLE"
        )
    )
    db_session.add(
        ActivationRecord(
            jurisdiction_code="GB", operating_entity="Test Entity", status="ACTIVE",
            effective_from=dt.datetime.now(dt.UTC) - dt.timedelta(days=1), effective_to=None,
        )
    )
    await db_session.commit()


async def _post_run(client: AsyncClient, chat_id: str, question: str, key: str) -> Any:
    return await client.post(
        "/api/v1/research/runs",
        json={"conversation_id": chat_id, "question": question},
        headers={"Idempotency-Key": key},
    )


async def test_create_returns_202_with_the_plan_and_no_result_yet(
    make_client: ClientFactory, db_session: AsyncSession
) -> None:
    await _seed_pdp_prerequisites(db_session)
    async with make_client() as client:
        await _signed_in(client)
        chat_id = await _new_chat(client)
        r = await _post_run(
            client, chat_id, "What is GBP/USD? What is UK inflation?", str(uuid.uuid4())
        )
        assert r.status_code == 202, r.text
        body = r.json()
        assert body["state"] == "QUEUED"
        assert body["result"] is None
        assert [s["key"] for s in body["steps"]] == ["part_1", "part_2", "validate"]
        assert [s["state"] for s in body["steps"]] == ["READY", "READY", "PENDING"]
        assert body["steps"][0]["question"] == "What is GBP/USD?"
        assert body["limits"] == {
            "profile": "standard", "max_concurrency": 3, "deadline_seconds": 180,
            "budget_units": 40, "budget_used": 0,
        }

        got = await client.get(f"/api/v1/research/runs/{body['run_id']}")
        assert got.status_code == 200
        assert got.json()["state"] == "QUEUED"


async def test_a_repeated_key_returns_the_same_run_and_a_changed_request_conflicts(
    make_client: ClientFactory, db_session: AsyncSession
) -> None:
    await _seed_pdp_prerequisites(db_session)
    async with make_client() as client:
        await _signed_in(client)
        chat_id = await _new_chat(client)
        key = str(uuid.uuid4())
        first = await _post_run(client, chat_id, "What is GBP/USD?", key)
        second = await _post_run(client, chat_id, "What is GBP/USD?", key)
        assert first.status_code == second.status_code == 202
        assert first.json()["run_id"] == second.json()["run_id"]

        changed = await _post_run(client, chat_id, "What is UK inflation?", key)
        assert changed.status_code == 409
        assert changed.json()["error"]["code"] == "CONFLICT"


async def test_a_missing_idempotency_key_is_rejected(
    make_client: ClientFactory, db_session: AsyncSession
) -> None:
    await _seed_pdp_prerequisites(db_session)
    async with make_client() as client:
        await _signed_in(client)
        chat_id = await _new_chat(client)
        r = await client.post(
            "/api/v1/research/runs", json={"conversation_id": chat_id, "question": "hello"}
        )
        assert r.status_code == 422


async def test_another_account_cannot_see_or_cancel_a_run_or_use_a_chat(
    make_client: ClientFactory, db_session: AsyncSession
) -> None:
    await _seed_pdp_prerequisites(db_session)
    async with make_client() as owner, make_client() as other:
        await _signed_in(owner)
        chat_id = await _new_chat(owner)
        run_id = (await _post_run(owner, chat_id, "What is GBP/USD?", str(uuid.uuid4()))).json()[
            "run_id"
        ]

        await _signed_in(other)
        for r in (
            await other.get(f"/api/v1/research/runs/{run_id}"),
            await other.get(f"/api/v1/research/runs/{run_id}/events"),
            await other.post(f"/api/v1/research/runs/{run_id}/cancel"),
            await other.get(f"/api/v1/research/runs/{uuid.uuid4()}"),
            await _post_run(other, chat_id, "What is GBP/USD?", str(uuid.uuid4())),
        ):
            assert r.status_code == 404, r.text
            assert "GBP" not in r.text

        # The owner's run was not cancelled by the other account's attempt.
        assert (await owner.get(f"/api/v1/research/runs/{run_id}")).json()["state"] == "QUEUED"


async def test_cancel_is_immediate_idempotent_and_recorded_in_events(
    make_client: ClientFactory, db_session: AsyncSession
) -> None:
    await _seed_pdp_prerequisites(db_session)
    async with make_client() as client:
        await _signed_in(client)
        chat_id = await _new_chat(client)
        run_id = (
            await _post_run(client, chat_id, "What is GBP/USD?", str(uuid.uuid4()))
        ).json()["run_id"]

        first = await client.post(f"/api/v1/research/runs/{run_id}/cancel")
        second = await client.post(f"/api/v1/research/runs/{run_id}/cancel")
        assert first.status_code == second.status_code == 200
        assert first.json()["state"] == second.json()["state"] == "CANCELED"
        assert {s["state"] for s in first.json()["steps"]} == {"CANCELED"}

        events = (await client.get(f"/api/v1/research/runs/{run_id}/events")).json()
        kinds = [e["kind"] for e in events["events"]]
        assert kinds[:3] == ["RUN_RECEIVED", "RUN_PLANNED", "RUN_QUEUED"]
        assert kinds[-1] == "RUN_CANCELED"
        assert [e["seq"] for e in events["events"]] == list(range(1, events["last_event_seq"] + 1))

        after = (
            await client.get(
                f"/api/v1/research/runs/{run_id}/events",
                params={"after": events["last_event_seq"] - 1},
            )
        ).json()
        assert [e["kind"] for e in after["events"]] == ["RUN_CANCELED"]
