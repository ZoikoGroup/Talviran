"""UAT-11 save / organise over real HTTP: a project is created, chats are
filed into it and moved out, it is renamed and deleted - each step true
again after a reload (a new client, a fresh sign-in, as a browser refresh
would be). Deleting a project never deletes its chats.

Talvrin has no guest mode (every chat needs a signed-in account), so there
is no guest-to-account transfer to test; the last test proves a visitor
who is not signed in can neither read nor create chats or projects.
"""

from __future__ import annotations

from typing import Any

from httpx import AsyncClient

from tests.integration.test_research_api import (
    PASSWORD,
    ClientFactory,
    _new_chat,
    _signed_in,
    make_client,  # noqa: F401 - fixture
)


async def _sign_in(client: AsyncClient, email: str) -> None:
    r = await client.post("/api/v1/auth/login", json={"email": email, "password": PASSWORD})
    assert r.status_code == 200, r.text


async def _projects(client: AsyncClient) -> dict[str, str]:
    r = await client.get("/api/v1/projects")
    assert r.status_code == 200, r.text
    return {p["id"]: p["name"] for p in r.json()}


async def _chats(client: AsyncClient) -> dict[str, dict[str, Any]]:
    r = await client.get("/api/v1/chats")
    assert r.status_code == 200, r.text
    return {c["id"]: c for c in r.json()}


async def test_a_project_organises_chats_through_every_step_and_a_reload(
    make_client: ClientFactory,  # noqa: F811
) -> None:
    async with make_client() as client:
        email = await _signed_in(client)
        created = await client.post("/api/v1/projects", json={"name": "Sovereign debt"})
        assert created.status_code == 201, created.text
        project = created.json()["id"]
        filed = await client.post(
            "/api/v1/chats", json={"model": "talvrin-go", "title": "Gilts", "project_id": project}
        )
        assert filed.status_code == 201, filed.text
        a = filed.json()["id"]
        b = await _new_chat(client, "Treasuries")
        moved = await client.patch(f"/api/v1/chats/{b}", json={"project_id": project})
        assert moved.status_code == 204
        renamed = await client.patch(f"/api/v1/projects/{project}", json={"name": "UK & US debt"})
        assert renamed.status_code == 204

    async with make_client() as reloaded:
        await _sign_in(reloaded, email)
        assert await _projects(reloaded) == {project: "UK & US debt"}
        chats = await _chats(reloaded)
        assert {chats[a]["project_id"], chats[b]["project_id"]} == {project}
        assert (chats[a]["title"], chats[b]["title"]) == ("Gilts", "Treasuries")
        out = await reloaded.patch(f"/api/v1/chats/{a}", json={"project_id": None})
        assert out.status_code == 204

    async with make_client() as reloaded:
        await _sign_in(reloaded, email)
        chats = await _chats(reloaded)
        assert chats[a]["project_id"] is None and chats[b]["project_id"] == project
        assert (await reloaded.delete(f"/api/v1/projects/{project}")).status_code == 204

    async with make_client() as reloaded:
        await _sign_in(reloaded, email)
        assert await _projects(reloaded) == {}
        chats = await _chats(reloaded)
        # Both chats survive the project, unfiled.
        assert {chats[a]["project_id"], chats[b]["project_id"]} == {None}
        assert (await reloaded.get(f"/api/v1/chats/{b}")).status_code == 200
        # A deleted project takes nothing new and cannot be renamed.
        assert (
            await reloaded.patch(f"/api/v1/chats/{a}", json={"project_id": project})
        ).status_code == 404
        assert (
            await reloaded.patch(f"/api/v1/projects/{project}", json={"name": "back"})
        ).status_code == 404
        assert (await reloaded.delete(f"/api/v1/projects/{project}")).status_code == 404


async def test_without_signing_in_there_is_no_chat_or_project_to_use(
    make_client: ClientFactory,  # noqa: F811
) -> None:
    async with make_client() as visitor:
        for method, path, body in (
            ("GET", "/api/v1/chats", None),
            ("POST", "/api/v1/chats", {"model": "talvrin-go"}),
            ("GET", "/api/v1/projects", None),
            ("POST", "/api/v1/projects", {"name": "x"}),
        ):
            r = await visitor.request(method, path, json=body)
            assert r.status_code == 401, (method, path, r.status_code)
