"""Plan item 2.6 (TAL-GAP-002 §10-11 INT-05.2, G15; TAL-GAP-003 V20, V38):
saved research through the HTTP API.

Save keeps a reference to one exact stored answer plus its view; reopening
reauthorizes it, shows that answer exactly as stored (never a fresh one),
names a newer revision without substituting it, and withholds the answer
once a source no longer allows display. A change quotes the version it
saw (If-Match) and a stale one gets 412.

The answer is a real one from the chat: the DMO's terms for 4 1/4%
Treasury Stock 2036 (test_research_endpoint's fixture).
"""

from __future__ import annotations

import uuid

from httpx import AsyncClient
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.evidence.service import WITHHELD_FROM_DISPLAY
from app.modules.rights.models import RightsGrant, RightsProfile
from tests.integration.test_research_endpoint import (
    ClientFactory,
    _ask,
    _new_chat,
    _seed_gilt_evidence_data,
    _seed_pdp_prerequisites,
    _signed_in,
    make_client,  # noqa: F401 - the fixture
)

_QUESTION = "tell me about the 2036 gilt"
_SAVED = "/api/v1/research/saved"


async def _answer(client: AsyncClient, chat_id: str) -> tuple[str, str]:
    """(message id, stored content) of a fresh answer to _QUESTION."""
    body = await _ask(client, chat_id, _QUESTION)
    assert body["evidence_bundle_id"] is not None
    message_id = str(body["message_id"])
    messages = (await client.get(f"/api/v1/chats/{chat_id}")).json()["messages"]
    stored = next(m["content"] for m in messages if m["id"] == message_id)
    return message_id, stored


async def _setup(db_session: AsyncSession) -> None:
    await _seed_pdp_prerequisites(db_session)
    await _seed_gilt_evidence_data(db_session)


async def test_save_and_reopen_the_exact_answer_with_its_view(
    make_client: ClientFactory, db_session: AsyncSession  # noqa: F811
) -> None:
    await _setup(db_session)
    async with make_client() as client:
        await _signed_in(client)
        chat_id = await _new_chat(client)
        message_id, stored = await _answer(client, chat_id)
        view = {"panel": "facts", "sort_column": "Coupon", "sort_direction": "desc",
                "row_filter": "2036"}

        saved = await client.post(_SAVED, json={"message_id": message_id, "view": view})
        assert saved.status_code == 201, saved.text
        assert saved.headers["ETag"] == '"1"'
        item = saved.json()
        assert item["answer"] == stored and item["displayable"] is True
        assert item["question"] == _QUESTION
        assert item["view"] == {**view, "units": None, "comparison_start": None,
                                "comparison_end": None, "scenario_result_id": None}
        assert item["newer_revision_id"] is None and item["corrected"] is False

        # Saving the same answer again keeps the one already saved.
        again = await client.post(_SAVED, json={"message_id": message_id})
        assert again.json()["id"] == item["id"] and again.json()["view"]["panel"] == "facts"

        listed = (await client.get(_SAVED)).json()
        assert [(i["id"], i["question"]) for i in listed] == [(item["id"], _QUESTION)]

        reopened = await client.get(f"{_SAVED}/{item['id']}")
        assert reopened.status_code == 200 and reopened.headers["ETag"] == '"1"'
        assert reopened.json()["answer"] == stored


async def test_a_stale_view_change_is_refused(
    make_client: ClientFactory, db_session: AsyncSession  # noqa: F811
) -> None:
    """Two tabs open version 1; the second to save is told to reopen."""
    await _setup(db_session)
    async with make_client() as client:
        await _signed_in(client)
        chat_id = await _new_chat(client)
        message_id, _ = await _answer(client, chat_id)
        item_id = (await client.post(_SAVED, json={"message_id": message_id})).json()["id"]

        first = await client.put(
            f"{_SAVED}/{item_id}/view", json={"panel": "evidence"}, headers={"If-Match": '"1"'}
        )
        assert first.status_code == 200 and first.headers["ETag"] == '"2"'
        assert first.json()["view"]["panel"] == "evidence"

        second = await client.put(
            f"{_SAVED}/{item_id}/view", json={"panel": "facts"}, headers={"If-Match": '"1"'}
        )
        assert second.status_code == 412
        assert second.json()["error"]["details"] == {"current_version": 2}
        unquoted = await client.put(f"{_SAVED}/{item_id}/view", json={"panel": "facts"})
        assert unquoted.status_code == 412
        assert (await client.get(f"{_SAVED}/{item_id}")).json()["view"]["panel"] == "evidence"


async def test_a_revision_is_named_never_substituted(
    make_client: ClientFactory, db_session: AsyncSession  # noqa: F811
) -> None:
    await _setup(db_session)
    async with make_client() as client:
        await _signed_in(client)
        chat_id = await _new_chat(client)
        first_id, first_stored = await _answer(client, chat_id)
        item_id = (await client.post(_SAVED, json={"message_id": first_id})).json()["id"]
        later_id, _ = await _answer(client, chat_id)

        revision = await client.post(
            f"{_SAVED}/{item_id}/revisions", json={"message_id": later_id},
            headers={"If-Match": '"1"'},
        )
        assert revision.status_code == 201, revision.text
        assert revision.json()["revision_of_id"] == item_id

        original = await client.get(f"{_SAVED}/{item_id}")
        body = original.json()
        assert body["answer"] == first_stored and body["message_id"] == first_id
        assert body["newer_revision_id"] == revision.json()["id"]
        assert original.headers["ETag"] == '"2"'

        # Only one revision per item: a second, even quoting the current
        # version, is refused rather than forking the line.
        third_id, _ = await _answer(client, chat_id)
        another = await client.post(
            f"{_SAVED}/{item_id}/revisions", json={"message_id": third_id},
            headers={"If-Match": '"2"'},
        )
        assert another.status_code == 412
        assert another.json()["error"]["details"] == {"current_version": 2}


async def test_an_earlier_answer_cannot_be_a_revision(
    make_client: ClientFactory, db_session: AsyncSession  # noqa: F811
) -> None:
    await _setup(db_session)
    async with make_client() as client:
        await _signed_in(client)
        chat_id = await _new_chat(client)
        earlier_id, _ = await _answer(client, chat_id)
        later_id, _ = await _answer(client, chat_id)
        item_id = (await client.post(_SAVED, json={"message_id": later_id})).json()["id"]
        refused = await client.post(
            f"{_SAVED}/{item_id}/revisions", json={"message_id": earlier_id},
            headers={"If-Match": '"1"'},
        )
        assert refused.status_code == 409
        assert (await client.get(f"{_SAVED}/{item_id}")).headers["ETag"] == '"1"'


async def test_reopening_rechecks_display_rights(
    make_client: ClientFactory, db_session: AsyncSession  # noqa: F811
) -> None:
    """The DMO source withdraws display: the saved answer is withheld on
    reopen, not served from what was saved."""
    await _setup(db_session)
    async with make_client() as client:
        await _signed_in(client)
        chat_id = await _new_chat(client)
        message_id, stored = await _answer(client, chat_id)
        item_id = (await client.post(_SAVED, json={"message_id": message_id})).json()["id"]

        await db_session.execute(
            update(RightsGrant)
            .where(
                RightsGrant.action == "display",
                RightsGrant.rights_profile_id.in_(
                    RightsProfile.__table__.select()
                    .with_only_columns(RightsProfile.id)
                    .where(RightsProfile.code == "uk-dmo.gilts")
                    .scalar_subquery()
                ),
            )
            .values(permission_state="DENY")
        )
        await db_session.commit()

        body = (await client.get(f"{_SAVED}/{item_id}")).json()
        assert body["displayable"] is False
        assert body["answer"] == WITHHELD_FROM_DISPLAY and stored not in body["answer"]


async def test_another_account_sees_nothing(
    make_client: ClientFactory, db_session: AsyncSession  # noqa: F811
) -> None:
    await _setup(db_session)
    async with make_client() as owner:
        await _signed_in(owner)
        chat_id = await _new_chat(owner)
        message_id, _ = await _answer(owner, chat_id)
        item_id = (await owner.post(_SAVED, json={"message_id": message_id})).json()["id"]
    async with make_client() as other:
        await _signed_in(other)
        assert (await other.get(_SAVED)).json() == []
        assert (await other.get(f"{_SAVED}/{item_id}")).status_code == 404
        assert (await other.post(_SAVED, json={"message_id": message_id})).status_code == 404
        changed = await other.put(
            f"{_SAVED}/{item_id}/view", json={"panel": "facts"}, headers={"If-Match": '"1"'}
        )
        assert changed.status_code == 404
        assert (await other.delete(f"{_SAVED}/{item_id}")).status_code == 404
    async with make_client() as anonymous:
        assert (await anonymous.get(_SAVED)).status_code == 401


async def test_a_view_holds_only_known_settings(
    make_client: ClientFactory, db_session: AsyncSession  # noqa: F811
) -> None:
    await _setup(db_session)
    async with make_client() as client:
        await _signed_in(client)
        chat_id = await _new_chat(client)
        message_id, _ = await _answer(client, chat_id)
        for view in (
            {"panel": "facts", "access_token": "abc"},
            {"comparison_start": "2026-02-01", "comparison_end": "2026-01-01"},
            {"scenario_result_id": str(uuid.uuid4())},
        ):
            refused = await client.post(_SAVED, json={"message_id": message_id, "view": view})
            assert refused.status_code == 422, view
        assert (await client.get(_SAVED)).json() == []

        item_id = (await client.post(_SAVED, json={"message_id": message_id})).json()["id"]
        assert (await client.delete(f"{_SAVED}/{item_id}")).status_code == 204
        assert (await client.get(f"{_SAVED}/{item_id}")).status_code == 404
