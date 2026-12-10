"""Open source conflicts behind published facts (TAL-GAP-001 G07 "show
conflict", plan item 1.9).

reconcile.py never resolves a disagreement by itself: when two sources
disagree it records a CONFLICT decision and leaves the last accepted fact
in place. Before this module, that conflict was only a database row - chat
and the Evidence panel showed the accepted value as if nothing disputed it.

A fact has an open conflict when the most recent reconciliation decision
for its subject, metric and period is a CONFLICT. A later ACCEPTED or
NO_CHANGE decision for the same period (the sources agree again, or one is
corrected) closes it. Decisions recorded before migration 0045 have no
period and are never matched.

A disagreeing source's value is only shown if that source's rights profile
allows "display"; otherwise the notice says the source disagrees without
quoting it (RIGHTS-001: displaying a value is its own permission).
"""

import datetime as dt
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.market.models import (
    AcceptedFact,
    ReconciliationDecision,
    Source,
    SourceObservation,
)
from app.modules.rights.engine import RightsDecision, evaluate_action

_METRIC_LABELS = {
    "EQUITY_EOD_PRICE": "closing price",
    "FX_SPOT_RATE": "exchange rate",
    "GILT_MARKET_CLOSE_PRICE": "gilt closing price",
    "GILT_REFERENCE_TERMS": "gilt terms",
    "TREASURY_EOD_PRICE": "Treasury end-of-day price",
    "TREASURY_SECURITY_REFERENCE_TERMS": "Treasury security terms",
    "UK_GILT_NOMINAL_SPOT_CURVE": "UK gilt spot curve point",
    "US_TREASURY_PAR_YIELD_CURVE": "US Treasury par yield",
    "MACRO_CPI": "CPI figure",
    "MACRO_GDP": "GDP figure",
}


@dataclass(frozen=True)
class SourceStatement:
    source_name: str
    # None when this source's rights do not allow its value to be displayed.
    value: dict[str, Any] | None


@dataclass(frozen=True)
class OpenConflict:
    fact_id: uuid.UUID
    metric_id: str
    period_start: dt.datetime | None
    statements: tuple[SourceStatement, ...]
    # The value fields the sources disagree on, worked out from every
    # source's value (including ones not displayed - only field names are
    # kept from those), so the sentence quotes just what differs.
    differing_fields: tuple[str, ...] = ()


async def open_conflicts(
    session: AsyncSession, fact_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, OpenConflict]:
    """The open conflict behind each of fact_ids, keyed by fact id; facts
    with no open conflict are absent."""
    if not fact_ids:
        return {}
    facts = (
        await session.execute(select(AcceptedFact).where(AcceptedFact.id.in_(set(fact_ids))))
    ).scalars().all()

    found: dict[uuid.UUID, OpenConflict] = {}
    for fact in facts:
        latest = (
            await session.execute(
                select(ReconciliationDecision)
                .where(
                    ReconciliationDecision.subject_id == fact.subject_id,
                    ReconciliationDecision.metric_id == fact.metric_id,
                    ReconciliationDecision.valid_range.is_not(None),
                    ReconciliationDecision.valid_range.op("&&")(fact.valid_range),
                )
                .order_by(
                    ReconciliationDecision.created_at.desc(), ReconciliationDecision.id.desc()
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if latest is None or latest.decision != "CONFLICT" or not latest.conflicting_values:
            continue
        found[fact.id] = OpenConflict(
            fact_id=fact.id,
            metric_id=fact.metric_id,
            period_start=fact.valid_range.lower,
            statements=tuple(await _statements(session, latest.conflicting_values)),
            differing_fields=_differing_fields(
                [entry["value"] for entry in latest.conflicting_values]
            ),
        )
    return found


def _differing_fields(values: list[dict[str, Any]]) -> tuple[str, ...]:
    keys = {k for v in values for k in v}
    return tuple(sorted(k for k in keys if len({str(v.get(k)) for v in values}) > 1))


async def _statements(
    session: AsyncSession, conflicting_values: list[dict[str, Any]]
) -> list[SourceStatement]:
    statements = []
    for entry in conflicting_values:
        source_name = (
            await session.execute(select(Source.name).where(Source.code == entry["source_code"]))
        ).scalar_one_or_none() or entry["source_code"]
        rights_profile_id = (
            await session.execute(
                select(SourceObservation.rights_profile_id).where(
                    SourceObservation.id == uuid.UUID(entry["observation_id"])
                )
            )
        ).scalar_one_or_none()
        displayable = (
            rights_profile_id is not None
            and await evaluate_action(session, "display", rights_profile_id)
            == RightsDecision.ALLOW
        )
        statements.append(
            SourceStatement(source_name=source_name, value=entry["value"] if displayable else None)
        )
    return statements


def describe_conflict(conflict: OpenConflict) -> str:
    """One plain sentence a user can read next to the disputed value: who
    says what, on only the fields that actually differ."""
    label = _METRIC_LABELS.get(
        conflict.metric_id, conflict.metric_id.replace("_", " ").lower()
    )
    when = (
        f" for {conflict.period_start.day} {conflict.period_start:%b %Y}"
        if conflict.period_start is not None
        and conflict.period_start.year > 1900
        else ""
    )
    differing = conflict.differing_fields
    parts = []
    for statement in conflict.statements:
        if statement.value is None:
            parts.append(f"{statement.source_name} gives a different value (not shown: "
                         "its licence does not allow display)")
        else:
            fields = ", ".join(f"{k.replace('_', ' ')} {statement.value.get(k)}"
                               for k in differing) or "a different value"
            parts.append(f"{statement.source_name} gives {fields}")
    return (
        f"Sources disagree on the {label}{when}: {'; '.join(parts)}. "
        "The figure shown is the last one Talvrin reconciled before they disagreed; "
        "it stays unconfirmed until the sources agree."
    )
