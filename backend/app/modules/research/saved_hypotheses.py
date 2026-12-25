"""Saved hypotheses (plan item 2.4, TAL-GAP-002 §6 INT-03.1): "Save the
tested proposition and evidence dependencies only on user request; factual
monitors can later flag evidence changes."

A user saves a hypothesis answer from the chat. What is kept is the
proposition as they were shown it, the stored hypothesis_test_v1 result
and the evidence bundle the answer cited - never a copy of the values.
Each ingestion run re-tests every saved hypothesis against the facts held
then (recheck_saved_hypotheses): a value published late for a missing
date, or a corrected one, gives a new result, and the saved hypothesis is
flagged with when its evidence changed. The saved result stays as it was,
so the user sees both.

Shown only while every source behind both results allows display, like
any answer (fail-closed): otherwise only the user's own proposition is.
The worker reaches every account through two SECURITY DEFINER functions
(migration 0051), ids only.
"""

from __future__ import annotations

import datetime as dt
import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import DateTime, ForeignKey, Text, delete, select, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base, CreatedAtMixin, UUIDPrimaryKeyMixin
from app.core.uuid7 import new_uuid7
from app.modules.calculation.models import CalculationResult
from app.modules.calculation.pipeline import hypothesis_test


class SavedHypothesis(UUIDPrimaryKeyMixin, CreatedAtMixin, Base):
    __tablename__ = "saved_hypothesis"
    __table_args__ = {"schema": "research"}

    account_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("identity.account.id", ondelete="CASCADE"), index=True
    )
    principal_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("identity.principal.id", ondelete="CASCADE")
    )
    message_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), default=None)
    proposition: Mapped[str] = mapped_column(Text)
    request: Mapped[dict[str, Any]] = mapped_column(JSONB)
    saved_calculation_result_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("calculation.calculation_result.id")
    )
    saved_evidence_bundle_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("evidence.evidence_bundle.id")
    )
    current_calculation_result_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("calculation.calculation_result.id")
    )
    current_evidence_bundle_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("evidence.evidence_bundle.id")
    )
    last_checked_at: Mapped[dt.datetime | None] = mapped_column(
        DateTime(timezone=True), default=None
    )
    evidence_changed_at: Mapped[dt.datetime | None] = mapped_column(
        DateTime(timezone=True), default=None
    )


#: Shown in place of an outcome a source behind it may not display.
NOT_DISPLAYABLE = "NOT_DISPLAYABLE"


@dataclass(frozen=True)
class SavedHypothesisView:
    id: uuid.UUID
    proposition: str
    message_id: uuid.UUID | None
    series_label: str | None
    start: str
    end: str
    #: SUPPORTED / CONTRADICTED / INCONCLUSIVE, or NOT_DISPLAYABLE.
    saved_outcome: str
    current_outcome: str
    evidence_changed_at: dt.datetime | None
    last_checked_at: dt.datetime | None
    created_at: dt.datetime


class NotAHypothesis(Exception):
    """The message is not the user's, or did not show a hypothesis test."""


async def save_hypothesis(
    session: AsyncSession,
    *,
    account_id: uuid.UUID,
    principal_id: uuid.UUID,
    message_id: uuid.UUID,
) -> SavedHypothesisView:
    """Saves the hypothesis a chat answer showed - only on the user's
    request. Saving the same one again returns the saved one. The caller
    has applied the account's RLS context."""
    from app.modules.evidence import hypothesis_question
    from app.modules.evidence import service as evidence_service

    if not await evidence_service.is_message_visible(session, message_id=message_id):
        raise NotAHypothesis(str(message_id))
    found = await evidence_service.hypothesis_for_message(session, message_id=message_id)
    if found is None:
        raise NotAHypothesis(str(message_id))
    existing = (
        await session.execute(
            select(SavedHypothesis).where(
                SavedHypothesis.account_id == account_id,
                SavedHypothesis.saved_calculation_result_id == found.calculation_result_id,
            )
        )
    ).scalar_one_or_none()
    if existing is None:
        result = await session.get(CalculationResult, found.calculation_result_id)
        assert result is not None
        request = hypothesis_test.request_from_value(result.value)
        existing = SavedHypothesis(
            id=new_uuid7(),
            account_id=account_id,
            principal_id=principal_id,
            message_id=message_id,
            proposition=hypothesis_question.proposition_text(
                request, label=str(result.value["series_label"]), unit=str(result.value["unit"])
            ),
            request=result.value["request"],
            saved_calculation_result_id=result.id,
            saved_evidence_bundle_id=found.evidence_bundle_id,
            current_calculation_result_id=result.id,
            current_evidence_bundle_id=found.evidence_bundle_id,
        )
        session.add(existing)
        await session.flush()
    return (await _views(session, [existing]))[0]


async def list_saved_hypotheses(
    session: AsyncSession, *, account_id: uuid.UUID
) -> list[SavedHypothesisView]:
    rows = list(
        (
            await session.execute(
                select(SavedHypothesis)
                .where(SavedHypothesis.account_id == account_id)
                .order_by(SavedHypothesis.created_at.desc())
            )
        ).scalars()
    )
    return await _views(session, rows)


async def delete_saved_hypothesis(
    session: AsyncSession, *, account_id: uuid.UUID, saved_hypothesis_id: uuid.UUID
) -> bool:
    deleted = await session.execute(
        delete(SavedHypothesis)
        .where(
            SavedHypothesis.id == saved_hypothesis_id,
            SavedHypothesis.account_id == account_id,
        )
        .returning(SavedHypothesis.id)
    )
    return deleted.first() is not None


async def _views(
    session: AsyncSession, rows: list[SavedHypothesis]
) -> list[SavedHypothesisView]:
    from app.modules.evidence import service as evidence_service

    bundle_ids = list(
        {r.saved_evidence_bundle_id for r in rows} | {r.current_evidence_bundle_id for r in rows}
    )
    permitted = await evidence_service.bundles_permitting(
        session, bundle_ids=bundle_ids, action="display"
    )
    results = {
        r.id: r
        for r in (
            await session.execute(
                select(CalculationResult).where(
                    CalculationResult.id.in_(
                        [r.saved_calculation_result_id for r in rows]
                        + [r.current_calculation_result_id for r in rows]
                    )
                )
            )
        ).scalars()
    }
    views = []
    for row in rows:
        shown = permitted.get(row.saved_evidence_bundle_id, False) and permitted.get(
            row.current_evidence_bundle_id, False
        )
        saved = results[row.saved_calculation_result_id].value
        current = results[row.current_calculation_result_id].value
        views.append(
            SavedHypothesisView(
                id=row.id,
                proposition=row.proposition,
                message_id=row.message_id,
                series_label=str(saved["series_label"]) if shown else None,
                start=str(row.request["start"]),
                end=str(row.request["end"]),
                saved_outcome=str(saved["outcome"]) if shown else NOT_DISPLAYABLE,
                current_outcome=str(current["outcome"]) if shown else NOT_DISPLAYABLE,
                evidence_changed_at=row.evidence_changed_at,
                last_checked_at=row.last_checked_at,
                created_at=row.created_at,
            )
        )
    return views


@dataclass(frozen=True)
class RecheckSummary:
    checked: int
    changed: int
    #: (saved hypothesis id, refusal code) for each that could not be re-tested.
    refused: list[tuple[uuid.UUID, str]]


async def recheck_saved_hypotheses(session: AsyncSession) -> RecheckSummary:
    """The factual monitor: re-tests every saved hypothesis, in every
    account, against the facts held now, and records when its evidence
    changed. One that cannot be re-tested (its method unapproved, say) is
    left as it was and reported. Does not commit."""
    from app.modules.evidence import service as evidence_service

    now = dt.datetime.now(dt.UTC)
    pending = (
        await session.execute(text("SELECT * FROM research.saved_hypotheses_to_check()"))
    ).all()
    changed, refused = 0, []
    for saved_id, current_id in pending:
        outcome = await hypothesis_test.retest(session, current_id)
        if isinstance(outcome, hypothesis_test.HypothesisRefused):
            refused.append((saved_id, outcome.reason_code))
            continue
        bundle_id = None  # unchanged: the function keeps the current bundle
        if outcome.id != current_id:
            changed += 1
            bundle_id = await evidence_service.bundle_for_calculation(
                session, calculation_result_id=outcome.id
            )
        await session.execute(
            text(
                "SELECT research.record_hypothesis_check("
                "CAST(:id AS uuid), CAST(:result AS uuid), CAST(:bundle AS uuid), :at)"
            ),
            {"id": saved_id, "result": outcome.id, "bundle": bundle_id, "at": now},
        )
    return RecheckSummary(checked=len(pending), changed=changed, refused=refused)

