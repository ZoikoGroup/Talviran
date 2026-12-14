"""The evaluator process itself (MON-001's own term) - the periodic sweep
that runs every ARMED rule, creates/delivers alerts, and records
coverage. This is the process scripts/run_deadman_watcher.py watches from
a genuinely separate script - see that file's own docstring for why "the
same script also does the watching" would defeat the whole point of the
doctrine (MON-001 §12.3: "An evaluator process cannot be trusted to
report that it has died").

No scheduler exists yet (a P3 scope limit noted throughout this module),
so this sweeps every ARMED rule on every run rather than being triggered
per-fact - relying on evaluate_rule_version's own idempotency (MON-001
§7.1's evaluation_key) to make a redundant sweep over an unchanged fact a
cheap no-op, not wasted work or a duplicate alert.

Rules are RLS-scoped per account; this worker is not "acting as" any one
user, so it iterates every identity.account and applies that account's
own RLS context before touching its rules - the same per-tenant iteration
shape any RLS-based multi-tenant background job needs, not a special case.

Each rule is handled in three committed steps, so a crash between any two
loses nothing and duplicates nothing (V21):
  1. evaluate - every value since the last one this rule saw, oldest first
     (rule_engine.evaluate_rule_version_catching_up), idempotent on
     evaluation_key;
  2. alert + in-app delivery - idempotent on evaluation_id;
  3. email - a separate step after the alert is durable, retried with
     backoff on later sweeps and dead-lettered after the last attempt (V24).
The first sweep after the process starts also runs recover_account: it
finishes any crossing whose alert was never created, and any alert never
made visible in-app, because the process died between steps.

Run once (a cron target):

    uv run python -m scripts.run_monitoring_worker

Run continuously with a heartbeat (what a real deployment would run):

    uv run python -m scripts.run_monitoring_worker --loop --poll-seconds 30
"""

import argparse
import asyncio
import datetime as dt
import sys
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_session_factory
from app.modules.identity.models import Account, Principal
from app.modules.identity.service import apply_rls_context
from app.modules.monitoring.alerts import AlertCreated, create_alert_for_evaluation
from app.modules.monitoring.coverage import record_successful_evaluation
from app.modules.monitoring.delivery import alerts_awaiting_email, deliver_email, deliver_in_app
from app.modules.monitoring.heartbeat import EVALUATOR_WORKER_ID, record_heartbeat
from app.modules.monitoring.models import (
    OUTCOME_INITIAL_STATE,
    OUTCOME_MATCH,
    STATUS_ALERT_CREATED,
    STATUS_ARMED,
    Alert,
    MonitoringRuleVersion,
    RuleEvaluation,
)
from app.modules.monitoring.rule_engine import (
    RuleEvaluationSkipped,
    evaluate_rule_version_catching_up,
)

WORKER_ID = EVALUATOR_WORKER_ID
TRIGGER_TYPE_SCHEDULED_SWEEP = "SCHEDULED_SWEEP"

# How far back recover_account looks for a crossing that never got its
# alert. A crash is noticed and restarted in minutes; a week is generous
# without re-checking the whole history on every restart.
RECOVERY_WINDOW = dt.timedelta(days=7)


async def _resolve_recipient(
    session: AsyncSession, *, rule_version: MonitoringRuleVersion, principal_id: uuid.UUID
) -> str | None:
    """An explicit per-rule notify_email (MON-001 §14) takes precedence;
    otherwise the rule owner's own profile email, so offline alert delivery
    still works for rules that never set one.
    """
    if rule_version.notify_email:
        return rule_version.notify_email
    owner_principal_id = rule_version.created_by_principal_id or principal_id
    principal_row = await session.get(Principal, owner_principal_id)
    if principal_row is not None and principal_row.email:
        return principal_row.email
    return None


async def _commit(
    session: AsyncSession, *, account_id: uuid.UUID, principal_id: uuid.UUID
) -> None:
    # Each commit ends the transaction that held app.account_id (it's
    # is_local=true, transaction-scoped) - re-apply immediately after,
    # every time, or the next RLS-scoped write silently affects zero rows
    # instead of erroring (the exact bug found and fixed in
    # monitoring/service.py earlier - same failure mode, same fix).
    await session.commit()
    await apply_rls_context(session, account_id=account_id, principal_id=principal_id)


async def _sweep_account(
    session: AsyncSession,
    *,
    account_id: uuid.UUID,
    principal_id: uuid.UUID,
    now: dt.datetime | None = None,
) -> int:
    await apply_rls_context(session, account_id=account_id, principal_id=principal_id)
    rule_versions = (
        await session.execute(
            select(MonitoringRuleVersion).where(MonitoringRuleVersion.status == STATUS_ARMED)
        )
    ).scalars().all()

    processed = 0
    for rule_version in rule_versions:
        evaluations = await evaluate_rule_version_catching_up(
            session,
            rule_version_id=rule_version.id,
            trigger_type=TRIGGER_TYPE_SCHEDULED_SWEEP,
        )
        if isinstance(evaluations, RuleEvaluationSkipped):
            continue
        await _commit(session, account_id=account_id, principal_id=principal_id)

        await record_successful_evaluation(
            session,
            rule_evaluation_id=evaluations[-1].rule_evaluation_id,
            checked_at=now or dt.datetime.now(dt.UTC),
        )
        new_alert_ids: list[uuid.UUID] = []
        for evaluation in evaluations:
            alert = await create_alert_for_evaluation(
                session, rule_evaluation_id=evaluation.rule_evaluation_id
            )
            if isinstance(alert, AlertCreated):
                await deliver_in_app(session, alert_id=alert.alert_id)
                new_alert_ids.append(alert.alert_id)
        await _commit(session, account_id=account_id, principal_id=principal_id)

        if new_alert_ids:
            recipient_email = await _resolve_recipient(
                session, rule_version=rule_version, principal_id=principal_id
            )
            for alert_id in new_alert_ids:
                await deliver_email(
                    session, alert_id=alert_id, recipient_email=recipient_email, now=now
                )
                await _commit(session, account_id=account_id, principal_id=principal_id)
        processed += 1

    await retry_emails(session, account_id=account_id, principal_id=principal_id, now=now)
    return processed


async def retry_emails(
    session: AsyncSession,
    *,
    account_id: uuid.UUID,
    principal_id: uuid.UUID,
    now: dt.datetime | None = None,
) -> int:
    """V24: one more EMAIL attempt for every alert whose retry is due.
    deliver_email itself applies the backoff and the dead-letter limit.
    """
    attempted = 0
    for alert in await alerts_awaiting_email(session, now=now):
        rule_version = await session.get(MonitoringRuleVersion, alert.rule_version_id)
        if rule_version is None:
            continue
        recipient_email = await _resolve_recipient(
            session, rule_version=rule_version, principal_id=principal_id
        )
        if recipient_email is None:
            continue
        await deliver_email(session, alert_id=alert.id, recipient_email=recipient_email, now=now)
        await _commit(session, account_id=account_id, principal_id=principal_id)
        attempted += 1
    return attempted


async def recover_account(
    session: AsyncSession,
    *,
    account_id: uuid.UUID,
    principal_id: uuid.UUID,
    now: dt.datetime | None = None,
) -> int:
    """V21/V22, run once when the process starts: finish what a previous
    process left half-done. A MATCH/INITIAL_STATE evaluation committed in
    step 1 but whose alert never committed in step 2 is normally picked up
    by the next sweep re-evaluating the same value - but not if a newer
    value arrived before the restart, because the sweep then evaluates
    that newer value and never revisits the old one. That crossing must
    still produce its alert. Returns how many alerts it created or
    delivered.
    """
    await apply_rls_context(session, account_id=account_id, principal_id=principal_id)
    moment = now or dt.datetime.now(dt.UTC)
    orphaned = (
        await session.execute(
            select(RuleEvaluation.id)
            .where(
                RuleEvaluation.outcome.in_((OUTCOME_MATCH, OUTCOME_INITIAL_STATE)),
                RuleEvaluation.evaluated_at >= moment - RECOVERY_WINDOW,
                RuleEvaluation.id.not_in(select(Alert.evaluation_id)),
            )
            .order_by(RuleEvaluation.evaluated_at)
        )
    ).scalars().all()
    recovered = 0
    for evaluation_id in orphaned:
        alert = await create_alert_for_evaluation(session, rule_evaluation_id=evaluation_id)
        if isinstance(alert, AlertCreated):
            await deliver_in_app(session, alert_id=alert.alert_id)
            recovered += 1
        await _commit(session, account_id=account_id, principal_id=principal_id)

    undelivered = (
        await session.execute(select(Alert.id).where(Alert.status == STATUS_ALERT_CREATED))
    ).scalars().all()
    for alert_id in undelivered:
        await deliver_in_app(session, alert_id=alert_id)
        recovered += 1
    await _commit(session, account_id=account_id, principal_id=principal_id)
    return recovered


async def sweep_once(*, recover: bool = False) -> int:
    factory = get_session_factory()
    total = 0
    async with factory() as session:
        await record_heartbeat(session, worker_id=WORKER_ID)
        await session.commit()

        account_ids = (await session.execute(select(Account.id))).scalars().all()
        for account_id in account_ids:
            # identity.principal has RLS keyed on app.account_id alone
            # (migration 0002) - it must already be set before this lookup
            # can see any row at all, principal_id or not. A placeholder
            # here is fine: only app.account_id matters for this specific
            # policy, and the real principal_id gets applied right after.
            await apply_rls_context(session, account_id=account_id, principal_id=account_id)
            principal_id = (
                await session.execute(
                    select(Principal.id).where(Principal.account_id == account_id).limit(1)
                )
            ).scalar_one_or_none()
            if principal_id is None:
                continue
            if recover:
                recovered = await recover_account(
                    session, account_id=account_id, principal_id=principal_id
                )
                if recovered:
                    print(f"Recovered {recovered} alert(s) for account {account_id}.")
            total += await _sweep_account(
                session, account_id=account_id, principal_id=principal_id
            )
    return total


async def run(*, loop: bool, poll_seconds: float) -> int:
    processed = await sweep_once(recover=True)
    print(f"Swept {processed} rule evaluation(s).")
    if not loop:
        return 0

    print(f"Polling every {poll_seconds}s (Ctrl+C to stop)...")
    try:
        while True:
            await asyncio.sleep(poll_seconds)
            processed = await sweep_once()
            if processed:
                print(f"Swept {processed} rule evaluation(s).")
    except KeyboardInterrupt:
        return 0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--loop", action="store_true", help="keep polling instead of exiting")
    parser.add_argument(
        "--poll-seconds", type=float, default=30.0, help="seconds between sweeps in --loop mode"
    )
    args = parser.parse_args()
    sys.exit(asyncio.run(run(loop=args.loop, poll_seconds=args.poll_seconds)))


if __name__ == "__main__":
    main()
