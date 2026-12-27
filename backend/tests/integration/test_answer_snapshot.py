"""AT10 (TAL-GAP-001 §14, G05/G15): late events cannot attach old citations
to a new answer, and what a stored answer shows stays one snapshot.

A real chat answer (the DMO's terms for 4 1/4% Treasury Stock 2036, the
research endpoint's fixture) is asked, then the source revises the fact.
The earlier answer keeps exactly what it cited; a late write cannot add to
or re-point its evidence (migration 0056); a new answer cites only the
revised fact; and the saved export of the earlier answer is that answer.
The revised coupon is test data for the revision, not a real DMO figure.
"""

from __future__ import annotations

import datetime as dt
import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import Range
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.evidence.models import EvidenceBundle, EvidenceMember
from app.modules.market.models import AcceptedFact, FactObservationLink
from app.modules.reference.models import Instrument
from tests.integration.test_research_endpoint import (
    ClientFactory,
    _ask,
    _new_chat,
    _seed_gilt_evidence_data,
    _seed_pdp_prerequisites,
    _signed_in,
    make_client,  # noqa: F401 - the fixture
)
from tests.integration.test_saved_research import _allow_export

_QUESTION = "tell me about the 2036 gilt"


async def _evidence(client: AsyncClient, message_id: str) -> dict[str, object]:
    r = await client.get(f"/api/v1/research/{message_id}/evidence")
    assert r.status_code == 200, r.text
    body: dict[str, object] = r.json()
    return body


def _coupons(evidence: dict[str, object]) -> list[str]:
    items = evidence["items"]
    assert isinstance(items, list)
    return [i["value"]["coupon_rate"] for i in items if i["value"] and "coupon_rate" in i["value"]]


async def _revise_coupon(db_session: AsyncSession, coupon: str) -> uuid.UUID:
    """The source revises the gilt's terms: the old fact is superseded and
    kept, the new one is ACTIVE and linked to the same observation."""
    instrument_id = (
        await db_session.execute(
            select(Instrument.id).where(Instrument.name == "4 1/4% Treasury Stock 2036")
        )
    ).scalar_one()
    old = (
        await db_session.execute(
            select(AcceptedFact).where(
                AcceptedFact.subject_id == instrument_id, AcceptedFact.status == "ACTIVE"
            )
        )
    ).scalar_one()
    link = (
        await db_session.execute(
            select(FactObservationLink).where(FactObservationLink.accepted_fact_id == old.id)
        )
    ).scalar_one()
    now = dt.datetime.now(dt.UTC)
    assert old.knowledge_range.lower is not None
    old.knowledge_range = Range(lower=old.knowledge_range.lower, upper=now, bounds="[)")
    old.status = "SUPERSEDED"
    await db_session.flush()
    new = AcceptedFact(
        subject_type=old.subject_type, subject_id=old.subject_id, metric_id=old.metric_id,
        valid_range=old.valid_range, knowledge_range=Range(lower=now, upper=None, bounds="[)"),
        value={**old.value, "coupon_rate": coupon}, status="ACTIVE",
    )
    db_session.add(new)
    await db_session.flush()
    old.superseded_by_id = new.id
    db_session.add(
        FactObservationLink(
            accepted_fact_id=new.id, source_observation_id=link.source_observation_id,
            role="PRIMARY",
        )
    )
    await db_session.commit()
    return old.id


async def test_a_revision_never_reaches_an_answer_already_given(
    make_client: ClientFactory, db_session: AsyncSession  # noqa: F811
) -> None:
    await _seed_pdp_prerequisites(db_session)
    await _seed_gilt_evidence_data(db_session)
    await _allow_export(db_session)
    async with make_client() as client:
        await _signed_in(client)
        chat_id = await _new_chat(client)

        first = await _ask(client, chat_id, _QUESTION)
        first_id = str(first["message_id"])
        first_evidence = await _evidence(client, first_id)
        assert _coupons(first_evidence) == ["4.25"]
        stored_before = {
            m["id"]: m["content"]
            for m in (await client.get(f"/api/v1/chats/{chat_id}")).json()["messages"]
        }

        old_fact_id = await _revise_coupon(db_session, "4.50")

        # A late write cannot add a citation to the answer already given...
        bundle_id = uuid.UUID(str(first_evidence["evidence_bundle_id"]))
        db_session.add(
            EvidenceMember(evidence_bundle_id=bundle_id, kind="FACT", accepted_fact_id=old_fact_id)
        )
        with pytest.raises(DBAPIError, match="sealed"):
            await db_session.flush()
        await db_session.rollback()
        # ...nor move that answer's evidence onto another message.
        with pytest.raises(DBAPIError, match="already belongs to message"):
            await db_session.execute(
                text(
                    "UPDATE evidence.evidence_bundle SET research_message_id = :other "
                    "WHERE id = :id"
                ),
                {"other": uuid.uuid4(), "id": bundle_id},
            )
        await db_session.rollback()
        # ...nor remove what it cited.
        with pytest.raises(DBAPIError, match="sealed"):
            await db_session.execute(
                text("DELETE FROM evidence.evidence_member WHERE evidence_bundle_id = :id"),
                {"id": bundle_id},
            )
        await db_session.rollback()

        # The new answer cites only the revised fact, in its own bundle.
        second = await _ask(client, chat_id, _QUESTION)
        second_id = str(second["message_id"])
        second_evidence = await _evidence(client, second_id)
        assert _coupons(second_evidence) == ["4.50"]
        assert second_evidence["evidence_bundle_id"] != first_evidence["evidence_bundle_id"]

        # The earlier answer still shows exactly what it showed.
        assert await _evidence(client, first_id) == first_evidence
        messages = (await client.get(f"/api/v1/chats/{chat_id}")).json()["messages"]
        assert next(m["content"] for m in messages if m["id"] == first_id) == (
            stored_before[first_id]
        )

        # Its saved export is that same answer and that same evidence.
        item = (
            await client.post("/api/v1/research/saved", json={"message_id": first_id})
        ).json()
        exported = await client.get(
            f"/api/v1/research/saved/{item['id']}/export", headers={"If-Match": '"1"'}
        )
        assert exported.status_code == 200, exported.text
        body = exported.json()
        assert body["answer"] == stored_before[first_id]
        assert body["evidence_bundle_id"] == first_evidence["evidence_bundle_id"]

    sealed = await db_session.get(EvidenceBundle, bundle_id)
    assert sealed is not None and sealed.status == "READY"
