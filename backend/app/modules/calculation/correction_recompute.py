"""Recompute what a material correction reached (plan item 2.3 step 2,
TAL-GAP-002 INT-04.1: "Re-evaluate ... and recompute eligible descendants
in dependency order. Stop on conflicts or unapproved methods.").

Input: the CALCULATION members of a correction's impact set (market.
correction_impact, written by market/pipeline/correction_propagation.py).
Each is recomputed by its own pipeline - the same approved method, for
the same instrument and date - in dependency order (a model price before
the risk measures built on it, those before a scenario built on them), so
each reads its inputs' corrected versions. The pipelines themselves
decide what changed: a new value supersedes the old row (kept, as
always), the same value leaves it alone. Nothing here computes a number.

Stops, never guesses:
- a pipeline that refuses (unapproved method, missing input) -> STOPPED;
- a calculation with no recompute path (a past spread, which its
  pipeline only computes for the latest curves) -> STOPPED;
- anything depending on a STOPPED or BLOCKED calculation -> BLOCKED.

Writes one calculation.correction_recompute row per calculation. A
recomputed, unchanged or already-superseded row is final: a second call
does not touch it. A STOPPED or BLOCKED row is retried in place on every
call (attempts, updated_at), so once its method is approved or its input
recomputed, it goes through; one that can never be recomputed is closed
by a person with mark_reviewed (scripts/review_correction_recompute.py),
which keeps the original calculation and records why.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.audit.service import record_event
from app.modules.calculation.models import (
    RECOMPUTE_ALREADY_SUPERSEDED,
    RECOMPUTE_BLOCKED,
    RECOMPUTE_RECOMPUTED,
    RECOMPUTE_RETRYABLE,
    RECOMPUTE_REVIEWED,
    RECOMPUTE_STOPPED,
    RECOMPUTE_UNCHANGED,
    CalculationDependency,
    CalculationResult,
    CalculationSupersession,
    CorrectionRecompute,
)
from app.modules.calculation.pipeline import (
    gilt_yield_shock_scenario,
    hypothesis_test,
    treasury_yield_shock_scenario,
)
from app.modules.calculation.pipeline.curve_pricing import (
    METRIC_MODEL_IMPLIED_CLEAN_PRICE,
    compute_and_persist_model_implied_price,
)
from app.modules.calculation.pipeline.gilt_holding_period_return_pricing import (
    METRIC_GILT_HOLDING_PERIOD_RETURN,
    compute_and_persist_holding_period_return,
)
from app.modules.calculation.pipeline.gilt_model_risk_metrics_pricing import (
    METRIC_GILT_MODEL_RISK_METRICS,
    compute_and_persist_gilt_model_risk_metrics,
)
from app.modules.calculation.pipeline.gilt_risk_metrics_pricing import (
    METRIC_GILT_RISK_METRICS,
    compute_and_persist_gilt_risk_metrics,
)
from app.modules.calculation.pipeline.treasury_curve_pricing import (
    METRIC_TREASURY_MODEL_IMPLIED_CLEAN_PRICE,
    compute_and_persist_treasury_model_implied_price,
)
from app.modules.calculation.pipeline.treasury_risk_metrics_pricing import (
    METRIC_TREASURY_RISK_METRICS,
    compute_and_persist_treasury_risk_metrics,
)
from app.modules.calculation.pipeline.yield_shock_scenario import (
    ScenarioComputed,
    ScenarioRefused,
)
from app.modules.calculation.specs.gilt_yield_shock_v1.implementation import YieldShock
from app.modules.market.models import IMPACT_CALCULATION, CorrectionImpact

NO_RECOMPUTE_PATH = "no recompute path for this calculation"


@dataclass(frozen=True)
class _Ran:
    """A pipeline's answer: the result it left ACTIVE, or why it refused."""

    result_id: uuid.UUID | None
    refused: str | None = None


_Recompute = Callable[[AsyncSession, CalculationResult], Awaitable[_Ran]]


def _ran(outcome: Any) -> _Ran:
    if hasattr(outcome, "calculation_result_id"):
        return _Ran(result_id=outcome.calculation_result_id)
    return _Ran(result_id=None, refused=str(getattr(outcome, "reason", "refused")))


def _by_date(
    pipeline: Callable[..., Awaitable[Any]],
) -> _Recompute:
    async def run(session: AsyncSession, old: CalculationResult) -> _Ran:
        return _ran(
            await pipeline(
                session, instrument_id=old.subject_id, as_of_date=old.as_of_date,
                calculation_specification_id=old.calculation_specification_id,
            )
        )

    return run


async def _holding_period(session: AsyncSession, old: CalculationResult) -> _Ran:
    return _ran(
        await compute_and_persist_holding_period_return(
            session, instrument_id=old.subject_id,
            start_date=dt.date.fromisoformat(old.value["start_date"]),
            end_date=dt.date.fromisoformat(old.value["end_date"]),
            calculation_specification_id=old.calculation_specification_id,
        )
    )


def _scenario(
    run_shock: Callable[..., Awaitable[ScenarioComputed | ScenarioRefused]],
    latest_baseline: Callable[..., Awaitable[CalculationResult | None]],
) -> _Recompute:
    async def run(session: AsyncSession, old: CalculationResult) -> _Ran:
        # A scenario reprices from its bond's newest baseline; rerun it only
        # when that is still the baseline's own date, never on another day's.
        baseline = await latest_baseline(session, instrument_id=old.subject_id)
        if baseline is None or baseline.as_of_date != old.as_of_date:
            return _Ran(result_id=None, refused="a newer baseline exists for this bond")
        raw = old.value["shock"]
        outcome = await run_shock(
            session, instrument_id=old.subject_id,
            shock=YieldShock(raw["operation"], Decimal(raw["value"]), raw["unit"]),
        )
        if isinstance(outcome, ScenarioRefused):
            return _Ran(result_id=None, refused=outcome.reason_code)
        if outcome.calculation_result_id != old.id:
            _supersede(session, old, outcome.calculation_result_id)
        return _Ran(result_id=outcome.calculation_result_id)

    return run


def _supersede(session: AsyncSession, old: CalculationResult, new_id: uuid.UUID) -> None:
    """For results stored side by side (scenarios, hypothesis tests), whose
    pipelines never supersede: the recomputed one replaces the old one."""
    old.status = "SUPERSEDED"
    old.superseded_by_id = new_id
    session.add(
        CalculationSupersession(
            old_calculation_result_id=old.id,
            new_calculation_result_id=new_id,
            reason="recomputed after a correction to an input",
        )
    )


async def _hypothesis(session: AsyncSession, old: CalculationResult) -> _Ran:
    """Re-tests the same proposition over the same dates against the facts
    held now, so the corrected value is the one tested (item 2.4)."""
    outcome = await hypothesis_test.run_hypothesis_test(
        session, hypothesis_test.request_from_value(old.value)
    )
    if isinstance(outcome, hypothesis_test.HypothesisRefused):
        return _Ran(result_id=None, refused=outcome.reason_code)
    if outcome.calculation_result_id != old.id:
        _supersede(session, old, outcome.calculation_result_id)
    return _Ran(result_id=outcome.calculation_result_id)


RECOMPUTERS: dict[str, _Recompute] = {
    METRIC_MODEL_IMPLIED_CLEAN_PRICE: _by_date(compute_and_persist_model_implied_price),
    METRIC_TREASURY_MODEL_IMPLIED_CLEAN_PRICE: _by_date(
        compute_and_persist_treasury_model_implied_price
    ),
    METRIC_GILT_MODEL_RISK_METRICS: _by_date(compute_and_persist_gilt_model_risk_metrics),
    METRIC_GILT_RISK_METRICS: _by_date(compute_and_persist_gilt_risk_metrics),
    METRIC_TREASURY_RISK_METRICS: _by_date(compute_and_persist_treasury_risk_metrics),
    METRIC_GILT_HOLDING_PERIOD_RETURN: _holding_period,
    gilt_yield_shock_scenario.METRIC_GILT_YIELD_SHOCK_SCENARIO: _scenario(
        gilt_yield_shock_scenario.run_gilt_yield_shock,
        gilt_yield_shock_scenario.latest_baseline,
    ),
    treasury_yield_shock_scenario.METRIC_TREASURY_YIELD_SHOCK_SCENARIO: _scenario(
        treasury_yield_shock_scenario.run_treasury_yield_shock,
        treasury_yield_shock_scenario.latest_baseline,
    ),
    hypothesis_test.METRIC_HYPOTHESIS_TEST: _hypothesis,
}


def _dependency_order(
    ids: list[uuid.UUID], depth: dict[uuid.UUID, int], inputs: dict[uuid.UUID, set[uuid.UUID]]
) -> list[uuid.UUID]:
    """Inputs before what is built on them (Kahn's algorithm over the
    impact set's own edges); ties by depth, then id, so the order is
    deterministic."""
    remaining = {i: set(inputs.get(i, set())) & set(ids) for i in ids}
    order: list[uuid.UUID] = []
    while remaining:
        ready = sorted(
            (i for i, deps in remaining.items() if not deps), key=lambda i: (depth[i], str(i))
        )
        if not ready:  # a cycle: impossible by construction; never loop
            ready = sorted(remaining, key=lambda i: (depth[i], str(i)))
        for i in ready:
            order.append(i)
            del remaining[i]
        for deps in remaining.values():
            deps.difference_update(ready)
    return order


async def pending_corrections(session: AsyncSession) -> list[uuid.UUID]:
    """Corrections whose impact set holds calculations not yet recomputed,
    or STOPPED or BLOCKED ones to retry, oldest first (the ingestion worker
    runs them, one transaction each)."""
    recomputed = select(CorrectionRecompute.correction_event_id).distinct()
    retry = select(CorrectionRecompute.correction_event_id).where(
        CorrectionRecompute.outcome.in_(RECOMPUTE_RETRYABLE)
    )
    rows = await session.execute(
        select(CorrectionImpact.correction_event_id)
        .where(
            CorrectionImpact.target_kind == IMPACT_CALCULATION,
            CorrectionImpact.correction_event_id.not_in(recomputed)
            | CorrectionImpact.correction_event_id.in_(retry),
        )
        .group_by(CorrectionImpact.correction_event_id)
        .order_by(func.min(CorrectionImpact.created_at))
    )
    return list(rows.scalars())


async def recompute_for_correction(
    session: AsyncSession, *, correction_event_id: uuid.UUID
) -> list[CorrectionRecompute]:
    """Recomputes the correction's affected calculations (module docstring).
    Does not commit."""
    done = {
        row.calculation_result_id: row
        for row in (
            await session.execute(
                select(CorrectionRecompute).where(
                    CorrectionRecompute.correction_event_id == correction_event_id
                )
            )
        ).scalars()
    }
    if done and not any(r.outcome in RECOMPUTE_RETRYABLE for r in done.values()):
        return list(done.values())

    depth = {
        row.target_id: row.depth
        for row in (
            await session.execute(
                select(CorrectionImpact).where(
                    CorrectionImpact.correction_event_id == correction_event_id,
                    CorrectionImpact.target_kind == IMPACT_CALCULATION,
                )
            )
        ).scalars()
    }
    if not depth:
        return []
    inputs: dict[uuid.UUID, set[uuid.UUID]] = {}
    for edge in (
        await session.execute(
            select(CalculationDependency).where(
                CalculationDependency.calculation_result_id.in_(list(depth))
            )
        )
    ).scalars():
        inputs.setdefault(edge.calculation_result_id, set()).add(edge.input_calculation_result_id)

    outcomes: dict[uuid.UUID, CorrectionRecompute] = {}
    for result_id in _dependency_order(list(depth), depth, inputs):
        previous = done.get(result_id)
        if previous is not None and previous.outcome not in RECOMPUTE_RETRYABLE:
            outcomes[result_id] = previous  # final, or kept by a reviewer
            continue
        old = await session.get(CalculationResult, result_id)
        assert old is not None
        row = await _recompute_one(
            session, old,
            blocked=any(
                outcomes[i].outcome in (RECOMPUTE_STOPPED, RECOMPUTE_BLOCKED, RECOMPUTE_REVIEWED)
                for i in inputs.get(result_id, set()) if i in outcomes
            ),
        )
        if previous is None:
            row.correction_event_id = correction_event_id
            session.add(row)
            outcomes[result_id] = row
        else:
            previous.outcome = row.outcome
            previous.new_calculation_result_id = row.new_calculation_result_id
            previous.reason = row.reason
            previous.attempts += 1
            previous.updated_at = dt.datetime.now(dt.UTC)
            outcomes[result_id] = previous
        await session.flush()
    return list(outcomes.values())


class NotReviewable(Exception):
    """mark_reviewed on a calculation that is not STOPPED or BLOCKED."""


async def mark_reviewed(
    session: AsyncSession,
    *,
    correction_event_id: uuid.UUID,
    calculation_result_id: uuid.UUID,
    note: str,
    reviewer: str,
) -> CorrectionRecompute:
    """A person has reviewed a STOPPED or BLOCKED calculation and keeps the
    original (for example a past spread, which has no recompute path). It
    is never retried again, and an answer citing it says it was reviewed.
    Recorded in the audit log with the reviewer's name. Does not commit."""
    note, reviewer = note.strip(), reviewer.strip()
    if not note or not reviewer:
        raise NotReviewable("a review needs a reviewer and a note saying why the original is kept")
    row = (
        await session.execute(
            select(CorrectionRecompute).where(
                CorrectionRecompute.correction_event_id == correction_event_id,
                CorrectionRecompute.calculation_result_id == calculation_result_id,
            )
        )
    ).scalar_one_or_none()
    if row is None or row.outcome not in RECOMPUTE_RETRYABLE:
        raise NotReviewable(
            f"calculation {calculation_result_id} is "
            f"{'not in this correction' if row is None else row.outcome}"
        )
    previous = row.outcome
    row.outcome = RECOMPUTE_REVIEWED
    row.review_note = note[:500]
    row.updated_at = dt.datetime.now(dt.UTC)
    await record_event(
        session,
        event_type="calculation.correction_recompute.reviewed",
        subject_type="calculation_result",
        subject_id=str(calculation_result_id),
        payload={
            "correction_event_id": str(correction_event_id),
            "previous_outcome": previous,
            "reason": row.reason,
            "reviewer": reviewer,
            "note": row.review_note,
        },
    )
    await session.flush()
    return row


async def needing_review(session: AsyncSession) -> list[CorrectionRecompute]:
    """Every STOPPED or BLOCKED calculation, oldest correction first."""
    return list(
        (
            await session.execute(
                select(CorrectionRecompute)
                .where(CorrectionRecompute.outcome.in_(RECOMPUTE_RETRYABLE))
                .order_by(CorrectionRecompute.created_at)
            )
        ).scalars()
    )


async def _recompute_one(
    session: AsyncSession, old: CalculationResult, *, blocked: bool
) -> CorrectionRecompute:
    def row(outcome: str, new: uuid.UUID | None = None, reason: str | None = None) -> (
        CorrectionRecompute
    ):
        return CorrectionRecompute(
            calculation_result_id=old.id, outcome=outcome, new_calculation_result_id=new,
            reason=reason[:500] if reason else None,
        )

    if blocked:
        return row(RECOMPUTE_BLOCKED, reason="a calculation it is built on was not recomputed")
    if old.status != "ACTIVE":
        return row(RECOMPUTE_ALREADY_SUPERSEDED, new=old.superseded_by_id)
    recompute = RECOMPUTERS.get(old.metric_id)
    if recompute is None:
        return row(RECOMPUTE_STOPPED, reason=NO_RECOMPUTE_PATH)
    ran = await recompute(session, old)
    await session.flush()
    if ran.result_id is None:
        return row(RECOMPUTE_STOPPED, reason=ran.refused)
    if ran.result_id == old.id:
        return row(RECOMPUTE_UNCHANGED, new=old.id)
    return row(RECOMPUTE_RECOMPUTED, new=ran.result_id)
