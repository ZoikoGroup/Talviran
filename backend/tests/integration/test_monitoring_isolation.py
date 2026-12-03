"""Cross-tenant attacks against every account-scoped monitoring table
(G21: "tenant ... enforcement across retrieval ... Zero unauthorized
disclosure in adversarial matrix").

monitoring_rule/monitoring_rule_version/rule_evaluation/alert all carry
FORCE ROW LEVEL SECURITY (alembic/versions/8083d877d010_0014_monitoring_rules_
and_evaluations.py, 7501ba01d29b_0015_monitoring_alerts.py) - this file proves
that boundary the same way test_research_isolation.py already proves it for
research.conversation/message: act as tenant B and go after tenant A's rows
directly, by primary key, with the ids in hand - the position an attacker
reaches after an IDOR bug or a leaked identifier.

Every assertion here is about the *database* boundary (RLS), not the service
layer - the two are independent defenses (SEC-001 §11), and until this file
existed, monitoring's RLS policies were schema-enforced but never explicitly
proven by an adversarial test the way research's already were.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, cast

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import CursorResult, Result, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.identity import service as identity_service
from app.modules.monitoring.models import (
    PREDICATE_CROSSES_ABOVE,
    STATUS_ALERT_CREATED,
    STATUS_ARMED,
    SUBJECT_TYPE_INSTRUMENT,
    Alert,
    MonitoringRule,
    MonitoringRuleVersion,
    RuleEvaluation,
)

PASSWORD = "correct-horse-9"


def _rows_affected(result: Result[Any]) -> int:
    return cast("CursorResult[Any]", result).rowcount


@dataclass(frozen=True)
class Tenant:
    account_id: uuid.UUID
    principal_id: uuid.UUID


def _email() -> str:
    return f"mon-iso-{uuid.uuid4().hex[:12]}@example.com"


async def _make_tenant(session: AsyncSession, http: httpx.AsyncClient) -> Tenant:
    login = await identity_service.register(
        session, email=_email(), password=PASSWORD, http=http
    )
    await session.commit()
    return Tenant(
        account_id=login.identity.account_id, principal_id=login.identity.principal_id
    )


async def _act_as(session: AsyncSession, tenant: Tenant) -> None:
    """RLS context is transaction-local (set_config(..., true)) - every
    commit drops it, so it must be re-applied after each commit, exactly
    as test_research_isolation.py's own helper does."""
    await identity_service.apply_rls_context(
        session, account_id=tenant.account_id, principal_id=tenant.principal_id
    )


@pytest_asyncio.fixture
async def alice(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient
) -> AsyncIterator[Tenant]:
    yield await _make_tenant(db_session, supabase_http)


@pytest_asyncio.fixture
async def bob(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient
) -> AsyncIterator[Tenant]:
    yield await _make_tenant(db_session, supabase_http)


@dataclass(frozen=True)
class _AliceRule:
    rule: MonitoringRule
    rule_version: MonitoringRuleVersion
    evaluation: RuleEvaluation
    alert: Alert


async def _alice_rule_with_alert(session: AsyncSession, alice: Tenant) -> _AliceRule:
    await _act_as(session, alice)
    rule = MonitoringRule(account_id=alice.account_id)
    session.add(rule)
    await session.flush()
    rule_version = MonitoringRuleVersion(
        account_id=alice.account_id, rule_id=rule.id, version=1, status=STATUS_ARMED,
        subject_type=SUBJECT_TYPE_INSTRUMENT, subject_id=uuid.uuid4(),
        metric_id="UK_GILT_NOMINAL_SPOT_CURVE", predicate=PREDICATE_CROSSES_ABOVE,
        threshold_value=Decimal("5.0"), effective_from=dt.datetime.now(dt.UTC),
        created_by_principal_id=alice.principal_id,
    )
    session.add(rule_version)
    await session.flush()
    rule.current_rule_version_id = rule_version.id

    evaluation = RuleEvaluation(
        account_id=alice.account_id, rule_version_id=rule_version.id,
        evaluation_key=f"iso-test-{uuid.uuid4().hex}", outcome="MATCH",
        trigger_type="SCHEDULED_SWEEP", knowledge_time=dt.datetime.now(dt.UTC),
        evaluator_version="crossing_v1",
    )
    session.add(evaluation)
    await session.flush()
    alert = Alert(
        account_id=alice.account_id, rule_id=rule.id, rule_version_id=rule_version.id,
        evaluation_id=evaluation.id, alert_type="CROSSING", subject_id=rule_version.subject_id,
        metric_id=rule_version.metric_id, observed_value=Decimal("5.100000"),
        threshold_value=Decimal("5.0"), knowledge_time=dt.datetime.now(dt.UTC),
        evidence_bundle_id=None, status=STATUS_ALERT_CREATED,
    )
    session.add(alert)
    await session.flush()
    await session.commit()
    return _AliceRule(rule=rule, rule_version=rule_version, evaluation=evaluation, alert=alert)


# ------------------------------------------------------- cross-tenant reads


async def test_another_account_cannot_read_the_rule(
    db_session: AsyncSession, alice: Tenant, bob: Tenant
) -> None:
    seeded = await _alice_rule_with_alert(db_session, alice)

    await _act_as(db_session, bob)
    row = (
        await db_session.execute(
            text("SELECT id FROM monitoring.monitoring_rule WHERE id = :id"),
            {"id": seeded.rule.id},
        )
    ).first()
    assert row is None, "RLS let another account read the monitoring_rule row"


async def test_another_account_cannot_read_the_rule_version(
    db_session: AsyncSession, alice: Tenant, bob: Tenant
) -> None:
    seeded = await _alice_rule_with_alert(db_session, alice)

    await _act_as(db_session, bob)
    row = (
        await db_session.execute(
            text("SELECT id FROM monitoring.monitoring_rule_version WHERE id = :id"),
            {"id": seeded.rule_version.id},
        )
    ).first()
    assert row is None, "RLS let another account read the monitoring_rule_version row"


async def test_another_account_cannot_read_the_evaluation(
    db_session: AsyncSession, alice: Tenant, bob: Tenant
) -> None:
    seeded = await _alice_rule_with_alert(db_session, alice)

    await _act_as(db_session, bob)
    row = (
        await db_session.execute(
            text("SELECT id FROM monitoring.rule_evaluation WHERE id = :id"),
            {"id": seeded.evaluation.id},
        )
    ).first()
    assert row is None, "RLS let another account read the rule_evaluation row"


async def test_another_account_cannot_read_the_alert(
    db_session: AsyncSession, alice: Tenant, bob: Tenant
) -> None:
    seeded = await _alice_rule_with_alert(db_session, alice)

    await _act_as(db_session, bob)
    row = (
        await db_session.execute(
            text("SELECT id FROM monitoring.alert WHERE id = :id"),
            {"id": seeded.alert.id},
        )
    ).first()
    assert row is None, "RLS let another account read the alert row"


async def test_listing_rules_never_crosses_accounts(
    db_session: AsyncSession, alice: Tenant, bob: Tenant
) -> None:
    await _alice_rule_with_alert(db_session, alice)

    await _act_as(db_session, bob)
    rows = (
        await db_session.execute(text("SELECT id FROM monitoring.monitoring_rule"))
    ).all()
    assert rows == [], "bob's account-scoped listing surfaced alice's rule"


# ---------------------------------------------- cross-tenant writes/deletes


async def test_another_account_cannot_update_the_rule_version(
    db_session: AsyncSession, alice: Tenant, bob: Tenant
) -> None:
    seeded = await _alice_rule_with_alert(db_session, alice)

    await _act_as(db_session, bob)
    result = await db_session.execute(
        text(
            "UPDATE monitoring.monitoring_rule_version SET status = 'DISARMED' "
            "WHERE id = :id"
        ),
        {"id": seeded.rule_version.id},
    )
    assert _rows_affected(result) == 0, "RLS let another account tamper with the rule version"


async def test_another_account_cannot_delete_the_rule(
    db_session: AsyncSession, alice: Tenant, bob: Tenant
) -> None:
    seeded = await _alice_rule_with_alert(db_session, alice)

    await _act_as(db_session, bob)
    result = await db_session.execute(
        text("DELETE FROM monitoring.monitoring_rule WHERE id = :id"),
        {"id": seeded.rule.id},
    )
    assert _rows_affected(result) == 0, "RLS let another account delete the rule"


async def test_another_account_cannot_delete_the_alert(
    db_session: AsyncSession, alice: Tenant, bob: Tenant
) -> None:
    seeded = await _alice_rule_with_alert(db_session, alice)

    await _act_as(db_session, bob)
    result = await db_session.execute(
        text("DELETE FROM monitoring.alert WHERE id = :id"), {"id": seeded.alert.id}
    )
    assert _rows_affected(result) == 0, "RLS let another account delete the alert"


async def test_another_account_cannot_forge_an_alert_claiming_alices_account(
    db_session: AsyncSession, alice: Tenant, bob: Tenant
) -> None:
    """Claiming alice's account_id on a row bob writes is blocked by the
    WITH CHECK clause itself - the most direct forgery attempt. (Unlike
    research.message, monitoring.alert has no trigger enforcing that its
    account_id agrees with its parent rule/evaluation's account_id - a row
    bob inserts under his OWN account_id but pointing its FKs at alice's
    rule is not rejected here, since RLS only ever checks account_id, not
    cross-table referential consistency; it is also not a disclosure risk,
    since any later read of alice's rule/evaluation through that pointer is
    still blocked by their own RLS policies. That narrower gap is a
    data-integrity concern for the service layer, not this file's scope.)
    """
    seeded = await _alice_rule_with_alert(db_session, alice)

    # A fresh evaluation with no alert attached yet, so the DBAPIError below
    # is unambiguously the RLS WITH CHECK clause - not also tripping the
    # unique constraint on alert.evaluation_id by reusing one that already
    # has alice's own alert.
    await _act_as(db_session, alice)
    second_evaluation = RuleEvaluation(
        account_id=alice.account_id, rule_version_id=seeded.rule_version.id,
        evaluation_key=f"iso-test-{uuid.uuid4().hex}", outcome="MATCH",
        trigger_type="SCHEDULED_SWEEP", knowledge_time=dt.datetime.now(dt.UTC),
        evaluator_version="crossing_v1",
    )
    db_session.add(second_evaluation)
    await db_session.commit()

    await _act_as(db_session, bob)
    with pytest.raises(DBAPIError):
        await db_session.execute(
            text(
                "INSERT INTO monitoring.alert "
                "(id, account_id, rule_id, rule_version_id, evaluation_id, alert_type, "
                "subject_id, metric_id, observed_value, threshold_value, knowledge_time, "
                "status, created_at) "
                "VALUES (:id, :account_id, :rule_id, :rule_version_id, :evaluation_id, "
                "'CROSSING', :subject_id, :metric_id, 1.0, 1.0, now(), 'CREATED', now())"
            ),
            {
                "id": uuid.uuid4(),
                "account_id": alice.account_id,
                "rule_id": seeded.rule.id,
                "rule_version_id": seeded.rule_version.id,
                "evaluation_id": second_evaluation.id,
                "subject_id": uuid.uuid4(),
                "metric_id": "UK_GILT_NOMINAL_SPOT_CURVE",
            },
        )
    await db_session.rollback()
