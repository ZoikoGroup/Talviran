"""Saved research (plan item 2.6, TAL-GAP-002 §11 INT-05.2, G15).

"Save research - persist explicit item/version reference and selected
view settings." "Reopen research - reauthorize; show saved version and
any newer revision. Never silently substitute today's result for the
saved one."

A saved item references one stored chat answer (research.message, which
is never rewritten), so reopening it shows exactly that answer - never a
fresh one. What is saved with it is the view: the panel open, the facts
table's sort and filter, the units, a comparison period and the scenario
the answer showed. The view is encrypted with the account's data key,
like all research text; it holds no credentials, tokens or URLs.

Reopening rechecks everything: the answer is shown only while every
source behind it still allows display (otherwise the same withheld text a
reopened chat shows), a correction that reached it is reported beside it,
and a later answer the user saved as a revision is named, so a newer
result is offered, never substituted.

A change to the saved view quotes the version it was made against
(optimistic concurrency); a stale one is refused, so two tabs cannot
silently overwrite each other. Saving a later answer as a revision does
the same against the item it revises, which then names it.
"""

from __future__ import annotations

import datetime as dt
import json
import uuid
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy import DateTime, ForeignKey, Integer, LargeBinary, select, text, update
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base, CreatedAtMixin, UUIDPrimaryKeyMixin
from app.core.uuid7 import new_uuid7
from app.modules.research import crypto
from app.modules.research import service as research_service
from app.modules.rights.engine import RightsAction


class SavedResearch(UUIDPrimaryKeyMixin, CreatedAtMixin, Base):
    __tablename__ = "saved_research"
    __table_args__ = {"schema": "research"}

    account_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("identity.account.id", ondelete="CASCADE"), index=True
    )
    principal_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("identity.principal.id", ondelete="CASCADE")
    )
    # research.conversation and research.message have no ORM models (the
    # research service reads them in SQL); migration 0053 holds both keys.
    conversation_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True))
    message_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True))
    revision_of_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("research.saved_research.id", ondelete="SET NULL"),
        default=None,
    )
    view_state: Mapped[bytes] = mapped_column(LargeBinary)
    version: Mapped[int] = mapped_column(Integer, default=1)
    updated_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )


class ViewState(BaseModel):
    """The view settings saved with an answer - a closed set, so nothing
    else (a token, a URL, a raw query) can ride along."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    panel: Literal["answer", "facts", "evidence"] = "answer"
    #: The facts-table column sorted on, and which way.
    sort_column: str | None = Field(default=None, max_length=100)
    sort_direction: Literal["asc", "desc"] = "asc"
    #: Text the facts-table rows were filtered on.
    row_filter: str | None = Field(default=None, max_length=200)
    units: Literal["%", "bp"] | None = None
    comparison_start: dt.date | None = None
    comparison_end: dt.date | None = None
    #: A scenario result the answer showed (must be one it cites).
    scenario_result_id: uuid.UUID | None = None

    @model_validator(mode="after")
    def _period_in_order(self) -> ViewState:
        if (
            self.comparison_start is not None
            and self.comparison_end is not None
            and self.comparison_start > self.comparison_end
        ):
            raise ValueError("comparison_start is after comparison_end")
        return self


class NotFound(Exception):
    """No such saved item, or no such answer, for this account."""


class InvalidView(Exception):
    """The view names something the answer does not show."""


class VersionConflict(Exception):
    """The item changed since the version quoted (or already has a
    revision): re-read it and try again."""

    def __init__(self, current_version: int) -> None:
        super().__init__(f"current version is {current_version}")
        self.current_version = current_version


class InvalidRevision(Exception):
    """A revision must be a later answer than the one it revises."""


@dataclass(frozen=True)
class SavedResearchSummary:
    id: uuid.UUID
    conversation_id: uuid.UUID
    message_id: uuid.UUID
    #: The question the saved answer replied to (None if none precedes it).
    question: str | None
    answered_at: dt.datetime
    version: int
    revision_of_id: uuid.UUID | None
    #: A later answer saved as a revision of this one, if any.
    newer_revision_id: uuid.UUID | None
    #: A material correction has reached the saved answer since.
    corrected: bool
    created_at: dt.datetime
    updated_at: dt.datetime


@dataclass(frozen=True)
class SavedResearchDetail:
    summary: SavedResearchSummary
    #: The saved answer exactly as stored - or the withheld text while a
    #: source behind it no longer allows display.
    answer: str
    displayable: bool
    view: ViewState
    reassessment_correction_id: uuid.UUID | None


def _aad(item_id: uuid.UUID) -> bytes:
    return b"saved_research:" + item_id.bytes


def _seal(dek: bytes, item_id: uuid.UUID, view: ViewState) -> bytes:
    return crypto.encrypt(dek, view.model_dump_json(), aad=_aad(item_id))


def _open(dek: bytes, item_id: uuid.UUID, blob: bytes) -> ViewState:
    return ViewState.model_validate_json(crypto.decrypt(dek, bytes(blob), aad=_aad(item_id)))


def parse_view(raw: dict[str, Any] | None) -> ViewState:
    """A ViewState from request JSON; InvalidView if it is not one."""
    try:
        return ViewState.model_validate(raw or {})
    except ValidationError as exc:
        raise InvalidView(json.dumps(exc.errors(include_url=False), default=str)) from None


@dataclass(frozen=True)
class _Answer:
    id: uuid.UUID
    conversation_id: uuid.UUID
    seq: int
    created_at: dt.datetime
    reassessment_correction_id: uuid.UUID | None


async def _answer(session: AsyncSession, message_id: uuid.UUID) -> _Answer:
    """The user's own stored assistant answer in a chat not deleted (RLS
    scopes the read to the caller's account)."""
    row = (
        await session.execute(
            text(
                "SELECT m.id, m.conversation_id, m.seq, m.created_at, "
                "       m.reassessment_correction_id "
                "FROM research.message AS m "
                "JOIN research.conversation AS c ON c.id = m.conversation_id "
                "WHERE m.id = :id AND m.role = :role AND c.deleted_at IS NULL"
            ),
            {"id": message_id, "role": research_service.ROLE_ASSISTANT},
        )
    ).first()
    if row is None:
        raise NotFound(str(message_id))
    return _Answer(
        id=row.id,
        conversation_id=row.conversation_id,
        seq=row.seq,
        created_at=row.created_at,
        reassessment_correction_id=row.reassessment_correction_id,
    )


async def _check_view(session: AsyncSession, message_id: uuid.UUID, view: ViewState) -> None:
    from app.modules.evidence import service as evidence_service

    if view.scenario_result_id is not None and view.scenario_result_id not in (
        await evidence_service.message_calculation_ids(session, message_id=message_id)
    ):
        raise InvalidView("scenario_result_id is not a result this answer shows")


async def save_research(
    session: AsyncSession,
    *,
    account_id: uuid.UUID,
    principal_id: uuid.UUID,
    message_id: uuid.UUID,
    view: ViewState,
    dek: bytes,
    revision_of: tuple[uuid.UUID, int] | None = None,
) -> uuid.UUID:
    """Saves a chat answer with its view - only on the user's request.
    Saving the same answer again returns the item already saved, unchanged.
    `revision_of` is (item id, the version the user saw): the answer is
    then saved as that item's revision, refused if the item has changed or
    already has one. The caller has applied the account's RLS context."""
    answer = await _answer(session, message_id)
    await _check_view(session, message_id, view)
    existing = (
        await session.execute(
            select(SavedResearch.id).where(
                SavedResearch.account_id == account_id,
                SavedResearch.message_id == message_id,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        return existing

    parent_id: uuid.UUID | None = None
    if revision_of is not None:
        parent_id, expected = revision_of
        parent = (
            await session.execute(
                select(SavedResearch)
                .where(SavedResearch.id == parent_id, SavedResearch.account_id == account_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if parent is None:
            raise NotFound(str(parent_id))
        has_revision = (
            await session.execute(
                select(SavedResearch.id).where(SavedResearch.revision_of_id == parent_id)
            )
        ).first() is not None
        if parent.version != expected or has_revision:
            raise VersionConflict(parent.version)
        if answer.created_at <= (await _answer(session, parent.message_id)).created_at:
            raise InvalidRevision(str(message_id))
        parent.version += 1
        parent.updated_at = dt.datetime.now(dt.UTC)

    item_id = new_uuid7()
    session.add(
        SavedResearch(
            id=item_id,
            account_id=account_id,
            principal_id=principal_id,
            conversation_id=answer.conversation_id,
            message_id=message_id,
            revision_of_id=parent_id,
            view_state=_seal(dek, item_id, view),
        )
    )
    await session.flush()
    return item_id


async def update_view(
    session: AsyncSession,
    *,
    item_id: uuid.UUID,
    expected_version: int,
    view: ViewState,
    dek: bytes,
) -> int:
    """Replaces the saved view if the item is still at expected_version;
    returns the new version. VersionConflict otherwise."""
    item = await session.get(SavedResearch, item_id)
    if item is None:
        raise NotFound(str(item_id))
    await _check_view(session, item.message_id, view)
    new_version = (
        await session.execute(
            update(SavedResearch)
            .where(SavedResearch.id == item_id, SavedResearch.version == expected_version)
            .values(
                view_state=_seal(dek, item_id, view),
                version=SavedResearch.version + 1,
                updated_at=dt.datetime.now(dt.UTC),
            )
            .returning(SavedResearch.version)
        )
    ).scalar_one_or_none()
    if new_version is None:
        await session.refresh(item)
        raise VersionConflict(item.version)
    return int(new_version)


async def delete_research(session: AsyncSession, *, item_id: uuid.UUID) -> bool:
    item = await session.get(SavedResearch, item_id)
    if item is None:
        return False
    await session.delete(item)
    await session.flush()
    return True


async def _summaries(
    session: AsyncSession, items: list[SavedResearch], dek: bytes
) -> dict[uuid.UUID, tuple[SavedResearchSummary, _Answer]]:
    """Each live item's summary (an item whose chat was deleted is left
    out), with the question its answer replied to."""
    newer = {
        parent: child
        for child, parent in (
            await session.execute(
                select(SavedResearch.id, SavedResearch.revision_of_id).where(
                    SavedResearch.revision_of_id.in_([i.id for i in items])
                )
            )
        ).all()
    }
    out: dict[uuid.UUID, tuple[SavedResearchSummary, _Answer]] = {}
    for item in items:
        try:
            answer = await _answer(session, item.message_id)
        except NotFound:
            continue
        question = (
            await session.execute(
                text(
                    "SELECT content FROM research.message WHERE conversation_id = :c "
                    "AND seq < :s AND role = :role ORDER BY seq DESC LIMIT 1"
                ),
                {"c": answer.conversation_id, "s": answer.seq, "role": research_service.ROLE_USER},
            )
        ).scalar_one_or_none()
        out[item.id] = (
            SavedResearchSummary(
                id=item.id,
                conversation_id=answer.conversation_id,
                message_id=item.message_id,
                question=(
                    crypto.decrypt(
                        dek, bytes(question), aad=crypto.conversation_aad(answer.conversation_id)
                    )
                    if question is not None
                    else None
                ),
                answered_at=answer.created_at,
                version=item.version,
                revision_of_id=item.revision_of_id,
                newer_revision_id=newer.get(item.id),
                corrected=answer.reassessment_correction_id is not None,
                created_at=item.created_at,
                updated_at=item.updated_at,
            ),
            answer,
        )
    return out


async def list_research(session: AsyncSession, *, dek: bytes) -> list[SavedResearchSummary]:
    """The caller's saved items, newest first (RLS scopes the read)."""
    items = list(
        (
            await session.execute(
                select(SavedResearch).order_by(SavedResearch.created_at.desc())
            )
        ).scalars()
    )
    found = await _summaries(session, items, dek)
    return [found[i.id][0] for i in items if i.id in found]


async def get_research(
    session: AsyncSession, *, item_id: uuid.UUID, dek: bytes
) -> SavedResearchDetail:
    """Reopens one saved item: the saved answer exactly as stored,
    reauthorized now, with its view and any newer revision named."""
    from app.modules.evidence import service as evidence_service

    item = await session.get(SavedResearch, item_id)
    if item is None:
        raise NotFound(str(item_id))
    found = await _summaries(session, [item], dek)
    if item.id not in found:
        raise NotFound(str(item_id))
    summary, answer = found[item.id]
    displayable = (
        await evidence_service.messages_permitting(
            session, message_ids=[answer.id], action="display"
        )
    ).get(answer.id, False)
    content = (
        await session.execute(
            text("SELECT content FROM research.message WHERE id = :id"), {"id": answer.id}
        )
    ).scalar_one()
    return SavedResearchDetail(
        summary=summary,
        answer=(
            crypto.decrypt(
                dek, bytes(content), aad=crypto.conversation_aad(answer.conversation_id)
            )
            if displayable
            else evidence_service.WITHHELD_FROM_DISPLAY
        ),
        displayable=displayable,
        view=_open(dek, item.id, item.view_state),
        reassessment_correction_id=answer.reassessment_correction_id if displayable else None,
    )


class ExportNotPermitted(Exception):
    """A source behind the saved answer does not allow its data to be
    displayed or exported now."""


@dataclass(frozen=True)
class SavedResearchExport:
    """One saved item at one version, everything an export prints: the
    answer exactly as stored (its text, facts table and citations come from
    that one stored message, so they cannot be mixed with another version),
    its view, and the evidence bundle behind it."""

    detail: SavedResearchDetail
    evidence_bundle_id: uuid.UUID | None
    exported_at: dt.datetime


async def export_research(
    session: AsyncSession, *, item_id: uuid.UUID, expected_version: int, dek: bytes
) -> SavedResearchExport:
    """The saved item exactly at the version the user is looking at,
    reauthorized at this moment (V38, TAL-GAP-003 §§4-8).

    The row is locked first, so a view change or a revision cannot land
    between the version check and the read: the export is that one version
    or nothing. VersionConflict if the item has moved on (the user reopens
    and exports again), ExportNotPermitted if any source behind the answer
    no longer allows display or export - nothing of the answer is returned
    then. Nothing is cached: every export asks again."""
    from app.modules.evidence import service as evidence_service

    item = (
        await session.execute(
            select(SavedResearch).where(SavedResearch.id == item_id).with_for_update()
        )
    ).scalar_one_or_none()
    if item is None:
        raise NotFound(str(item_id))
    if item.version != expected_version:
        raise VersionConflict(item.version)
    actions: tuple[RightsAction, ...] = ("display", "export")
    for action in actions:
        if not (
            await evidence_service.messages_permitting(
                session, message_ids=[item.message_id], action=action
            )
        ).get(item.message_id, False):
            raise ExportNotPermitted(str(item_id))
    detail = await get_research(session, item_id=item_id, dek=dek)
    if not detail.displayable:
        raise ExportNotPermitted(str(item_id))
    evidence = await evidence_service.get_evidence_for_message(
        session, message_id=item.message_id
    )
    return SavedResearchExport(
        detail=detail,
        evidence_bundle_id=evidence.evidence_bundle_id if evidence is not None else None,
        exported_at=dt.datetime.now(dt.UTC),
    )
