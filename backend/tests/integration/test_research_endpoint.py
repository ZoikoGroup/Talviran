"""POST /api/v1/research over HTTP: a real signed-in user, a real chat, the
Idempotency-Key contract (replay on same key+body, 409 on same key+different
body), and that it's reachable at all only when signed in.

Mirrors test_research_api.py's make_client/_signed_in/_new_chat pattern
(same per-test-engine reasoning) rather than importing it cross-file, since
each test file here is self-contained by convention.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from unittest.mock import AsyncMock, patch

import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from redis.asyncio import from_url as redis_from_url
from sqlalchemy.dialects.postgresql import Range
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.core.db import get_session
from app.core.redis_client import get_redis
from app.main import app
from app.modules.ai_gateway.gateway import InterpretResult, InvokeRejected, InvokeResult
from app.modules.evidence.service import SEED_GILT_ISIN
from app.modules.market.models import (
    AcceptedFact,
    Dataset,
    FactObservationLink,
    Source,
    SourceArtifact,
    SourceObservation,
)
from app.modules.market.pipeline.stages import METRIC_GILT_REFERENCE_TERMS
from app.modules.policy.models import ActivationRecord, CapabilityStatus
from app.modules.reference.models import Instrument, InstrumentAlias, Issuer
from app.modules.research.crypto import DEK_BYTES, LocalKeyWrapper
from app.modules.rights.models import RightsGrant, RightsProfile
from tests.integration.test_document_replay import _at as _jan
from tests.integration.test_document_replay import _seed_document as _seed_replay_document

PASSWORD = "correct-horse-9"
TEST_WRAPPER = LocalKeyWrapper(b"\x33" * DEK_BYTES, key_name="test/research-endpoint")


def _email() -> str:
    return f"research-{uuid.uuid4().hex[:12]}@example.com"


ClientFactory = Callable[[], AbstractAsyncContextManager[AsyncClient]]


@pytest_asyncio.fixture
async def make_client(supabase_http: AsyncClient) -> AsyncIterator[ClientFactory]:
    from app.modules.api.v1 import auth as auth_module
    from app.modules.api.v1 import deps

    settings = get_settings()
    engine = create_async_engine(settings.test_database_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    # get_redis() is the same process-level-singleton-bound-to-one-event-loop
    # pattern as app.core.db's engine (the Week 3 lesson) - a fresh client
    # per test, not the cached singleton, or the second test in a run hits
    # "Event loop is closed" against a connection from a torn-down loop.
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


async def test_research_round_trips_into_the_chat(
    make_client: ClientFactory, db_session: AsyncSession
) -> None:
    await _seed_pdp_prerequisites(db_session)
    async with make_client() as client:
        await _signed_in(client)
        chat_id = await _new_chat(client)

        r = await client.post(
            "/api/v1/research",
            json={"conversation_id": chat_id, "query": "should I buy this gilt?"},
            headers={"Idempotency-Key": str(uuid.uuid4())},
        )
        assert r.status_code == 201, r.text
        body = r.json()
        assert "can't tell you whether to buy" in body["text"]
        assert body["allowed_output_type"] == "NEUTRAL_EDUCATION"
        assert body["evidence_bundle_id"] is None

        got = await client.get(f"/api/v1/chats/{chat_id}")
        messages = got.json()["messages"]
        assert [m["role"] for m in messages] == ["USER", "ASSISTANT"]
        assert messages[0]["content"] == "should I buy this gilt?"
        assert messages[1]["content"] == body["text"]


async def test_replaying_the_same_idempotency_key_does_not_duplicate(
    make_client: ClientFactory, db_session: AsyncSession
) -> None:
    await _seed_pdp_prerequisites(db_session)
    async with make_client() as client:
        await _signed_in(client)
        chat_id = await _new_chat(client)
        key = str(uuid.uuid4())
        payload = {"conversation_id": chat_id, "query": "what is accrued interest?"}

        first = await client.post(
            "/api/v1/research", json=payload, headers={"Idempotency-Key": key}
        )
        second = await client.post(
            "/api/v1/research", json=payload, headers={"Idempotency-Key": key}
        )
        assert first.status_code == 201
        assert second.status_code == 201
        assert first.json() == second.json()

        got = await client.get(f"/api/v1/chats/{chat_id}")
        assert len(got.json()["messages"]) == 2, "a replay must not append a second turn"


async def test_same_key_different_body_is_a_conflict(
    make_client: ClientFactory, db_session: AsyncSession
) -> None:
    await _seed_pdp_prerequisites(db_session)
    async with make_client() as client:
        await _signed_in(client)
        chat_id = await _new_chat(client)
        key = str(uuid.uuid4())

        first = await client.post(
            "/api/v1/research",
            json={"conversation_id": chat_id, "query": "what is accrued interest?"},
            headers={"Idempotency-Key": key},
        )
        second = await client.post(
            "/api/v1/research",
            json={"conversation_id": chat_id, "query": "a completely different question"},
            headers={"Idempotency-Key": key},
        )
        assert first.status_code == 201
        assert second.status_code == 409


async def test_missing_idempotency_key_is_rejected(
    make_client: ClientFactory, db_session: AsyncSession
) -> None:
    await _seed_pdp_prerequisites(db_session)
    async with make_client() as client:
        await _signed_in(client)
        chat_id = await _new_chat(client)
        r = await client.post(
            "/api/v1/research", json={"conversation_id": chat_id, "query": "hello"}
        )
        assert r.status_code == 422


async def test_idempotency_cache_does_not_leak_across_tenants(
    make_client: ClientFactory, db_session: AsyncSession
) -> None:
    """G10 gap: run_idempotent (core/idempotency.py) returns a stored
    response before any permission check runs - its own docstring already
    flagged "scope should be widened to include principal_id once real auth
    exists", which has been true since P2, but the call site here was never
    updated, so the Redis key was keyed only on the client-supplied
    Idempotency-Key header plus a hash of the raw request body - nothing
    about the authenticated caller. Reusing another tenant's exact
    Idempotency-Key value together with their exact request bytes (a
    replayed/leaked request, a shared proxy log, a retried request captured
    somewhere) must still 404 the same way reusing their conversation_id
    normally does (test_unknown_conversation_is_not_found) - never silently
    replay their cached research answer, message_id, or citations back to a
    different account.
    """
    await _seed_pdp_prerequisites(db_session)

    async with make_client() as owner:
        await _signed_in(owner)
        chat_id = await _new_chat(owner)
        key = str(uuid.uuid4())
        payload = {"conversation_id": chat_id, "query": "what is accrued interest?"}
        first = await owner.post(
            "/api/v1/research", json=payload, headers={"Idempotency-Key": key}
        )
        assert first.status_code == 201, first.text

    async with make_client() as attacker:
        await _signed_in(attacker)
        # Byte-identical Idempotency-Key and body to the owner's own request
        # above, down to reusing the owner's conversation_id verbatim - this
        # is deliberately not "a stranger's random guess", it's "whoever
        # later holds this exact header+body pair, however they came by it".
        replay = await attacker.post(
            "/api/v1/research", json=payload, headers={"Idempotency-Key": key}
        )
        assert replay.status_code == 404, (
            "a cross-tenant Idempotency-Key+body collision must fall through "
            "to the real ownership check, never replay the first tenant's "
            f"cached answer: {replay.text}"
        )


async def test_research_requires_a_session(make_client: ClientFactory) -> None:
    async with make_client() as client:
        r = await client.post(
            "/api/v1/research",
            json={"conversation_id": str(uuid.uuid4()), "query": "hello"},
            headers={"Idempotency-Key": str(uuid.uuid4())},
        )
        assert r.status_code == 401


async def test_unknown_conversation_is_not_found(
    make_client: ClientFactory, db_session: AsyncSession
) -> None:
    await _seed_pdp_prerequisites(db_session)
    async with make_client() as client:
        await _signed_in(client)
        r = await client.post(
            "/api/v1/research",
            json={"conversation_id": str(uuid.uuid4()), "query": "hello"},
            headers={"Idempotency-Key": str(uuid.uuid4())},
        )
        assert r.status_code == 404


# ---------------------------------------------------------------- GET evidence


async def _seed_gilt_evidence_data(session: AsyncSession) -> None:
    issuer = Issuer(name="HM Treasury", country_code="GB", status="ACTIVE")
    session.add(issuer)
    await session.flush()
    instrument = Instrument(
        issuer_id=issuer.id, instrument_type="FI_SOVEREIGN",
        name="4 1/4% Treasury Stock 2036", currency_code="GBP", status="ACTIVE",
    )
    session.add(instrument)
    await session.flush()
    session.add(
        InstrumentAlias(instrument_id=instrument.id, alias_type="ISIN", alias_value=SEED_GILT_ISIN)
    )
    fact = AcceptedFact(
        subject_type="INSTRUMENT", subject_id=instrument.id,
        metric_id=METRIC_GILT_REFERENCE_TERMS,
        valid_range=Range(
            lower=dt.datetime(2003, 2, 27, tzinfo=dt.UTC), upper=None, bounds="[)"
        ),
        knowledge_range=Range(lower=dt.datetime.now(dt.UTC), upper=None, bounds="[)"),
        value={
            "instrument_name": "4 1/4% Treasury Stock 2036", "gilt_type": "CONVENTIONAL",
            "coupon_rate": "4.25", "redemption_date": "2036-03-07",
            "first_issue_date": "2003-02-27", "dividend_dates": "07-Mar and 07-Sep",
        },
        status="ACTIVE",
    )
    session.add(fact)
    profile = RightsProfile(code="uk-dmo.gilts", status="ACTIVE")
    session.add(profile)
    await session.flush()
    session.add(
        RightsGrant(rights_profile_id=profile.id, action="display", permission_state="ALLOW")
    )
    # Link the fact to a source observation under that profile, as real
    # ingestion always does: /evidence rechecks display rights through
    # this link and fails closed on a fact with no known source.
    source = Source(code=f"test-dmo-{uuid.uuid4().hex[:8]}", name="UK DMO (test)")
    session.add(source)
    await session.flush()
    dataset = Dataset(source_id=source.id, code="test-gilts", name="Test gilts")
    session.add(dataset)
    await session.flush()
    artifact = SourceArtifact(
        dataset_id=dataset.id, sha256=uuid.uuid4().hex + uuid.uuid4().hex,
        storage_ref="test://fixture", media_type="application/json", byte_length=1,
        retrieved_at=dt.datetime.now(dt.UTC),
    )
    session.add(artifact)
    await session.flush()
    observation = SourceObservation(
        source_artifact_id=artifact.id, rights_profile_id=profile.id,
        subject_type="INSTRUMENT", subject_id=instrument.id,
        metric_id=METRIC_GILT_REFERENCE_TERMS,
        semantic_observation_key=uuid.uuid4().hex, raw_value=fact.value,
        valid_from=dt.date(2003, 2, 27), observed_at=dt.datetime.now(dt.UTC),
    )
    session.add(observation)
    await session.flush()
    session.add(
        FactObservationLink(
            accepted_fact_id=fact.id, source_observation_id=observation.id, role="PRIMARY"
        )
    )
    await session.commit()


async def test_evidence_is_retrievable_for_a_facts_backed_reply(
    make_client: ClientFactory, db_session: AsyncSession
) -> None:
    await _seed_pdp_prerequisites(db_session)
    await _seed_gilt_evidence_data(db_session)
    async with make_client() as client:
        await _signed_in(client)
        chat_id = await _new_chat(client)

        posted = await client.post(
            "/api/v1/research",
            json={"conversation_id": chat_id, "query": "tell me about the 2036 gilt"},
            headers={"Idempotency-Key": str(uuid.uuid4())},
        )
        assert posted.status_code == 201, posted.text
        message_id = posted.json()["message_id"]
        assert posted.json()["evidence_bundle_id"] is not None

        got = await client.get(f"/api/v1/research/{message_id}/evidence")
        assert got.status_code == 200
        body = got.json()
        assert body["evidence_bundle_id"] == posted.json()["evidence_bundle_id"]
        assert body["status"] == "READY"
        assert len(body["items"]) >= 1
        assert any(item["metric_id"] == METRIC_GILT_REFERENCE_TERMS for item in body["items"])


# ------------------------------------------------------------- ai_gateway wiring


async def test_gateway_success_replaces_the_rule_based_text(
    make_client: ClientFactory, db_session: AsyncSession
) -> None:
    """P4b ai_gateway A0+A1+A2 wired into the real /research path (proven
    live against real Groq before this was written - see
    app/modules/ai_gateway/gateway.py's own docstring). invoke_model is
    patched rather than routed through the shared HttpDep client -
    that client is already committed to FakeSupabaseAuth's transport in
    this file's make_client fixture (auth_module._http), which 404s
    anything that isn't a Supabase endpoint, so a provider-level mock
    would only ever exercise the failure path, not success.
    """
    await _seed_pdp_prerequisites(db_session)
    await _seed_gilt_evidence_data(db_session)
    fake_result = InvokeResult(
        execution_id=uuid.uuid4(), text="AI-composed answer.", finish_reason="stop"
    )

    async with make_client() as client:
        await _signed_in(client)
        chat_id = await _new_chat(client)

        with patch(
            "app.modules.api.v1.research.invoke_model", AsyncMock(return_value=fake_result)
        ):
            posted = await client.post(
                "/api/v1/research",
                json={"conversation_id": chat_id, "query": "tell me about the 2036 gilt"},
                headers={"Idempotency-Key": str(uuid.uuid4())},
            )
        assert posted.status_code == 201, posted.text
        body = posted.json()
        assert body["text"] == "AI-composed answer."
        # The rule-based branch's own facts/citations/evidence_bundle_id
        # are untouched - the Gateway only ever replaces the prose.
        assert body["facts"] is not None
        assert body["evidence_bundle_id"] is not None


async def test_gateway_rejection_falls_back_to_the_rule_based_text(
    make_client: ClientFactory, db_session: AsyncSession
) -> None:
    """"AI is fully removable" as a real, tested product invariant, not
    just a doctrine statement - every other test in this file already
    proves this implicitly (none of them seed an ai_gateway registry, so
    invoke_model rejects for real on every call), but this one asserts it
    explicitly against the exact rule-based text so a future change that
    breaks the fallback can't hide behind "the other tests still passed."
    """
    await _seed_pdp_prerequisites(db_session)
    await _seed_gilt_evidence_data(db_session)

    async with make_client() as client:
        await _signed_in(client)
        chat_id = await _new_chat(client)

        with patch(
            "app.modules.api.v1.research.invoke_model",
            AsyncMock(return_value=InvokeRejected(reason="no PRODUCTION model registered")),
        ):
            posted = await client.post(
                "/api/v1/research",
                json={"conversation_id": chat_id, "query": "tell me about the 2036 gilt"},
                headers={"Idempotency-Key": str(uuid.uuid4())},
            )
        assert posted.status_code == 201, posted.text
        # The rule-based reply's own fixed wording (evidence.service's
        # _gilt_facts_reply) - not anything a model could have produced.
        assert "canonical terms" in posted.json()["text"]


async def test_ai_declination_keeps_the_rule_based_text(
    make_client: ClientFactory, db_session: AsyncSession
) -> None:
    """AI composition may enrich the rule-based answer, never negate it
    (finding F10, 2026-10-15). Same setup as
    test_gateway_success_replaces_the_rule_based_text - only the model's
    text differs, and that difference is the whole point: a model
    answering "the evidence does not contain... therefore I cannot answer"
    is declining to answer at all, so the platform's own answer has to
    survive it. Found live when the curated accrued-interest explanation
    (which states ACT/ACT (ICMA), and whose accepted fact says the same)
    came back as "the evidence does not define ACT/ACT".
    """
    await _seed_pdp_prerequisites(db_session)
    await _seed_gilt_evidence_data(db_session)
    declination = InvokeResult(
        execution_id=uuid.uuid4(),
        text=(
            "The provided evidence does not contain any information regarding "
            "this instrument. Therefore, I cannot answer the question based "
            "on the available data."
        ),
        finish_reason="stop",
    )

    async with make_client() as client:
        await _signed_in(client)
        chat_id = await _new_chat(client)

        with patch(
            "app.modules.api.v1.research.invoke_model", AsyncMock(return_value=declination)
        ):
            posted = await client.post(
                "/api/v1/research",
                json={"conversation_id": chat_id, "query": "tell me about the 2036 gilt"},
                headers={"Idempotency-Key": str(uuid.uuid4())},
            )
        assert posted.status_code == 201, posted.text
        body = posted.json()
        # the rule-based prose survived the refusal ...
        assert "canonical terms" in body["text"]
        assert body["text"] != declination.text
        # ... and the evidence layer is untouched either way.
        assert body["facts"] is not None
        assert body["evidence_bundle_id"] is not None


async def test_evidence_is_empty_not_404_for_a_reply_with_no_bundle(
    make_client: ClientFactory, db_session: AsyncSession
) -> None:
    await _seed_pdp_prerequisites(db_session)
    async with make_client() as client:
        await _signed_in(client)
        chat_id = await _new_chat(client)

        posted = await client.post(
            "/api/v1/research",
            json={"conversation_id": chat_id, "query": "should I buy this gilt?"},
            headers={"Idempotency-Key": str(uuid.uuid4())},
        )
        assert posted.status_code == 201
        message_id = posted.json()["message_id"]

        got = await client.get(f"/api/v1/research/{message_id}/evidence")
        assert got.status_code == 200
        assert got.json() == {
            "evidence_bundle_id": None, "purpose_type": None, "status": None, "items": [],
            "withheld_reason": None,
        }


async def test_evidence_for_unknown_message_is_not_found(
    make_client: ClientFactory, db_session: AsyncSession
) -> None:
    await _seed_pdp_prerequisites(db_session)
    async with make_client() as client:
        await _signed_in(client)
        got = await client.get(f"/api/v1/research/{uuid.uuid4()}/evidence")
        assert got.status_code == 404


async def test_evidence_requires_a_session(make_client: ClientFactory) -> None:
    async with make_client() as client:
        got = await client.get(f"/api/v1/research/{uuid.uuid4()}/evidence")
        assert got.status_code == 401


async def test_another_signed_in_user_cannot_read_someone_elses_evidence(
    make_client: ClientFactory, db_session: AsyncSession
) -> None:
    await _seed_pdp_prerequisites(db_session)
    await _seed_gilt_evidence_data(db_session)
    async with make_client() as alice, make_client() as bob:
        await _signed_in(alice)
        chat_id = await _new_chat(alice)
        posted = await alice.post(
            "/api/v1/research",
            json={"conversation_id": chat_id, "query": "tell me about the 2036 gilt"},
            headers={"Idempotency-Key": str(uuid.uuid4())},
        )
        message_id = posted.json()["message_id"]

        await _signed_in(bob)
        got = await bob.get(f"/api/v1/research/{message_id}/evidence")
        assert got.status_code == 404


# ------------------------------------------------------------------------------
# Query interpretation (2026-12-10): a message the routing doesn't recognise,
# or a follow-up, is restated by the AI Gateway and answered by the same
# deterministic routing; with the Gateway unavailable nothing changes. The
# Gateway call itself is covered in test_ai_gateway.py - here it is replaced,
# so each test controls exactly what "the model" restated.

_INTERPRET = "app.modules.api.v1.research.interpret_query"


def _restated(question: str) -> AsyncMock:
    return AsyncMock(return_value=InterpretResult(execution_id=uuid.uuid4(), question=question))


async def _ask(client: AsyncClient, chat_id: str, query: str) -> dict[str, object]:
    r = await client.post(
        "/api/v1/research",
        json={"conversation_id": chat_id, "query": query},
        headers={"Idempotency-Key": str(uuid.uuid4())},
    )
    assert r.status_code == 201, r.text
    body: dict[str, object] = r.json()
    return body


async def test_an_unrecognised_wording_is_restated_and_answered(
    make_client: ClientFactory, db_session: AsyncSession
) -> None:
    await _seed_pdp_prerequisites(db_session)
    interpret = _restated("What can you do?")
    async with make_client() as client:
        await _signed_in(client)
        chat_id = await _new_chat(client)
        with patch(_INTERPRET, interpret):
            body = await _ask(client, chat_id, "hmm so what sort of stuff do you handle")

        text = str(body["text"])
        assert text.startswith('**Read as:** "What can you do?"')
        assert "Right now I can answer" in text
        interpret.assert_awaited_once()

        messages = (await client.get(f"/api/v1/chats/{chat_id}")).json()["messages"]
        # The chat keeps what the user actually typed.
        assert messages[0]["content"] == "hmm so what sort of stuff do you handle"
        assert messages[1]["content"].startswith("**Read as:**")


async def test_a_follow_up_is_read_with_the_earlier_turns(
    make_client: ClientFactory, db_session: AsyncSession
) -> None:
    await _seed_pdp_prerequisites(db_session)
    interpret = _restated("What can you do?")
    async with make_client() as client:
        await _signed_in(client)
        chat_id = await _new_chat(client)
        with patch(_INTERPRET, interpret):
            await _ask(client, chat_id, "what can you do")
            interpret.assert_not_awaited()  # recognised as typed: no AI call

            body = await _ask(client, chat_id, "and the rest of it?")

        interpret.assert_awaited_once()
        assert interpret.await_args is not None
        kwargs = interpret.await_args.kwargs
        assert kwargs["message"] == "and the rest of it?"
        history = [(t.role, t.text) for t in kwargs["history"]]
        assert history[0] == ("user", "what can you do")
        assert history[1][0] == "assistant"
        assert len(history) == 2  # the message being answered is not history
        assert str(body["text"]).startswith('**Read as:** "What can you do?"')


async def test_with_the_gateway_unavailable_the_answer_is_unchanged(
    make_client: ClientFactory, db_session: AsyncSession
) -> None:
    await _seed_pdp_prerequisites(db_session)
    rejected = AsyncMock(return_value=InvokeRejected(reason="no PRODUCTION model"))
    async with make_client() as client:
        await _signed_in(client)
        chat_id = await _new_chat(client)
        with patch(_INTERPRET, rejected):
            body = await _ask(client, chat_id, "hmm so what sort of stuff do you handle")

    text = str(body["text"])
    assert text.startswith('You asked: "hmm so what sort of stuff do you handle"')
    assert "Read as" not in text


async def test_a_restatement_that_still_matches_nothing_keeps_the_original_reply(
    make_client: ClientFactory, db_session: AsyncSession
) -> None:
    await _seed_pdp_prerequisites(db_session)
    interpret = _restated("What is the weather in London tomorrow?")
    async with make_client() as client:
        await _signed_in(client)
        chat_id = await _new_chat(client)
        with patch(_INTERPRET, interpret):
            body = await _ask(client, chat_id, "weather in london tmrw?")

    interpret.assert_awaited_once()
    text = str(body["text"])
    assert text.startswith('You asked: "weather in london tmrw?"')
    assert "Read as" not in text


async def test_greetings_and_advice_requests_are_never_sent_for_interpretation(
    make_client: ClientFactory, db_session: AsyncSession
) -> None:
    await _seed_pdp_prerequisites(db_session)
    interpret = _restated("What can you do?")
    async with make_client() as client:
        await _signed_in(client)
        chat_id = await _new_chat(client)
        with patch(_INTERPRET, interpret):
            await _ask(client, chat_id, "hi")
            advice = await _ask(client, chat_id, "should I buy it?")

    interpret.assert_not_awaited()
    assert "can't tell you whether to buy" in str(advice["text"])


# ------------------------------------------- past replay (plan item 2.5, V18)

_LATER_STORY = "In February 2026 the DMO went on to publish revised yield formulae."


async def test_v18_no_model_words_reach_a_past_replay_without_evidence(
    make_client: ClientFactory, db_session: AsyncSession
) -> None:
    """The only document on the topic was published after the cutoff, and
    the model is primed with a story about that later event: neither its
    rewording nor its restatement of the question is used. The answer says
    nothing eligible was public, instead of a confident retrospective."""
    await _seed_pdp_prerequisites(db_session)
    # The endpoint reads through its own session, so the seed is committed.
    title = await _seed_replay_document(
        db_session, published=_jan(1, month=2), fetched=_jan(2, month=2)
    )
    await db_session.commit()
    compose = AsyncMock(
        return_value=InvokeResult(
            execution_id=uuid.uuid4(), text=_LATER_STORY, finish_reason="stop"
        )
    )
    interpret = _restated("What are nominal redemption yields?")
    async with make_client() as client:
        await _signed_in(client)
        chat_id = await _new_chat(client)
        with (
            patch("app.modules.api.v1.research.invoke_model", compose),
            patch(_INTERPRET, interpret),
        ):
            body = await _ask(
                client, chat_id,
                "What was public by 15 January 2026 about nominal redemption yields?",
            )

    text = str(body["text"])
    assert _LATER_STORY not in text and title not in text and "Read as" not in text
    assert "No document Talvrin holds on this was public by the end of 2026-01-15" in text
    assert body["evidence_bundle_id"] is None
    compose.assert_not_awaited()
    interpret.assert_not_awaited()


async def test_v18_an_eligible_replay_keeps_its_own_words(
    make_client: ClientFactory, db_session: AsyncSession
) -> None:
    """With eligible evidence the replay is answered, still in its own
    deterministic words: the model is never asked to retell it."""
    await _seed_pdp_prerequisites(db_session)
    title = await _seed_replay_document(db_session, published=_jan(10), fetched=_jan(11))
    await db_session.commit()
    compose = AsyncMock(
        return_value=InvokeResult(
            execution_id=uuid.uuid4(), text=_LATER_STORY, finish_reason="stop"
        )
    )
    async with make_client() as client:
        await _signed_in(client)
        chat_id = await _new_chat(client)
        with patch("app.modules.api.v1.research.invoke_model", compose):
            body = await _ask(
                client, chat_id,
                "What was public by 15 January 2026 about nominal redemption yields?",
            )

    text = str(body["text"])
    assert _LATER_STORY not in text
    assert f"{title} (published 2026-01-10 12:00 UTC, as the source states)" in text
    assert body["evidence_bundle_id"] is not None
    compose.assert_not_awaited()
