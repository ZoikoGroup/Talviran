"""Plan item 1.10 / gap G08: the monitoring verification scenarios V21-V24
from the Verification & Release document, run end to end through the real
worker sweep (scripts.run_monitoring_worker._sweep_account) against the
real test database. Every scenario uses the document's own numbers: a rule
"crosses above 100", the value moves 99 -> 101, and (V23) the 101 is later
corrected to 98.

  V21 duplicate events + an evaluator restart after a durable commit give
      exactly one alert, and retries keep one delivery identity.
  V22 a stopped evaluator is reported (heartbeat + per-rule coverage), and
      on restart the values it missed are evaluated, not skipped.
  V23 a correction after the alert links a notice to the original alert,
      re-evaluates without re-firing, and erases nothing.
  V24 an email-provider failure after the alert commit leaves the in-app
      alert durable; retries are bounded and deduplicated, and the dead
      letter is visible.

Email is never really sent: send_transactional_email is replaced by a
recorder, the same way test_monitoring_delivery.py does it.
"""

import datetime as dt
import uuid
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import Range
from sqlalchemy.ext.asyncio import AsyncSession

import scripts.run_monitoring_worker as worker_module
from app.modules.identity import service as identity_service
from app.modules.market.models import AcceptedFact
from app.modules.market.pipeline.correction_propagation import record_correction_and_propagate
from app.modules.market.pipeline.curve_ingest import (
    METRIC_UK_GILT_NOMINAL_SPOT_CURVE,
    SUBJECT_TYPE_YIELD_CURVE_POINT,
    curve_point_subject_id,
)
from app.modules.monitoring import delivery as delivery_module
from app.modules.monitoring import service as monitoring_service
from app.modules.monitoring.coverage import check_rule_coverage
from app.modules.monitoring.delivery import EMAIL_MAX_ATTEMPTS, deliver_in_app, email_identity
from app.modules.monitoring.heartbeat import (
    EVALUATOR_WORKER_ID,
    EvaluatorDead,
    check_evaluator_health,
    record_heartbeat,
)
from app.modules.monitoring.models import (
    ALERT_TYPE_CROSSING,
    ALERT_TYPE_INITIAL_STATE,
    COVERAGE_STATE_HEALTHY,
    COVERAGE_STATE_LAPSED,
    DELIVERY_ATTEMPT_DEAD_LETTER,
    DELIVERY_ATTEMPT_DELIVERED,
    DELIVERY_ATTEMPT_FAILED,
    OUTCOME_MATCH,
    OUTCOME_NO_MATCH,
    OUTCOME_STILL_MATCHED,
    PREDICATE_CROSSES_ABOVE,
    STATUS_ALERT_DELIVERED,
    STATUS_ARMED,
    SUBJECT_TYPE_INSTRUMENT,
    TRANSPORT_EMAIL,
    Alert,
    AlertDeliveryAttempt,
    EvaluatorHeartbeat,
    MonitoringCoverage,
    MonitoringCoverageIncident,
    MonitoringRule,
    MonitoringRuleVersion,
    RuleEvaluation,
)
from app.modules.policy.models import ActivationRecord, CapabilityStatus
from app.modules.rights.models import RightsGrant, RightsProfile
from scripts._monitoring_health import MonitoringHealth, _check_account

_TENOR = Decimal("10")
_SUBJECT = curve_point_subject_id(_TENOR)
_THRESHOLD = Decimal("100")
_RECIPIENT = "analyst@example.com"


# --- Fixtures ----------------------------------------------------------------


class _Tenant:
    def __init__(self, account_id: uuid.UUID, principal_id: uuid.UUID) -> None:
        self.account_id = account_id
        self.principal_id = principal_id


async def _act_as(session: AsyncSession, tenant: _Tenant) -> None:
    await identity_service.apply_rls_context(
        session, account_id=tenant.account_id, principal_id=tenant.principal_id
    )


async def _commit(session: AsyncSession, tenant: _Tenant) -> None:
    await session.commit()
    await _act_as(session, tenant)


async def _setup(session: AsyncSession, http: httpx.AsyncClient) -> tuple[_Tenant, uuid.UUID]:
    login = await identity_service.register(
        session,
        email=f"mon-v2x-{uuid.uuid4().hex[:12]}@example.com",
        password="correct-horse-9",
        http=http,
    )
    await session.commit()
    tenant = _Tenant(login.identity.account_id, login.identity.principal_id)
    await _act_as(session, tenant)

    for capability in ("monitoring.alerts.create", "monitoring.rules.read"):
        session.add(
            CapabilityStatus(capability_code=capability, jurisdiction_code=None, status="AVAILABLE")
        )
    session.add(
        ActivationRecord(
            jurisdiction_code="GB", operating_entity="Test Entity", status="ACTIVE",
            effective_from=dt.datetime.now(dt.UTC) - dt.timedelta(days=1), effective_to=None,
        )
    )
    profile = RightsProfile(code="boe.yield-curve", status="ACTIVE")
    session.add(profile)
    await session.flush()
    session.add(
        RightsGrant(rights_profile_id=profile.id, action="display", permission_state="ALLOW")
    )

    rule = MonitoringRule(account_id=tenant.account_id)
    session.add(rule)
    await session.flush()
    rule_version = MonitoringRuleVersion(
        account_id=tenant.account_id,
        rule_id=rule.id,
        version=1,
        status=STATUS_ARMED,
        subject_type=SUBJECT_TYPE_INSTRUMENT,
        subject_id=_SUBJECT,
        metric_id=METRIC_UK_GILT_NOMINAL_SPOT_CURVE,
        predicate=PREDICATE_CROSSES_ABOVE,
        threshold_value=_THRESHOLD,
        notify_email=_RECIPIENT,
        effective_from=dt.datetime.now(dt.UTC) - dt.timedelta(days=30),
        created_by_principal_id=tenant.principal_id,
    )
    session.add(rule_version)
    await session.flush()
    rule.current_rule_version_id = rule_version.id
    await _commit(session, tenant)
    return tenant, rule_version.id


async def _publish(
    session: AsyncSession, tenant: _Tenant, *, value: str, day: int
) -> AcceptedFact:
    valid_on = dt.date(2026, 9, day)
    fact = AcceptedFact(
        subject_type=SUBJECT_TYPE_YIELD_CURVE_POINT,
        subject_id=_SUBJECT,
        metric_id=METRIC_UK_GILT_NOMINAL_SPOT_CURVE,
        valid_range=Range(
            lower=dt.datetime.combine(valid_on, dt.time.min, tzinfo=dt.UTC),
            upper=dt.datetime.combine(valid_on + dt.timedelta(days=1), dt.time.min, tzinfo=dt.UTC),
            bounds="[)",
        ),
        knowledge_range=Range(
            lower=dt.datetime.combine(valid_on, dt.time(16), tzinfo=dt.UTC),
            upper=None,
            bounds="[)",
        ),
        value={"tenor_years": str(_TENOR), "spot_rate_pct": value},
        status="ACTIVE",
    )
    session.add(fact)
    await _commit(session, tenant)
    return fact


async def _sweep(
    session: AsyncSession, tenant: _Tenant, *, now: dt.datetime | None = None
) -> int:
    processed = await worker_module._sweep_account(
        session, account_id=tenant.account_id, principal_id=tenant.principal_id, now=now
    )
    await _commit(session, tenant)
    return processed


async def _alerts(session: AsyncSession, rule_version_id: uuid.UUID) -> list[Alert]:
    return list(
        (
            await session.execute(
                select(Alert)
                .where(Alert.rule_version_id == rule_version_id)
                .order_by(Alert.knowledge_time)
            )
        ).scalars().all()
    )


async def _email_attempts(session: AsyncSession, alert_id: uuid.UUID) -> list[AlertDeliveryAttempt]:
    return list(
        (
            await session.execute(
                select(AlertDeliveryAttempt)
                .where(
                    AlertDeliveryAttempt.alert_id == alert_id,
                    AlertDeliveryAttempt.transport == TRANSPORT_EMAIL,
                )
                .order_by(AlertDeliveryAttempt.attempt_number)
            )
        ).scalars().all()
    )


class _Mailbox:
    """Stands in for send_transactional_email. `results` is consumed one
    entry per send (True = provider accepted it); once empty, `default`.
    """

    def __init__(self, results: list[bool] | None = None, default: bool = True) -> None:
        self.results = list(results or [])
        self.default = default
        self.sent: list[tuple[str, str | None]] = []

    def __call__(
        self, to_email: str, subject: str, html_content: str, *, idempotency_key: str | None = None
    ) -> bool:
        self.sent.append((to_email, idempotency_key))
        return self.results.pop(0) if self.results else self.default


def _install_mailbox(monkeypatch: pytest.MonkeyPatch, mailbox: _Mailbox) -> None:
    monkeypatch.setattr(delivery_module, "send_transactional_email", mailbox)


# --- V21 ----------------------------------------------------------------------


async def test_v21_duplicate_events_and_restart_after_commit_give_one_alert(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    mailbox = _Mailbox()
    _install_mailbox(monkeypatch, mailbox)
    tenant, rule_version_id = await _setup(db_session, supabase_http)

    await _publish(db_session, tenant, value="99", day=10)
    await _sweep(db_session, tenant)  # INITIAL_STATE baseline, never emailed

    await _publish(db_session, tenant, value="101", day=11)

    # The evaluator dies after the evaluation's durable commit (step 1) but
    # before the alert commits (step 2).
    async def _crash(session: AsyncSession, *, alert_id: uuid.UUID) -> object:
        raise RuntimeError("evaluator killed after the evaluation commit")

    monkeypatch.setattr(worker_module, "deliver_in_app", _crash)
    with pytest.raises(RuntimeError, match="evaluator killed"):
        await _sweep(db_session, tenant)
    await db_session.rollback()
    await _act_as(db_session, tenant)
    monkeypatch.setattr(worker_module, "deliver_in_app", deliver_in_app)

    # Restart. The duplicate event: the same value is swept again and again
    # (the worker re-sweeps every 30s), and the startup recovery runs too.
    await worker_module.recover_account(
        db_session, account_id=tenant.account_id, principal_id=tenant.principal_id
    )
    await _act_as(db_session, tenant)
    for _ in range(3):
        await _sweep(db_session, tenant)

    alerts = await _alerts(db_session, rule_version_id)
    crossings = [a for a in alerts if a.alert_type == ALERT_TYPE_CROSSING]
    assert len(crossings) == 1, "one logical alert for one crossing, however often it's replayed"
    assert crossings[0].observed_value == Decimal("101")
    assert crossings[0].status == STATUS_ALERT_DELIVERED
    assert [a.alert_type for a in alerts] == [ALERT_TYPE_INITIAL_STATE, ALERT_TYPE_CROSSING]

    matches = (
        await db_session.execute(
            select(RuleEvaluation).where(
                RuleEvaluation.rule_version_id == rule_version_id,
                RuleEvaluation.outcome == OUTCOME_MATCH,
            )
        )
    ).scalars().all()
    assert len(matches) == 1
    assert mailbox.sent == [(_RECIPIENT, email_identity(crossings[0].id))], (
        "exactly one email for the one crossing, carrying the alert's delivery identity"
    )


async def test_v21_crossing_committed_before_a_crash_is_recovered_after_newer_values(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The harder restart case: the MATCH evaluation committed, the process
    died before its alert committed, and a newer value arrived before the
    restart. The normal sweep then evaluates the newer value (STILL_MATCHED)
    and never revisits the MATCH - only startup recovery saves that alert.
    """
    _install_mailbox(monkeypatch, _Mailbox())
    tenant, rule_version_id = await _setup(db_session, supabase_http)
    await _publish(db_session, tenant, value="99", day=10)
    await _sweep(db_session, tenant)
    await _publish(db_session, tenant, value="101", day=11)

    async def _crash(session: AsyncSession, *, alert_id: uuid.UUID) -> object:
        raise RuntimeError("evaluator killed after the evaluation commit")

    monkeypatch.setattr(worker_module, "deliver_in_app", _crash)
    with pytest.raises(RuntimeError):
        await _sweep(db_session, tenant)
    await db_session.rollback()
    await _act_as(db_session, tenant)
    monkeypatch.setattr(worker_module, "deliver_in_app", deliver_in_app)

    await _publish(db_session, tenant, value="102", day=12)
    recovered = await worker_module.recover_account(
        db_session, account_id=tenant.account_id, principal_id=tenant.principal_id
    )
    await _act_as(db_session, tenant)
    await _sweep(db_session, tenant)

    assert recovered == 1
    crossings = [
        a for a in await _alerts(db_session, rule_version_id)
        if a.alert_type == ALERT_TYPE_CROSSING
    ]
    assert [a.observed_value for a in crossings] == [Decimal("101")]
    assert crossings[0].status == STATUS_ALERT_DELIVERED


async def test_v21_email_retries_keep_one_delivery_identity(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    mailbox = _Mailbox(results=[False, True])
    _install_mailbox(monkeypatch, mailbox)
    tenant, rule_version_id = await _setup(db_session, supabase_http)
    await _publish(db_session, tenant, value="99", day=10)
    await _sweep(db_session, tenant)
    await _publish(db_session, tenant, value="101", day=11)

    start = dt.datetime.now(dt.UTC)
    await _sweep(db_session, tenant, now=start)  # first send fails
    await _sweep(db_session, tenant, now=start + dt.timedelta(minutes=6))  # retry succeeds
    await _sweep(db_session, tenant, now=start + dt.timedelta(hours=2))  # nothing left to do

    (crossing,) = [
        a for a in await _alerts(db_session, rule_version_id)
        if a.alert_type == ALERT_TYPE_CROSSING
    ]
    assert mailbox.sent == [(_RECIPIENT, email_identity(crossing.id))] * 2
    attempts = await _email_attempts(db_session, crossing.id)
    assert [(a.attempt_number, a.status) for a in attempts] == [
        (1, DELIVERY_ATTEMPT_FAILED),
        (2, DELIVERY_ATTEMPT_DELIVERED),
    ]


# --- V22 ----------------------------------------------------------------------


async def test_v22_stopped_evaluator_is_reported_and_coverage_degrades(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_mailbox(monkeypatch, _Mailbox())
    tenant, rule_version_id = await _setup(db_session, supabase_http)
    await _publish(db_session, tenant, value="99", day=10)
    await record_heartbeat(db_session, worker_id=EVALUATOR_WORKER_ID)
    await _commit(db_session, tenant)
    await _sweep(db_session, tenant)

    rule_version = await db_session.get(MonitoringRuleVersion, rule_version_id)
    assert rule_version is not None
    rule_id = rule_version.rule_id

    # While it runs, the API says so.
    status = await monitoring_service.evaluator_status(
        db_session, principal_id=tenant.principal_id, account_id=tenant.account_id
    )
    assert status.evaluator == monitoring_service.EVALUATOR_RUNNING

    # Stop the evaluator: no more heartbeats or sweeps. The API process
    # keeps answering, and three days pass (the curve's SLO is one day).
    heartbeat = (
        await db_session.execute(
            select(EvaluatorHeartbeat).where(EvaluatorHeartbeat.worker_id == EVALUATOR_WORKER_ID)
        )
    ).scalar_one()
    heartbeat.last_heartbeat_at = dt.datetime.now(dt.UTC) - dt.timedelta(hours=1)
    await _commit(db_session, tenant)
    later = dt.datetime.now(dt.UTC) + dt.timedelta(days=3)

    status = await monitoring_service.evaluator_status(
        db_session, principal_id=tenant.principal_id, account_id=tenant.account_id
    )
    assert status.evaluator == monitoring_service.EVALUATOR_STOPPED, "no false healthy state"
    health = await check_evaluator_health(
        db_session, worker_id=EVALUATOR_WORKER_ID, max_staleness=dt.timedelta(minutes=5)
    )
    assert isinstance(health, EvaluatorDead)

    # The independent watcher (scripts/_monitoring_health.py, run by the
    # ingestion job) degrades the rule's coverage and opens an incident.
    report = MonitoringHealth()
    await _check_account(
        db_session,
        account_id=tenant.account_id,
        now=later,
        dead_letter_since=later - dt.timedelta(hours=7),
        health=report,
    )
    await _commit(db_session, tenant)
    assert report.rules_checked == 1
    assert any("not being evaluated on schedule" in p for p in report.problems)
    coverage = (
        await db_session.execute(
            select(MonitoringCoverage).where(MonitoringCoverage.rule_id == rule_id)
        )
    ).scalar_one()
    assert coverage.coverage_state == COVERAGE_STATE_LAPSED
    rules = await monitoring_service.rule_coverage(db_session, rule_ids=[rule_id])
    assert rules[rule_id].coverage_state == COVERAGE_STATE_LAPSED, "the API reports it degraded"
    incident = await db_session.get(MonitoringCoverageIncident, coverage.current_incident_id)
    assert incident is not None and incident.resolved_at is None

    # Restore: the evaluator sweeps again, coverage is healthy and the
    # incident is closed - not deleted.
    await _sweep(db_session, tenant, now=later)
    await db_session.refresh(coverage)
    await db_session.refresh(incident)
    assert coverage.coverage_state == COVERAGE_STATE_HEALTHY
    assert incident.resolved_at is not None
    result = await check_rule_coverage(db_session, rule_id=rule_id, now=later)
    assert getattr(result, "coverage_state", None) == COVERAGE_STATE_HEALTHY


async def test_v22_values_missed_while_stopped_are_evaluated_on_restore(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While the evaluator was down the value went 99 -> 101 -> 99. Looking
    only at the latest value (99) the restored evaluator would see nothing
    happened; the crossing to 101 must still be evaluated and alerted.
    """
    mailbox = _Mailbox()
    _install_mailbox(monkeypatch, mailbox)
    tenant, rule_version_id = await _setup(db_session, supabase_http)
    await _publish(db_session, tenant, value="99", day=10)
    await _sweep(db_session, tenant)

    await _publish(db_session, tenant, value="101", day=11)
    await _publish(db_session, tenant, value="99", day=12)
    await _sweep(db_session, tenant)
    await _sweep(db_session, tenant)  # and replaying the catch-up changes nothing

    outcomes = (
        await db_session.execute(
            select(RuleEvaluation.outcome)
            .where(RuleEvaluation.rule_version_id == rule_version_id)
            .order_by(RuleEvaluation.evaluated_at)
        )
    ).scalars().all()
    assert outcomes[1:] == [OUTCOME_MATCH, OUTCOME_NO_MATCH]
    crossings = [
        a for a in await _alerts(db_session, rule_version_id)
        if a.alert_type == ALERT_TYPE_CROSSING
    ]
    assert [a.observed_value for a in crossings] == [Decimal("101")]
    assert len(mailbox.sent) == 1


# --- V23 ----------------------------------------------------------------------


async def test_v23_correction_after_alert_links_a_notice_and_does_not_refire(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    mailbox = _Mailbox()
    _install_mailbox(monkeypatch, mailbox)
    tenant, rule_version_id = await _setup(db_session, supabase_http)
    await _publish(db_session, tenant, value="99", day=10)
    await _sweep(db_session, tenant)
    old_fact = await _publish(db_session, tenant, value="101", day=11)
    await _sweep(db_session, tenant)
    (alert,) = [
        a for a in await _alerts(db_session, rule_version_id)
        if a.alert_type == ALERT_TYPE_CROSSING
    ]
    assert len(mailbox.sent) == 1

    # The source corrects 101 to 98 for the same day - the same bitemporal
    # move reconcile.py makes: close the old version's knowledge range, add
    # the new version, link them, then propagate.
    corrected_at = dt.datetime(2026, 9, 14, 9, tzinfo=dt.UTC)
    assert old_fact.knowledge_range.lower is not None
    old_fact.knowledge_range = Range(
        lower=old_fact.knowledge_range.lower, upper=corrected_at, bounds="[)"
    )
    old_fact.status = "SUPERSEDED"
    await db_session.flush()
    new_fact = AcceptedFact(
        subject_type=SUBJECT_TYPE_YIELD_CURVE_POINT,
        subject_id=_SUBJECT,
        metric_id=METRIC_UK_GILT_NOMINAL_SPOT_CURVE,
        valid_range=old_fact.valid_range,
        knowledge_range=Range(lower=corrected_at, upper=None, bounds="[)"),
        value={"tenor_years": str(_TENOR), "spot_rate_pct": "98"},
        status="ACTIVE",
    )
    db_session.add(new_fact)
    await db_session.flush()
    old_fact.superseded_by_id = new_fact.id
    event = await record_correction_and_propagate(db_session, old_fact=old_fact, new_fact=new_fact)
    await _commit(db_session, tenant)
    assert event.is_material

    await _sweep(db_session, tenant)  # re-evaluate under the corrected value

    await db_session.refresh(alert)
    assert alert.reassessment_correction_id == event.id, "the notice is linked to the alert"
    assert alert.observed_value == Decimal("101"), "history is not rewritten"
    assert alert.status == STATUS_ALERT_DELIVERED

    latest = (
        await db_session.execute(
            select(RuleEvaluation)
            .where(RuleEvaluation.rule_version_id == rule_version_id)
            .order_by(RuleEvaluation.evaluated_at.desc())
            .limit(1)
        )
    ).scalar_one()
    assert latest.outcome == OUTCOME_NO_MATCH, "98 is below the threshold: re-evaluated"
    assert [a.id for a in await _alerts(db_session, rule_version_id)
            if a.alert_type == ALERT_TYPE_CROSSING] == [alert.id], "no new alert"
    assert len(mailbox.sent) == 1, "a correction sends nothing new to the user"

    details = await monitoring_service.alert_details(db_session, alerts=[alert])
    assert details[alert.id].corrected_value == Decimal("98")
    assert details[alert.id].correction_explanation


# --- V24 ----------------------------------------------------------------------


async def test_v24_provider_failure_keeps_the_alert_and_dead_letters_visibly(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    mailbox = _Mailbox(default=False)  # the provider is down throughout
    _install_mailbox(monkeypatch, mailbox)
    tenant, rule_version_id = await _setup(db_session, supabase_http)
    await _publish(db_session, tenant, value="99", day=10)
    await _sweep(db_session, tenant)
    await _publish(db_session, tenant, value="101", day=11)

    start = dt.datetime.now(dt.UTC)
    await _sweep(db_session, tenant, now=start)
    (alert,) = [
        a for a in await _alerts(db_session, rule_version_id)
        if a.alert_type == ALERT_TYPE_CROSSING
    ]
    assert alert.status == STATUS_ALERT_DELIVERED, "the in-app alert is durable regardless"
    details = await monitoring_service.alert_details(db_session, alerts=[alert])
    assert details[alert.id].email_delivery == delivery_module.EMAIL_STATE_RETRYING

    # Sweeping again inside the backoff sends nothing more.
    await _sweep(db_session, tenant, now=start + dt.timedelta(minutes=1))
    assert len(mailbox.sent) == 1

    # Each later sweep past the backoff (5, 10, 20, 40 min) retries once.
    moment = start
    for wait_minutes in (5, 10, 20, 40):
        moment += dt.timedelta(minutes=wait_minutes)
        await _sweep(db_session, tenant, now=moment)
        await _sweep(db_session, tenant, now=moment)  # a duplicate sweep adds nothing
    attempts = await _email_attempts(db_session, alert.id)
    assert [a.attempt_number for a in attempts] == list(range(1, EMAIL_MAX_ATTEMPTS + 1))
    assert [a.status for a in attempts] == (
        [DELIVERY_ATTEMPT_FAILED] * (EMAIL_MAX_ATTEMPTS - 1) + [DELIVERY_ATTEMPT_DEAD_LETTER]
    )
    assert {key for _, key in mailbox.sent} == {email_identity(alert.id)}

    # Dead-lettered: never retried again, and visible to the user and ops.
    await _sweep(db_session, tenant, now=moment + dt.timedelta(hours=5))
    assert len(mailbox.sent) == EMAIL_MAX_ATTEMPTS
    details = await monitoring_service.alert_details(db_session, alerts=[alert])
    assert details[alert.id].email_delivery == delivery_module.EMAIL_STATE_DEAD_LETTER
    assert details[alert.id].email_attempts == EMAIL_MAX_ATTEMPTS
    await db_session.refresh(alert)
    assert alert.status == STATUS_ALERT_DELIVERED

    report = MonitoringHealth()
    await _check_account(
        db_session,
        account_id=tenant.account_id,
        now=moment,
        dead_letter_since=moment - dt.timedelta(hours=7),
        health=report,
    )
    await _commit(db_session, tenant)
    assert any("dead-lettered" in p for p in report.problems)


async def test_v24_an_alert_whose_email_was_never_attempted_is_sent_after_a_crash(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The process dies after the alert commit (step 2) and before the email
    step (3): the next sweep's retry pass sends it, once.
    """
    mailbox = _Mailbox()
    _install_mailbox(monkeypatch, mailbox)
    tenant, rule_version_id = await _setup(db_session, supabase_http)
    await _publish(db_session, tenant, value="99", day=10)
    await _sweep(db_session, tenant)
    await _publish(db_session, tenant, value="101", day=11)

    async def _crash(*args: object, **kwargs: object) -> object:
        raise RuntimeError("evaluator killed before the email step")

    monkeypatch.setattr(worker_module, "deliver_email", _crash)
    with pytest.raises(RuntimeError):
        await _sweep(db_session, tenant)
    await db_session.rollback()
    await _act_as(db_session, tenant)
    monkeypatch.setattr(worker_module, "deliver_email", delivery_module.deliver_email)

    await _sweep(db_session, tenant)
    await _sweep(db_session, tenant)

    (alert,) = [
        a for a in await _alerts(db_session, rule_version_id)
        if a.alert_type == ALERT_TYPE_CROSSING
    ]
    assert mailbox.sent == [(_RECIPIENT, email_identity(alert.id))]
    attempts = await _email_attempts(db_session, alert.id)
    assert [a.status for a in attempts] == [DELIVERY_ATTEMPT_DELIVERED]


async def test_still_matched_after_crossing_is_not_an_alert(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Guard for the catch-up path: two values above 100 in a row are one
    # crossing, not two.
    _install_mailbox(monkeypatch, _Mailbox())
    tenant, rule_version_id = await _setup(db_session, supabase_http)
    await _publish(db_session, tenant, value="99", day=10)
    await _sweep(db_session, tenant)
    await _publish(db_session, tenant, value="101", day=11)
    await _publish(db_session, tenant, value="103", day=12)
    await _sweep(db_session, tenant)

    outcomes = (
        await db_session.execute(
            select(RuleEvaluation.outcome)
            .where(RuleEvaluation.rule_version_id == rule_version_id)
            .order_by(RuleEvaluation.evaluated_at)
        )
    ).scalars().all()
    assert outcomes[1:] == [OUTCOME_MATCH, OUTCOME_STILL_MATCHED]
    assert len([
        a for a in await _alerts(db_session, rule_version_id)
        if a.alert_type == ALERT_TYPE_CROSSING
    ]) == 1
