"""Saved research (plan item 2.6, TAL-GAP-002 §10-11, G15): save a chat
answer with its view, list and reopen saved items, change a saved view,
save a later answer as a revision, remove one (research/saved_research.py).

A change quotes the version it was made against in If-Match (the ETag a
read returned); a stale one gets 412 with the current version, so a
second tab never silently overwrites the first.
"""

import datetime as dt
import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Header, Response, status
from pydantic import BaseModel

from app.core.errors import ErrorCode, TalvrinAPIError
from app.modules.api.v1.chats import CorrectionNoticeOut, RecalculationOut
from app.modules.api.v1.deps import DekDep, IdentityDep, SessionDep
from app.modules.audit import service as audit_service
from app.modules.commercial import service as commercial_service
from app.modules.evidence import correction_notice
from app.modules.research import crypto
from app.modules.research import saved_research as store

router = APIRouter(prefix="/research/saved", tags=["saved-research"])


class SaveResearchIn(BaseModel):
    #: The chat answer to keep.
    message_id: uuid.UUID
    view: dict[str, Any] | None = None


class ReviseIn(BaseModel):
    #: A later chat answer, saved as this item's revision.
    message_id: uuid.UUID
    view: dict[str, Any] | None = None


class SavedResearchOut(BaseModel):
    id: uuid.UUID
    conversation_id: uuid.UUID
    message_id: uuid.UUID
    question: str | None
    answered_at: dt.datetime
    version: int
    revision_of_id: uuid.UUID | None
    #: A later answer saved as a revision of this one - offered, never
    #: shown in place of the saved one.
    newer_revision_id: uuid.UUID | None
    #: A material correction has reached the saved answer since.
    corrected: bool
    created_at: dt.datetime
    updated_at: dt.datetime


class SavedResearchDetailOut(SavedResearchOut):
    #: The saved answer exactly as stored, or the withheld text while a
    #: source behind it no longer allows display.
    answer: str
    displayable: bool
    view: store.ViewState
    correction: CorrectionNoticeOut | None


def _summary_out(s: store.SavedResearchSummary) -> SavedResearchOut:
    return SavedResearchOut(**s.__dict__)


def _etag(version: int) -> str:
    return f'"{version}"'


def _version(if_match: str | None) -> int:
    """The version an If-Match quotes. Required: a change made without
    saying which version it saw cannot be checked for staleness."""
    if if_match is None:
        raise TalvrinAPIError(
            code=ErrorCode.PRECONDITION_FAILED,
            message='If-Match is required: send the ETag of the version you saw, e.g. "1".',
        )
    try:
        return int(if_match.strip().removeprefix("W/").strip('"'))
    except ValueError:
        raise TalvrinAPIError(
            code=ErrorCode.PRECONDITION_FAILED, message="If-Match is not a version ETag."
        ) from None


def _not_found() -> TalvrinAPIError:
    return TalvrinAPIError(code=ErrorCode.NOT_FOUND, message="Not found.")


def _stale(exc: store.VersionConflict) -> TalvrinAPIError:
    return TalvrinAPIError(
        code=ErrorCode.PRECONDITION_FAILED,
        message="This saved research has changed since you opened it. Reopen it and try again.",
        details={"current_version": exc.current_version},
    )


def _view(raw: dict[str, Any] | None) -> store.ViewState:
    try:
        return store.parse_view(raw)
    except store.InvalidView as exc:
        raise TalvrinAPIError(code=ErrorCode.VALIDATION_ERROR, message=str(exc)) from None


def _undecryptable() -> TalvrinAPIError:
    return TalvrinAPIError(
        code=ErrorCode.DATA_UNAVAILABLE, message="This content could not be decrypted."
    )


async def _detail(
    db: SessionDep, item_id: uuid.UUID, dek: bytes, response: Response
) -> SavedResearchDetailOut:
    try:
        detail = await store.get_research(db, item_id=item_id, dek=dek)
    except store.NotFound:
        raise _not_found() from None
    except crypto.DecryptionFailed:
        raise _undecryptable() from None
    return await _detail_out(db, detail, response)


async def _detail_out(
    db: SessionDep, detail: store.SavedResearchDetail, response: Response
) -> SavedResearchDetailOut:
    notice = None
    if detail.reassessment_correction_id is not None:
        notice = (
            await correction_notice.correction_notices(
                db,
                corrections={detail.summary.message_id: detail.reassessment_correction_id},
            )
        ).get(detail.summary.message_id)
    response.headers["ETag"] = _etag(detail.summary.version)
    return SavedResearchDetailOut(
        **detail.summary.__dict__,
        answer=detail.answer,
        displayable=detail.displayable,
        view=detail.view,
        correction=(
            CorrectionNoticeOut(
                correction_id=notice.correction_id,
                corrected_at=notice.corrected_at,
                label=notice.label,
                old_value=notice.old_value,
                new_value=notice.new_value,
                explanation=notice.explanation,
                recalculations=[
                    RecalculationOut(label=r.label, status=r.status)
                    for r in notice.recalculations
                ],
            )
            if notice is not None
            else None
        ),
    )


@router.get("", response_model=list[SavedResearchOut])
async def list_saved(db: SessionDep, identity: IdentityDep, dek: DekDep) -> list[SavedResearchOut]:
    try:
        items = await store.list_research(db, dek=dek)
    except crypto.DecryptionFailed:
        raise TalvrinAPIError(
            code=ErrorCode.DATA_UNAVAILABLE, message="This content could not be decrypted."
        ) from None
    # Read first, commit second: the RLS context is transaction-local.
    await db.commit()
    return [_summary_out(i) for i in items]


@router.post("", status_code=status.HTTP_201_CREATED, response_model=SavedResearchDetailOut)
async def save(
    body: SaveResearchIn,
    db: SessionDep,
    identity: IdentityDep,
    dek: DekDep,
    response: Response,
) -> SavedResearchDetailOut:
    try:
        item_id = await store.save_research(
            db,
            account_id=identity.account_id,
            principal_id=identity.principal_id,
            message_id=body.message_id,
            view=_view(body.view),
            dek=dek,
        )
    except store.NotFound:
        raise _not_found() from None
    except store.InvalidView as exc:
        raise TalvrinAPIError(code=ErrorCode.VALIDATION_ERROR, message=str(exc)) from None
    out = await _detail(db, item_id, dek, response)
    await db.commit()
    return out


@router.get("/{item_id}", response_model=SavedResearchDetailOut)
async def reopen(
    item_id: uuid.UUID, db: SessionDep, identity: IdentityDep, dek: DekDep, response: Response
) -> SavedResearchDetailOut:
    out = await _detail(db, item_id, dek, response)
    await db.commit()
    return out


@router.put("/{item_id}/view", response_model=SavedResearchDetailOut)
async def change_view(
    item_id: uuid.UUID,
    view: dict[str, Any],
    db: SessionDep,
    identity: IdentityDep,
    dek: DekDep,
    response: Response,
    if_match: Annotated[str | None, Header(alias="If-Match")] = None,
) -> SavedResearchDetailOut:
    expected = _version(if_match)
    try:
        await store.update_view(
            db, item_id=item_id, expected_version=expected, view=_view(view), dek=dek
        )
    except store.NotFound:
        raise _not_found() from None
    except store.InvalidView as exc:
        raise TalvrinAPIError(code=ErrorCode.VALIDATION_ERROR, message=str(exc)) from None
    except store.VersionConflict as exc:
        raise _stale(exc) from None
    out = await _detail(db, item_id, dek, response)
    await db.commit()
    return out


@router.post(
    "/{item_id}/revisions",
    status_code=status.HTTP_201_CREATED,
    response_model=SavedResearchDetailOut,
)
async def revise(
    item_id: uuid.UUID,
    body: ReviseIn,
    db: SessionDep,
    identity: IdentityDep,
    dek: DekDep,
    response: Response,
    if_match: Annotated[str | None, Header(alias="If-Match")] = None,
) -> SavedResearchDetailOut:
    expected = _version(if_match)
    try:
        revision_id = await store.save_research(
            db,
            account_id=identity.account_id,
            principal_id=identity.principal_id,
            message_id=body.message_id,
            view=_view(body.view),
            dek=dek,
            revision_of=(item_id, expected),
        )
    except store.NotFound:
        raise _not_found() from None
    except store.InvalidView as exc:
        raise TalvrinAPIError(code=ErrorCode.VALIDATION_ERROR, message=str(exc)) from None
    except store.VersionConflict as exc:
        raise _stale(exc) from None
    except store.InvalidRevision:
        raise TalvrinAPIError(
            code=ErrorCode.CONFLICT,
            message="A revision must be a later answer than the saved one.",
        ) from None
    out = await _detail(db, revision_id, dek, response)
    await db.commit()
    return out


@router.delete("/{item_id}", status_code=status.HTTP_204_NO_CONTENT, response_model=None)
async def remove(item_id: uuid.UUID, db: SessionDep, identity: IdentityDep) -> None:
    if not await store.delete_research(db, item_id=item_id):
        raise _not_found()
    await db.commit()


class SavedResearchExportOut(SavedResearchDetailOut):
    #: The evidence bundle behind the answer; None if it cites none.
    evidence_bundle_id: uuid.UUID | None
    #: When this export was authorized (UTC). The export is the saved item
    #: at `version`, exactly, as of this moment.
    exported_at: dt.datetime


@router.get("/{item_id}/export", response_model=SavedResearchExportOut)
async def export(
    item_id: uuid.UUID,
    db: SessionDep,
    identity: IdentityDep,
    dek: DekDep,
    response: Response,
    if_match: Annotated[str | None, Header(alias="If-Match")] = None,
) -> SavedResearchExportOut:
    """Everything an export of one saved item prints, bound to the version
    the user is looking at (V38). If-Match names that version: if the item
    changed since (a new view, a revision saved), 412 with the current
    version and nothing exported - the user reopens and exports again, so
    an export never mixes one version's table with another's citations.
    Rights to display and export are rechecked now; if a source no longer
    allows either, 403 and none of the answer is sent. Sent with no-store so
    no browser or proxy keeps a copy to hand out later."""
    expected = _version(if_match)
    response.headers["Cache-Control"] = "no-store"
    try:
        # Counted against the plan's monthly dossier exports; the success
        # audit event below, in the same transaction, is what the count reads.
        await commercial_service.enforce_dossier_export_quota(db, identity.account_id)
    except commercial_service.QuotaExceededError as exc:
        await db.commit()
        raise TalvrinAPIError(code=ErrorCode.RIGHTS_RESTRICTED, message=str(exc)) from exc
    try:
        snapshot = await store.export_research(
            db, item_id=item_id, expected_version=expected, dek=dek
        )
    except store.NotFound:
        raise _not_found() from None
    except crypto.DecryptionFailed:
        raise _undecryptable() from None
    except store.VersionConflict as exc:
        raise TalvrinAPIError(
            code=ErrorCode.PRECONDITION_FAILED,
            message=(
                "This saved research changed while you were exporting it, so nothing was "
                "exported. Reopen it and export again."
            ),
            details={"current_version": exc.current_version},
        ) from None
    except store.ExportNotPermitted:
        await audit_service.record_event(
            db,
            event_type="research.saved_export_denied",
            actor_principal_id=identity.principal_id,
            subject_type="saved_research",
            subject_id=str(item_id),
            payload={"version": expected, "reason": "rights"},
        )
        await db.commit()
        raise TalvrinAPIError(
            code=ErrorCode.RIGHTS_RESTRICTED,
            message=(
                "This answer cites a source whose licence does not allow its data to be "
                "exported from Talvrin, so nothing was exported."
            ),
        ) from None
    detail = await _detail_out(db, snapshot.detail, response)
    await audit_service.record_event(
        db,
        event_type="research.saved_exported",
        actor_principal_id=identity.principal_id,
        subject_type="saved_research",
        subject_id=str(item_id),
        payload={"version": snapshot.detail.summary.version},
    )
    await db.commit()
    return SavedResearchExportOut(
        **detail.model_dump(),
        evidence_bundle_id=snapshot.evidence_bundle_id,
        exported_at=snapshot.exported_at,
    )
