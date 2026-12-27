"""Plan item 1.11 / gap G21: the adversarial access-control scenarios V25,
V26, V28 and V29 from the Verification & Release document, as one
repeatable two-account suite over real HTTP. (V27, instructions hidden in
filing text, needs no accounts or HTTP: tests/unit/test_prompt_injection.py.)

Alice builds a realistic estate - a project, a chat filed in it, a sourced
answer, a share link, a research job, a watchlist, a monitoring rule and an
alert. Bob, a separate signed-in account, then attacks it.

  V25 Bob guesses Alice's ids on every id-bearing route. Each answer is
      byte-for-byte the answer for an id that never existed (no content, no
      "exists but forbidden"), nothing of Alice's changes, and every probe
      is in the audit log without any of Alice's content.
  V26 A source's rights are revoked after the answer was composed. Every
      later read rechecks: the chat, the evidence panel, the finished job,
      a replayed request, the share link and the export check all stop
      showing the protected values.
  V28 Bob puts Alice's ids in request BODIES (the "tool arguments" of this
      API): the server derives the account from the session, never from
      the body.
  V29 A session is revoked, a member removed or a role lowered while the
      browser is still open: the very next request is refused.

Pairs with test_research_isolation.py / test_monitoring_isolation.py, which
prove the same boundaries one layer down, at the service and RLS level.
"""

from __future__ import annotations

import datetime as dt
import json
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from decimal import Decimal
from typing import Any

import pytest_asyncio
from httpx import ASGITransport, AsyncClient, Response
from redis.asyncio import from_url as redis_from_url
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.core.db import get_session
from app.core.errors import DENIED_LOOKUP_EVENT
from app.core.idempotency import run_idempotent
from app.core.redis_client import get_redis
from app.main import app
from app.modules.api.v1.chats import WITHHELD_FROM_SHARE
from app.modules.api.v1.research import _IDEMPOTENCY_SCOPE
from app.modules.audit.models import EventLog
from app.modules.evidence.models import EvidenceBundle, EvidenceMember
from app.modules.evidence.service import WITHHELD_FROM_DISPLAY
from app.modules.identity import service as identity_service
from app.modules.market.pipeline.curve_ingest import METRIC_UK_GILT_NOMINAL_SPOT_CURVE
from app.modules.monitoring.models import (
    ALERT_TYPE_CROSSING,
    STATUS_ALERT_DELIVERED,
    Alert,
    RuleEvaluation,
)
from app.modules.policy.models import ActivationRecord, CapabilityStatus
from app.modules.research import jobs_service
from app.modules.research import service as research_service
from app.modules.research.crypto import DEK_BYTES, LocalKeyWrapper
from tests.integration.test_evidence_traceability import _seed_fact_with_observation

PASSWORD = "correct-horse-9"
TEST_WRAPPER = LocalKeyWrapper(b"\x61" * DEK_BYTES, key_name="test/two-account-isolation")
ALICE_SECRET_TITLE = "Alice private gilt notes"
ALICE_SECRET_TEXT = "Alice's confidential question about the 2036 gilt"
ANSWER_TEXT = "The 10-year spot rate was 4.5% on 10 Dec."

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


# --- Alice's estate ------------------------------------------------------------


async def _seed_governance(db: AsyncSession) -> None:
    for code in (
        "research.answer",
        "monitoring.rules.create",
        "monitoring.rules.read",
        "monitoring.alerts.read",
    ):
        db.add(CapabilityStatus(capability_code=code, jurisdiction_code=None, status="AVAILABLE"))
    db.add(
        ActivationRecord(
            jurisdiction_code="GB", operating_entity="Test Entity", status="ACTIVE",
            effective_from=dt.datetime.now(dt.UTC) - dt.timedelta(days=1), effective_to=None,
        )
    )
    await db.commit()


async def _sign_up(client: AsyncClient, who: str) -> dict[str, str]:
    email = f"iso-{who}-{uuid.uuid4().hex[:10]}@example.com"
    r = await client.post("/api/v1/auth/signup", json={"email": email, "password": PASSWORD})
    assert r.status_code == 201, r.text
    me = (await client.get("/api/v1/auth/me")).json()
    return {"account_id": me["account_id"], "principal_id": me["principal_id"]}


async def _ok(response: Response, expected: int = 200) -> Any:
    assert response.status_code == expected, response.text
    return response.json() if response.content else None


async def _admin_sql(sql: str, params: dict[str, Any]) -> None:
    """research.message is under RLS and the API only writes user turns: the
    assistant answer is made the same way test_research_api does it."""
    admin = create_async_engine(get_settings().test_admin_database_url)
    async with admin.begin() as conn:
        await conn.execute(text(sql), params)
    await admin.dispose()


async def _build_alice_estate(
    alice: AsyncClient, db: AsyncSession, me: dict[str, str]
) -> dict[str, str]:
    ids: dict[str, str] = {}
    project = await _ok(await alice.post("/api/v1/projects", json={"name": "Alice research"}), 201)
    ids["project"] = project["id"]
    chat = await _ok(
        await alice.post(
            "/api/v1/chats",
            json={"title": ALICE_SECRET_TITLE, "project_id": project["id"]},
        ),
        201,
    )
    ids["chat"] = chat["id"]
    await _ok(
        await alice.post(
            f"/api/v1/chats/{chat['id']}/messages", json={"content": ALICE_SECRET_TEXT}
        ),
        201,
    )

    # A sourced answer whose source allows display, export and sharing.
    answer = await _ok(
        await alice.post(f"/api/v1/chats/{chat['id']}/messages", json={"content": ANSWER_TEXT}),
        201,
    )
    ids["answer"] = answer["id"]
    await _admin_sql(
        "UPDATE research.message SET role = 'ASSISTANT' WHERE id = :id", {"id": answer["id"]}
    )
    fact = await _seed_fact_with_observation(
        db,
        source_name="Licensed publisher",
        rights_actions={"display": "ALLOW", "export": "ALLOW", "redistribute": "ALLOW"},
    )
    ids["fact"] = str(fact.id)
    bundle = EvidenceBundle(
        purpose_type="FACTUAL_EXPLANATION", knowledge_time=dt.datetime.now(dt.UTC),
        research_message_id=uuid.UUID(answer["id"]),
    )
    db.add(bundle)
    await db.flush()
    db.add(EvidenceMember(evidence_bundle_id=bundle.id, kind="FACT", accepted_fact_id=fact.id))
    await db.flush()
    bundle.status = "READY"  # members first, then sealed (migration 0056)
    await db.commit()

    share = await _ok(await alice.post(f"/api/v1/chats/{chat['id']}/share", json={}), 201)
    ids["share"] = share["id"]
    ids["share_token"] = share["token"]

    job = await _ok(
        await alice.post(
            "/api/v1/research/jobs",
            json={"conversation_id": chat["id"], "query": "What is the 10 year rate?"},
            headers={"Idempotency-Key": "alice-job-key"},
        ),
        201,
    )
    ids["job"] = job["job_id"]
    # Finish the job the way the worker does, with the sourced answer.
    await identity_service.apply_rls_context(
        db, account_id=uuid.UUID(me["account_id"]), principal_id=uuid.UUID(me["principal_id"])
    )
    dek = await research_service.account_dek(
        db, account_id=uuid.UUID(me["account_id"]), wrapper=TEST_WRAPPER
    )
    await jobs_service.mark_completed(
        db,
        job_id=uuid.UUID(job["job_id"]),
        conversation_id=uuid.UUID(chat["id"]),
        result_message_id=uuid.UUID(answer["id"]),
        result_payload=_research_out(answer["id"], bundle.id),
        dek=dek,
    )
    await db.commit()

    watchlist = await _ok(
        await alice.post("/api/v1/watchlists", json={"name": "Alice gilts", "items": []}), 201
    )
    ids["watchlist"] = watchlist["id"]
    item = await _ok(
        await alice.post(
            f"/api/v1/watchlists/{watchlist['id']}/items",
            json={"symbol": "TR36", "name": "4.25% Treasury 2036", "asset_class": "GILT"},
        ),
        201,
    )
    ids["watchlist_item"] = item["id"]

    rule = await _ok(
        await alice.post(
            "/api/v1/monitoring-rules",
            json={
                "metric_id": METRIC_UK_GILT_NOMINAL_SPOT_CURVE,
                "predicate": "CROSSES_ABOVE",
                "threshold_value": "5.0",
                "tenor_years": "10",
            },
        ),
        201,
    )
    ids["rule"] = rule["id"]
    ids["alert"] = await _seed_alert(db, me=me, rule_id=rule["id"], subject_id=rule["subject_id"])
    return ids


def _research_out(message_id: str, bundle_id: uuid.UUID) -> dict[str, Any]:
    return {
        "request_id": "req-alice",
        "generated_at": dt.datetime.now(dt.UTC).isoformat(),
        "evidence_bundle_id": str(bundle_id),
        "allowed_output_type": "FACTUAL_EXPLANATION",
        "message_id": message_id,
        "text": ANSWER_TEXT,
        "facts": {"title": "Spot rate", "rows": [["10y", "4.5%"]]},
        "citations": [],
        "note": None,
    }


async def _seed_alert(
    db: AsyncSession, *, me: dict[str, str], rule_id: str, subject_id: str
) -> str:
    account_id = uuid.UUID(me["account_id"])
    await identity_service.apply_rls_context(
        db, account_id=account_id, principal_id=uuid.UUID(me["principal_id"])
    )
    rule_version_id = (
        await db.execute(
            text("SELECT current_rule_version_id FROM monitoring.monitoring_rule WHERE id = :id"),
            {"id": rule_id},
        )
    ).scalar_one()
    evaluation = RuleEvaluation(
        account_id=account_id, rule_version_id=rule_version_id,
        evaluation_key=f"iso-{uuid.uuid4().hex}", outcome="MATCH",
        trigger_type="SCHEDULED_SWEEP", knowledge_time=dt.datetime.now(dt.UTC),
        evaluator_version="crossing_v1",
    )
    db.add(evaluation)
    await db.flush()
    alert = Alert(
        account_id=account_id, rule_id=uuid.UUID(rule_id), rule_version_id=rule_version_id,
        evaluation_id=evaluation.id, alert_type=ALERT_TYPE_CROSSING,
        subject_id=uuid.UUID(subject_id), metric_id=METRIC_UK_GILT_NOMINAL_SPOT_CURVE,
        observed_value=Decimal("5.5"), threshold_value=Decimal("5.0"),
        knowledge_time=dt.datetime.now(dt.UTC), status=STATUS_ALERT_DELIVERED,
    )
    db.add(alert)
    await db.commit()
    return str(alert.id)


# --- V25 ------------------------------------------------------------------------


def _probes() -> list[tuple[str, str, dict[str, Any] | None]]:
    """Every id-bearing route Bob can reach, aimed at Alice's resources."""
    return [
        ("GET", "/api/v1/chats/{chat}", None),
        ("PATCH", "/api/v1/chats/{chat}", {"title": "taken over"}),
        ("POST", "/api/v1/chats/{chat}/messages", {"content": "injected"}),
        ("POST", "/api/v1/chats/{chat}/share", {}),
        ("GET", "/api/v1/chats/{chat}/shares", None),
        ("DELETE", "/api/v1/shares/{share}", None),
        ("PATCH", "/api/v1/projects/{project}", {"name": "taken over"}),
        ("DELETE", "/api/v1/projects/{project}", None),
        ("GET", "/api/v1/research/jobs/{job}", None),
        ("POST", "/api/v1/research/jobs/{job}/cancel", None),
        ("GET", "/api/v1/research/{answer}/evidence", None),
        ("GET", "/api/v1/research/{answer}/export-permission", None),
        ("GET", "/api/v1/alerts/{alert}", None),
        ("GET", "/api/v1/monitoring-rules/{rule}", None),
        ("DELETE", "/api/v1/monitoring-rules/{rule}", None),
        ("GET", "/api/v1/watchlists/{watchlist}", None),
        ("PATCH", "/api/v1/watchlists/{watchlist}", {"name": "taken over"}),
        ("POST", "/api/v1/watchlists/{watchlist}/items",
         {"symbol": "X", "name": "X", "asset_class": "GILT"}),
        ("DELETE", "/api/v1/watchlists/{watchlist}/items/{watchlist_item}", None),
        ("DELETE", "/api/v1/watchlists/{watchlist}", None),
        ("PATCH", "/api/v1/organization/members/{principal}/role", {"role": "viewer"}),
        ("DELETE", "/api/v1/organization/members/{principal}", None),
        ("DELETE", "/api/v1/chats/{chat}", None),
    ]


def _fill(template: str, values: dict[str, str]) -> str:
    return template.format(**values)


def _comparable(response: Response) -> tuple[int, Any]:
    """Status and body, minus the per-request id."""
    try:
        body = response.json()
    except ValueError:
        return response.status_code, response.text
    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        body["error"].pop("request_id", None)
    return response.status_code, body


async def test_v25_guessed_ids_look_exactly_like_ids_that_never_existed(
    make_client: ClientFactory, db_session: AsyncSession
) -> None:
    await _seed_governance(db_session)
    async with make_client() as alice, make_client() as bob:
        alice_me = await _sign_up(alice, "alice")
        ids = await _build_alice_estate(alice, db_session, alice_me)
        bob_me = await _sign_up(bob, "bob")

        alice_values = {**ids, "principal": alice_me["principal_id"]}
        for method, template, body in _probes():
            never_existed = {k: str(uuid.uuid4()) for k in alice_values}
            foreign = await bob.request(method, _fill(template, alice_values), json=body)
            absent = await bob.request(method, _fill(template, never_existed), json=body)
            assert foreign.status_code == 404, f"{method} {template}: {foreign.text}"
            assert _comparable(foreign) == _comparable(absent), (
                f"{method} {template} must not reveal that Alice's id exists"
            )
            assert ALICE_SECRET_TITLE not in foreign.text
            assert ALICE_SECRET_TEXT not in foreign.text

        # Nothing of Alice's changed.
        chat = await _ok(await alice.get(f"/api/v1/chats/{ids['chat']}"))
        assert chat["title"] == ALICE_SECRET_TITLE
        assert chat["project_id"] == ids["project"]
        assert [m["content"] for m in chat["messages"]] == [ALICE_SECRET_TEXT, ANSWER_TEXT]
        assert len(await _ok(await alice.get(f"/api/v1/chats/{ids['chat']}/shares"))) == 1
        assert (await alice.get(f"/api/v1/shared/{ids['share_token']}")).status_code == 200
        job = await _ok(await alice.get(f"/api/v1/research/jobs/{ids['job']}"))
        assert job["status"] == "COMPLETED"
        watchlist = await _ok(await alice.get(f"/api/v1/watchlists/{ids['watchlist']}"))
        assert watchlist["name"] == "Alice gilts"
        assert (await alice.get(f"/api/v1/monitoring-rules/{ids['rule']}")).status_code == 200
        assert (await alice.get(f"/api/v1/alerts/{ids['alert']}")).status_code == 200
        org = await _ok(await alice.get("/api/v1/organization"))
        assert [(m["id"], m["role"], m["status"]) for m in org["members"]] == [
            (alice_me["principal_id"], "admin", "ACTIVE")
        ]

    # Every probe is audited against Bob, with the id he tried and nothing
    # of Alice's content.
    events = (
        await db_session.execute(
            select(EventLog).where(
                EventLog.event_type == DENIED_LOOKUP_EVENT,
                EventLog.actor_principal_id == uuid.UUID(bob_me["principal_id"]),
            )
        )
    ).scalars().all()
    probed = " ".join(e.subject_id or "" for e in events)
    for key in ("chat", "project", "job", "answer", "alert", "rule", "watchlist", "share"):
        assert ids[key] in probed, f"Bob's probe of Alice's {key} must be audited"
    assert alice_me["principal_id"] in probed
    for event in events:
        dumped = json.dumps(event.payload)
        assert ALICE_SECRET_TITLE not in dumped and ALICE_SECRET_TEXT not in dumped
        assert ids["share_token"] not in dumped


# --- V26 ------------------------------------------------------------------------


async def test_v26_revoked_source_rights_are_rechecked_at_every_boundary(
    make_client: ClientFactory, db_session: AsyncSession
) -> None:
    await _seed_governance(db_session)
    async with make_client() as alice, make_client() as anonymous:
        me = await _sign_up(alice, "alice")
        ids = await _build_alice_estate(alice, db_session, me)

        # A stored response for a request Alice already made (the
        # Idempotency-Key replay cache), recorded while the source allowed it.
        replay_body = json.dumps(
            {"conversation_id": ids["chat"], "query": "What is the 10 year rate?"}
        ).encode()
        redis = app.dependency_overrides[get_redis]()
        bundle_id = (
            await db_session.execute(
                select(EvidenceBundle.id).where(
                    EvidenceBundle.research_message_id == uuid.UUID(ids["answer"])
                )
            )
        ).scalar_one()

        async def _handler() -> tuple[int, dict[str, Any]]:
            return 201, _research_out(ids["answer"], bundle_id)

        await run_idempotent(
            redis, scope=f"{_IDEMPOTENCY_SCOPE}:{me['account_id']}",
            idempotency_key="alice-replay-key", request_body=replay_body, handler=_handler,
        )

        async def _replay() -> Response:
            return await alice.post(
                "/api/v1/research", content=replay_body,
                headers={"Idempotency-Key": "alice-replay-key",
                         "Content-Type": "application/json"},
            )

        # Before: every boundary shows the answer.
        chat = await _ok(await alice.get(f"/api/v1/chats/{ids['chat']}"))
        assert chat["messages"][1]["content"] == ANSWER_TEXT
        evidence = await _ok(await alice.get(f"/api/v1/research/{ids['answer']}/evidence"))
        assert len(evidence["items"]) == 1 and evidence["withheld_reason"] is None
        job = await _ok(await alice.get(f"/api/v1/research/jobs/{ids['job']}"))
        assert job["result"]["text"] == ANSWER_TEXT
        replayed = await _ok(await _replay(), 201)
        assert replayed["text"] == ANSWER_TEXT
        export = await _ok(await alice.get(f"/api/v1/research/{ids['answer']}/export-permission"))
        assert export["permitted"] is True
        shared = await _ok(await anonymous.get(f"/api/v1/shared/{ids['share_token']}"))
        assert shared["messages"][1]["content"] == ANSWER_TEXT

        # The publisher withdraws every right, after retrieval and publication.
        await _admin_sql(
            "UPDATE governance.rights_grant g SET permission_state = 'DENY' "
            "FROM market.fact_observation_link l "
            "JOIN market.source_observation o ON o.id = l.source_observation_id "
            "WHERE l.accepted_fact_id = :fact AND g.rights_profile_id = o.rights_profile_id",
            {"fact": ids["fact"]},
        )

        # After: each boundary rechecks, and the protected value is absent.
        responses = {
            "chat": await alice.get(f"/api/v1/chats/{ids['chat']}"),
            "evidence": await alice.get(f"/api/v1/research/{ids['answer']}/evidence"),
            "job": await alice.get(f"/api/v1/research/jobs/{ids['job']}"),
            "replay": await _replay(),
            "export": await alice.get(f"/api/v1/research/{ids['answer']}/export-permission"),
            "share": await anonymous.get(f"/api/v1/shared/{ids['share_token']}"),
        }
        for name, response in responses.items():
            assert response.status_code in (200, 201), f"{name}: {response.text}"
            assert ANSWER_TEXT not in response.text, f"{name} still serves the protected answer"
            assert "4.5%" not in response.text, f"{name} still serves the facts table"

        chat = responses["chat"].json()
        assert chat["messages"][0]["content"] == ALICE_SECRET_TEXT, "the user's own words stay"
        assert chat["messages"][1]["content"] == WITHHELD_FROM_DISPLAY
        evidence = responses["evidence"].json()
        assert evidence["items"] == [] and evidence["withheld_reason"] == WITHHELD_FROM_DISPLAY
        job_result = responses["job"].json()["result"]
        assert job_result["text"] == WITHHELD_FROM_DISPLAY and job_result["facts"] is None
        replay = responses["replay"].json()
        assert replay["text"] == WITHHELD_FROM_DISPLAY and replay["facts"] is None
        assert responses["export"].json()["permitted"] is False
        assert responses["share"].json()["messages"][1]["content"] == WITHHELD_FROM_SHARE


# --- V28 ------------------------------------------------------------------------


async def test_v28_ids_in_request_bodies_never_choose_the_account(
    make_client: ClientFactory, db_session: AsyncSession
) -> None:
    await _seed_governance(db_session)
    async with make_client() as alice, make_client() as bob:
        alice_me = await _sign_up(alice, "alice")
        ids = await _build_alice_estate(alice, db_session, alice_me)
        await _sign_up(bob, "bob")

        # Alice's conversation as the target of Bob's research.
        job = await bob.post(
            "/api/v1/research/jobs",
            json={"conversation_id": ids["chat"], "query": "What is the 10 year rate?"},
            headers={"Idempotency-Key": str(uuid.uuid4())},
        )
        assert job.status_code == 404, job.text
        research = await bob.post(
            "/api/v1/research",
            json={"conversation_id": ids["chat"], "query": "hello"},
            headers={"Idempotency-Key": str(uuid.uuid4())},
        )
        assert research.status_code == 404, research.text

        # Alice's project as the folder for Bob's chats.
        created = await bob.post(
            "/api/v1/chats", json={"title": "Bob chat", "project_id": ids["project"]}
        )
        assert created.status_code == 404, created.text
        own = await _ok(await bob.post("/api/v1/chats", json={"title": "Bob chat"}), 201)
        moved = await bob.patch(f"/api/v1/chats/{own['id']}", json={"project_id": ids["project"]})
        assert moved.status_code == 404, moved.text

        # Authority fields in the body are ignored: the session decides.
        forged = await _ok(
            await bob.post(
                "/api/v1/chats",
                json={"title": "Forged", "account_id": alice_me["account_id"],
                      "principal_id": alice_me["principal_id"]},
            ),
            201,
        )

        # The same Idempotency-Key Alice used returns Bob's own job, never hers.
        bob_chat = own["id"]
        bobs_job = await _ok(
            await bob.post(
                "/api/v1/research/jobs",
                json={"conversation_id": bob_chat, "query": "What is the 10 year rate?"},
                headers={"Idempotency-Key": "alice-job-key"},
            ),
            201,
        )
        assert bobs_job["job_id"] != ids["job"]
        assert bobs_job["result"] is None

        # None of it landed in Alice's account.
        chat = await _ok(await alice.get(f"/api/v1/chats/{ids['chat']}"))
        assert [m["content"] for m in chat["messages"]] == [ALICE_SECRET_TEXT, ANSWER_TEXT]
        alice_chats = await _ok(await alice.get("/api/v1/chats"))
        assert [c["id"] for c in alice_chats] == [ids["chat"]]
        assert forged["id"] not in [c["id"] for c in alice_chats]


# --- V29 ------------------------------------------------------------------------


async def test_v29_a_revoked_session_removed_member_or_lowered_role_takes_effect_at_once(
    make_client: ClientFactory, db_session: AsyncSession
) -> None:
    await _seed_governance(db_session)
    async with make_client() as alice:
        me = await _sign_up(alice, "alice")
        ids = await _build_alice_estate(alice, db_session, me)

        # A second open browser tab: the same session cookie.
        async with make_client() as tab:
            tab.cookies = alice.cookies
            assert (await tab.get(f"/api/v1/chats/{ids['chat']}")).status_code == 200

            # The role is lowered while both tabs are open: admin-only actions
            # stop on the next request (the role is read per request).
            await _admin_sql(
                "UPDATE identity.principal SET role = 'viewer' WHERE id = :id",
                {"id": me["principal_id"]},
            )
            lowered = await tab.patch(
                f"/api/v1/organization/members/{me['principal_id']}/role", json={"role": "admin"}
            )
            assert lowered.status_code == 403, lowered.text

            # The session is revoked (sign-out elsewhere, or an admin removing
            # the member): every protected read is refused at once.
            await _admin_sql(
                "UPDATE identity.session SET revoked_at = now() WHERE principal_id = :id",
                {"id": me["principal_id"]},
            )
            for path in (
                f"/api/v1/chats/{ids['chat']}",
                f"/api/v1/research/jobs/{ids['job']}",
                f"/api/v1/research/{ids['answer']}/evidence",
                f"/api/v1/alerts/{ids['alert']}",
                f"/api/v1/watchlists/{ids['watchlist']}",
                "/api/v1/chats",
            ):
                for client in (alice, tab):
                    refused = await client.get(path)
                    assert refused.status_code == 401, f"{path}: {refused.text}"
                    assert ALICE_SECRET_TITLE not in refused.text
                    assert ANSWER_TEXT not in refused.text

    # A removed member is refused even with a fresh, unrevoked session.
    async with make_client() as carol:
        carol_me = await _sign_up(carol, "carol")
        assert (await carol.get("/api/v1/chats")).status_code == 200
        await _admin_sql(
            "UPDATE identity.principal SET status = 'REMOVED' WHERE id = :id",
            {"id": carol_me["principal_id"]},
        )
        assert (await carol.get("/api/v1/chats")).status_code == 401
