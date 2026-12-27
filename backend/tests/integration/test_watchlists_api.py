"""UAT-12 watchlist lifecycle over real HTTP: create, add, a duplicate add,
rename, remove, delete - and each step still true after a "reload" (a new
client with a fresh database session, as a browser refresh would be), and
invisible to another account.

Self-contained client fixture, the same pattern as test_research_jobs_api.py.
"""

from __future__ import annotations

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

PASSWORD = "correct-horse-9"

ClientFactory = Callable[[], AbstractAsyncContextManager[AsyncClient]]


@pytest_asyncio.fixture
async def make_client(supabase_http: AsyncClient) -> AsyncIterator[ClientFactory]:
    from app.modules.api.v1 import auth as auth_module

    settings = get_settings()
    engine = create_async_engine(settings.test_database_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    redis_client = redis_from_url(settings.redis_url, decode_responses=True)

    async def _session_override() -> AsyncIterator[AsyncSession]:
        async with factory() as session:
            yield session

    app.dependency_overrides[get_session] = _session_override
    app.dependency_overrides[get_redis] = lambda: redis_client
    # Sign-in reads Redis through auth's own dependency; without this it falls
    # back to the process singleton, bound to an earlier test's event loop.
    app.dependency_overrides[auth_module._redis] = lambda: redis_client
    app.dependency_overrides[auth_module._http] = lambda: supabase_http

    @asynccontextmanager
    async def _client() -> AsyncIterator[AsyncClient]:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            yield c

    yield _client

    app.dependency_overrides.clear()
    await engine.dispose()
    await redis_client.aclose()


async def _sign_up(client: AsyncClient) -> tuple[str, str]:
    email = f"watchlists-{uuid.uuid4().hex[:12]}@example.com"
    r = await client.post("/api/v1/auth/signup", json={"email": email, "password": PASSWORD})
    assert r.status_code == 201, r.text
    return email, PASSWORD


async def _sign_in(client: AsyncClient, email: str) -> None:
    r = await client.post("/api/v1/auth/login", json={"email": email, "password": PASSWORD})
    assert r.status_code == 200, r.text


async def _lists(client: AsyncClient) -> dict[str, dict[str, Any]]:
    r = await client.get("/api/v1/watchlists")
    assert r.status_code == 200, r.text
    return {w["id"]: w for w in r.json()}


_GILT = {"symbol": "UK 10Y Gilt", "name": "UK 10-Year Benchmark Gilt", "asset_class": "RATES"}
_FX = {"symbol": "GBP/USD", "name": "British Pound / US Dollar", "asset_class": "FX"}


async def test_a_watchlist_survives_every_step_and_a_reload(make_client: ClientFactory) -> None:
    async with make_client() as client:
        email, _ = await _sign_up(client)
        defaults = await _lists(client)
        assert len(defaults) == 2  # the two starter lists, created once

        r = await client.post("/api/v1/watchlists", json={"name": "Rates", "items": [_GILT]})
        assert r.status_code == 201, r.text
        wl = r.json()
        added = await client.post(f"/api/v1/watchlists/{wl['id']}/items", json=_FX)
        assert added.status_code == 201, added.text
        renamed = await client.patch(f"/api/v1/watchlists/{wl['id']}", json={"name": "UK rates"})
        assert renamed.status_code == 200, renamed.text
        assert renamed.json()["name"] == "UK rates"

    async with make_client() as reloaded:  # a browser refresh
        await _sign_in(reloaded, email)
        lists = await _lists(reloaded)
        assert len(lists) == 3  # starter lists not re-created on reload
        assert lists[wl["id"]]["name"] == "UK rates"
        assert [i["symbol"] for i in lists[wl["id"]]["items"]] == ["UK 10Y Gilt", "GBP/USD"]

        gone = await reloaded.delete(
            f"/api/v1/watchlists/{wl['id']}/items/{added.json()['id']}"
        )
        assert gone.status_code == 204
        again = await reloaded.delete(
            f"/api/v1/watchlists/{wl['id']}/items/{added.json()['id']}"
        )
        assert again.status_code == 404

    async with make_client() as reloaded:
        await _sign_in(reloaded, email)
        assert [i["symbol"] for i in (await _lists(reloaded))[wl["id"]]["items"]] == [
            "UK 10Y Gilt"
        ]
        assert (await reloaded.delete(f"/api/v1/watchlists/{wl['id']}")).status_code == 204

    async with make_client() as reloaded:
        await _sign_in(reloaded, email)
        assert wl["id"] not in await _lists(reloaded)
        assert (await reloaded.get(f"/api/v1/watchlists/{wl['id']}")).status_code == 404


async def test_adding_a_symbol_already_on_the_list_keeps_one_entry(
    make_client: ClientFactory,
) -> None:
    async with make_client() as client:
        await _sign_up(client)
        wl = (await client.post("/api/v1/watchlists", json={"name": "FX"})).json()
        first = await client.post(f"/api/v1/watchlists/{wl['id']}/items", json=_FX)
        # The same symbol again, in other spacing and case: the entry it
        # already has comes back (200), not a second copy.
        second = await client.post(
            f"/api/v1/watchlists/{wl['id']}/items",
            json={**_FX, "symbol": " gbp/usd "},
        )
        assert first.status_code == 201
        assert second.status_code == 200, second.text
        assert second.json()["id"] == first.json()["id"]
        items = (await client.get(f"/api/v1/watchlists/{wl['id']}")).json()["items"]
        assert [i["symbol"] for i in items] == ["GBP/USD"]


async def test_another_account_can_neither_see_nor_change_a_watchlist(
    make_client: ClientFactory,
) -> None:
    async with make_client() as owner:
        await _sign_up(owner)
        created = await owner.post("/api/v1/watchlists", json={"name": "Mine", "items": [_GILT]})
        wl = created.json()
        item_id = wl["items"][0]["id"]

    async with make_client() as other:
        await _sign_up(other)
        assert wl["id"] not in await _lists(other)
        assert (await other.get(f"/api/v1/watchlists/{wl['id']}")).status_code == 404
        assert (
            await other.patch(f"/api/v1/watchlists/{wl['id']}", json={"name": "x"})
        ).status_code == 404
        assert (
            await other.post(f"/api/v1/watchlists/{wl['id']}/items", json=_FX)
        ).status_code == 404
        assert (
            await other.delete(f"/api/v1/watchlists/{wl['id']}/items/{item_id}")
        ).status_code == 404
        assert (await other.delete(f"/api/v1/watchlists/{wl['id']}")).status_code == 404


async def test_the_starter_lists_never_use_the_plans_watchlist_quota(
    make_client: ClientFactory,
) -> None:
    """The free plan allows 2 watchlists. The 2 starter lists every account
    is given are not the user's own: a free user can still create 2, and
    only a third is refused - whichever page they opened first."""
    async with make_client() as client:
        await _sign_up(client)
        for name in ("First", "Second"):
            r = await client.post("/api/v1/watchlists", json={"name": name})
            assert r.status_code == 201, r.text
        third = await client.post("/api/v1/watchlists", json={"name": "Third"})
        assert third.status_code == 403
        lists = list((await _lists(client)).values())
        assert sorted(w["name"] for w in lists if w["is_starter"]) == [
            "Global Sovereign 10Y", "Major Indices & FX",
        ]
        assert sorted(w["name"] for w in lists if not w["is_starter"]) == ["First", "Second"]
