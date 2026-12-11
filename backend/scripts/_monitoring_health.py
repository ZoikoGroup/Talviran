"""Monitoring health, checked from OUTSIDE the evaluator (MON-001 §12.3, V22).

Two independent questions, asked by a process that is not the monitoring
worker itself, because "an evaluator process cannot be trusted to report
that it has died":
  1. Is the evaluator alive at all? (its heartbeat)
  2. Is every ARMED rule still being evaluated on schedule? (per-rule
     coverage: this is what moves a rule to AT_RISK/LAPSED/SUSPENDED and
     opens a coverage incident - nothing else ever calls
     check_rule_coverage, so without this a stopped evaluator leaves every
     rule looking HEALTHY forever.)
It also reports alert emails that were dead-lettered (V24), so a mail
outage that outlasted every retry reaches a person.

Used by scripts.run_deadman_watcher and by scripts.run_ingestion_worker.
The ingestion job matters most here: production runs it four times a day
from its own systemd timer, independent of the monitoring worker's
service, and it already emails its problems to ops - so a dead evaluator
is paged without deploying anything new.
"""

import datetime as dt
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.modules.identity.models import Account
from app.modules.identity.service import apply_rls_context
from app.modules.monitoring.coverage import CoverageChecked, check_rule_coverage
from app.modules.monitoring.heartbeat import (
    EVALUATOR_WORKER_ID,
    EvaluatorDead,
    EvaluatorUnknown,
    check_evaluator_health,
)
from app.modules.monitoring.models import (
    COVERAGE_STATE_LAPSED,
    COVERAGE_STATE_SUSPENDED,
    DELIVERY_ATTEMPT_DEAD_LETTER,
    STATUS_ARMED,
    TRANSPORT_EMAIL,
    AlertDeliveryAttempt,
    MonitoringCoverage,
    MonitoringRuleVersion,
)

WORKER_ID = EVALUATOR_WORKER_ID


@dataclass
class MonitoringHealth:
    problems: list[str] = field(default_factory=list)
    rules_checked: int = 0


async def _check_account(
    session: AsyncSession,
    *,
    account_id: object,
    now: dt.datetime,
    dead_letter_since: dt.datetime,
    health: MonitoringHealth,
) -> None:
    armed_rule_ids = select(MonitoringRuleVersion.rule_id).where(
        MonitoringRuleVersion.status == STATUS_ARMED
    )
    rule_ids = (
        await session.execute(
            select(MonitoringCoverage.rule_id).where(
                MonitoringCoverage.rule_id.in_(armed_rule_ids)
            )
        )
    ).scalars().all()
    lapsed = 0
    for rule_id in rule_ids:
        result = await check_rule_coverage(session, rule_id=rule_id, now=now)
        health.rules_checked += 1
        if isinstance(result, CoverageChecked) and result.coverage_state in (
            COVERAGE_STATE_LAPSED, COVERAGE_STATE_SUSPENDED,
        ):
            lapsed += 1
    if lapsed:
        health.problems.append(
            f"Monitoring coverage: {lapsed} rule(s) in account {account_id} "
            "are not being evaluated on schedule (LAPSED/SUSPENDED)"
        )

    dead_letters = (
        await session.execute(
            select(AlertDeliveryAttempt.alert_id).where(
                AlertDeliveryAttempt.transport == TRANSPORT_EMAIL,
                AlertDeliveryAttempt.status == DELIVERY_ATTEMPT_DEAD_LETTER,
                AlertDeliveryAttempt.attempted_at >= dead_letter_since,
            )
        )
    ).scalars().all()
    if dead_letters:
        health.problems.append(
            f"Alert email: {len(dead_letters)} alert email(s) in account {account_id} "
            "failed every retry and were dead-lettered (the alerts are still in-app)"
        )


async def check_monitoring_health(
    factory: async_sessionmaker[AsyncSession],
    *,
    max_heartbeat_staleness: dt.timedelta,
    dead_letter_lookback: dt.timedelta,
    now: dt.datetime | None = None,
) -> MonitoringHealth:
    moment = now or dt.datetime.now(dt.UTC)
    health = MonitoringHealth()
    async with factory() as session:
        evaluator = await check_evaluator_health(
            session, worker_id=WORKER_ID, max_staleness=max_heartbeat_staleness, now=moment
        )
        if isinstance(evaluator, EvaluatorDead):
            health.problems.append(
                f"Monitoring evaluator {WORKER_ID!r} is DEAD - {evaluator.reason}"
            )
        elif isinstance(evaluator, EvaluatorUnknown):
            health.problems.append(
                f"Monitoring evaluator {WORKER_ID!r} has never heartbeated - "
                "not deployed, or deployed and immediately failing"
            )

        account_ids = (await session.execute(select(Account.id))).scalars().all()
        for account_id in account_ids:
            # Coverage, rules and delivery attempts are RLS-scoped per
            # account; only app.account_id matters to those policies.
            await apply_rls_context(session, account_id=account_id, principal_id=account_id)
            await _check_account(
                session,
                account_id=account_id,
                now=moment,
                dead_letter_since=moment - dead_letter_lookback,
                health=health,
            )
            # Persist this account's coverage states/incidents before the
            # commit clears its RLS context.
            await session.commit()
    return health
