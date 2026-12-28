"""Job queue health, checked from outside the workers (V34).

Each worker sweep recovers the jobs a stopped worker left behind and
quarantines a job that keeps stopping its worker
(research.jobs_service.recover_stale_jobs, calculation job_queue's own).
Quarantined work must reach a person, and so must a queue nobody is
draining: a research job still QUEUED long after it was asked means no
research worker is running - the chat then spins with no error anywhere
(a real incident, 2026-12-03). The ingestion run reports both, from its
own timer.
"""

import datetime as dt
from dataclasses import dataclass, field

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.modules.calculation.models import STATUS_JOB_FAILED, CalculationJob
from app.modules.calculation.pipeline.job_queue import QUARANTINED_PREFIX
from app.modules.identity.models import Account
from app.modules.identity.service import apply_rls_context
from app.modules.research import jobs_service

#: A research job QUEUED longer than this has no worker taking it.
UNDRAINED_AFTER = dt.timedelta(minutes=10)


@dataclass
class JobHealth:
    problems: list[str] = field(default_factory=list)


async def _research_account(
    session: AsyncSession, *, account_id: object, since: dt.datetime, now: dt.datetime
) -> list[str]:
    row = (
        await session.execute(
            text(
                "SELECT "
                " count(*) FILTER (WHERE status = :failed AND error_message = :msg "
                "                  AND completed_at >= :since) AS quarantined, "
                " count(*) FILTER (WHERE status = :queued AND created_at < :undrained) "
                "   AS waiting, "
                " min(created_at) FILTER (WHERE status = :queued) AS oldest "
                "FROM research.research_job"
            ),
            {
                "failed": jobs_service.STATUS_FAILED,
                "msg": jobs_service.QUARANTINED_MESSAGE,
                "since": since,
                "queued": jobs_service.STATUS_QUEUED,
                "undrained": now - UNDRAINED_AFTER,
            },
        )
    ).one()
    problems = []
    if row.quarantined:
        problems.append(
            f"Research jobs: {row.quarantined} job(s) in account {account_id} stopped their "
            "worker on every attempt and were quarantined (FAILED)"
        )
    if row.waiting:
        minutes = int((now - row.oldest).total_seconds() // 60)
        problems.append(
            f"Research jobs: {row.waiting} job(s) in account {account_id} have waited over "
            f"{int(UNDRAINED_AFTER.total_seconds() // 60)} minutes (oldest {minutes} min) - "
            "is the research worker running?"
        )
    return problems


async def check_job_health(
    factory: async_sessionmaker[AsyncSession],
    *,
    lookback: dt.timedelta,
    now: dt.datetime | None = None,
) -> JobHealth:
    moment = now or dt.datetime.now(dt.UTC)
    since = moment - lookback
    health = JobHealth()
    async with factory() as session:
        quarantined = (
            await session.execute(
                select(func.count()).where(
                    CalculationJob.status == STATUS_JOB_FAILED,
                    CalculationJob.last_error.like(f"{QUARANTINED_PREFIX}%"),
                    CalculationJob.completed_at >= since,
                )
            )
        ).scalar_one()
        if quarantined:
            health.problems.append(
                f"Calculation jobs: {quarantined} job(s) stopped their worker on every "
                "attempt and were quarantined (FAILED)"
            )
        account_ids = (await session.execute(select(Account.id))).scalars().all()
        await session.commit()
        for account_id in account_ids:
            # research_job is RLS-scoped per account (FORCE ROW LEVEL SECURITY).
            await apply_rls_context(session, account_id=account_id, principal_id=account_id)
            health.problems += await _research_account(
                session, account_id=account_id, since=since, now=moment
            )
            await session.commit()
    return health


__all__ = ["UNDRAINED_AFTER", "JobHealth", "check_job_health"]
