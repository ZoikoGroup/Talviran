"""POST/GET /api/v1/monitoring-rules (P3) - the missing half of the alerts
surface: alerts.py already lets a signed-in user read what fired; this lets
them define what to watch. Same PDP/RLS shape as alerts.py throughout.
Rules were previously only creatable by a script or a test fixture.
"""

import uuid

from fastapi import APIRouter, Query, status

from app.core.errors import ErrorCode, TalvrinAPIError
from app.core.pagination import PageOut
from app.modules.api.v1.deps import IdentityDep, SessionDep
from app.modules.monitoring import service
from app.modules.monitoring.models import MonitoringRuleVersion
from app.modules.monitoring.schemas import MonitoringHealthOut, RuleIn, RuleOut

router = APIRouter(prefix="/monitoring-rules", tags=["monitoring"])


def _not_found() -> TalvrinAPIError:
    return TalvrinAPIError(code=ErrorCode.NOT_FOUND, message="Not found.")


def _rejected(reason: str) -> TalvrinAPIError:
    return TalvrinAPIError(code=ErrorCode.VALIDATION_ERROR, message=reason)


def _rule_out(
    version: MonitoringRuleVersion, coverage: service.RuleCoverage | None = None
) -> RuleOut:
    return RuleOut(
        coverage_state=coverage.coverage_state if coverage else None,
        last_evaluated_at=coverage.last_evaluated_at if coverage else None,
        id=version.rule_id,
        status=version.status,
        subject_type=version.subject_type,
        subject_id=version.subject_id,
        metric_id=version.metric_id,
        predicate=version.predicate,
        threshold_value=version.threshold_value,
        rearm_threshold=version.rearm_threshold,
        debounce_seconds=version.debounce_seconds,
        notify_email=version.notify_email,
        effective_from=version.effective_from,
        created_at=version.created_at,
    )


@router.post("", status_code=status.HTTP_201_CREATED, response_model=RuleOut)
async def create_rule(body: RuleIn, session: SessionDep, identity: IdentityDep) -> RuleOut:
    from app.modules.commercial.service import QuotaExceededError, enforce_quota_limit

    try:
        await enforce_quota_limit(
            session, account_id=identity.account_id, quota_key="active_monitoring_rules"
        )
    except QuotaExceededError as exc:
        raise TalvrinAPIError(code=ErrorCode.RIGHTS_RESTRICTED, message=str(exc)) from exc

    result = await service.create_rule(
        session,
        principal_id=identity.principal_id,
        account_id=identity.account_id,
        metric_id=body.metric_id,
        predicate=body.predicate,
        threshold_value=body.threshold_value,
        instrument_isin=body.instrument_isin,
        instrument_ticker=body.instrument_ticker,
        tenor_years=body.tenor_years,
        rearm_threshold=body.rearm_threshold,
        debounce_seconds=body.debounce_seconds,
        notify_email=body.notify_email,
    )
    if isinstance(result, service.RuleRejected):
        raise _rejected(result.reason)
    await session.commit()
    return _rule_out(result)


@router.get("", response_model=PageOut[RuleOut])
async def list_rules(
    session: SessionDep,
    identity: IdentityDep,
    cursor: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
) -> PageOut[RuleOut]:
    page = await service.list_my_rules(
        session,
        principal_id=identity.principal_id,
        account_id=identity.account_id,
        cursor=cursor,
        limit=limit,
    )
    coverage = await service.rule_coverage(
        session, rule_ids=[row.rule_id for row in page.items]
    )
    return PageOut[RuleOut](
        items=[_rule_out(row, coverage.get(row.rule_id)) for row in page.items],
        next_cursor=page.next_cursor,
        has_more=page.has_more,
    )


@router.get("/health", response_model=MonitoringHealthOut)
async def monitoring_health(session: SessionDep, identity: IdentityDep) -> MonitoringHealthOut:
    status_ = await service.evaluator_status(
        session, principal_id=identity.principal_id, account_id=identity.account_id
    )
    return MonitoringHealthOut(
        evaluator=status_.evaluator, last_heartbeat_at=status_.last_heartbeat_at
    )


@router.get("/{rule_id}", response_model=RuleOut)
async def get_rule(rule_id: uuid.UUID, session: SessionDep, identity: IdentityDep) -> RuleOut:
    version = await service.get_my_rule(
        session,
        rule_id=rule_id,
        principal_id=identity.principal_id,
        account_id=identity.account_id,
    )
    if version is None:
        raise _not_found()
    coverage = await service.rule_coverage(session, rule_ids=[version.rule_id])
    return _rule_out(version, coverage.get(version.rule_id))

@router.delete('/{rule_id}', status_code=status.HTTP_204_NO_CONTENT)
async def delete_rule(rule_id: uuid.UUID, session: SessionDep, identity: IdentityDep) -> None:
    ok = await service.delete_my_rule(
        session,
        rule_id=rule_id,
        principal_id=identity.principal_id,
        account_id=identity.account_id,
    )
    if not ok:
        raise _not_found()
    await session.commit()
