"""Saved hypotheses (plan item 2.4): save one from a chat answer, list them
with how each stands now, and remove one. Saving happens only on this
explicit request (research/saved_hypotheses.py)."""

import datetime as dt
import uuid

from fastapi import APIRouter, status
from pydantic import BaseModel

from app.core.errors import ErrorCode, TalvrinAPIError
from app.modules.api.v1.deps import IdentityDep, SessionDep
from app.modules.research import saved_hypotheses

router = APIRouter(prefix="/hypotheses", tags=["hypotheses"])


class SaveHypothesisIn(BaseModel):
    #: The chat answer that showed the hypothesis test.
    message_id: uuid.UUID


class SavedHypothesisOut(BaseModel):
    id: uuid.UUID
    proposition: str
    message_id: uuid.UUID | None
    series_label: str | None
    start: str
    end: str
    #: SUPPORTED, CONTRADICTED, INCONCLUSIVE - or NOT_DISPLAYABLE while a
    #: source behind it does not allow display.
    saved_outcome: str
    current_outcome: str
    #: When a re-test first found different evidence; None while unchanged.
    evidence_changed_at: dt.datetime | None
    last_checked_at: dt.datetime | None
    created_at: dt.datetime


def _out(view: saved_hypotheses.SavedHypothesisView) -> SavedHypothesisOut:
    return SavedHypothesisOut(**view.__dict__)


@router.get("", response_model=list[SavedHypothesisOut])
async def list_hypotheses(db: SessionDep, identity: IdentityDep) -> list[SavedHypothesisOut]:
    views = await saved_hypotheses.list_saved_hypotheses(db, account_id=identity.account_id)
    return [_out(v) for v in views]


@router.post("", status_code=status.HTTP_201_CREATED, response_model=SavedHypothesisOut)
async def save_hypothesis(
    body: SaveHypothesisIn, db: SessionDep, identity: IdentityDep
) -> SavedHypothesisOut:
    try:
        view = await saved_hypotheses.save_hypothesis(
            db,
            account_id=identity.account_id,
            principal_id=identity.principal_id,
            message_id=body.message_id,
        )
    except saved_hypotheses.NotAHypothesis:
        raise TalvrinAPIError(
            code=ErrorCode.NOT_FOUND, message="No hypothesis test found for that answer."
        ) from None
    out = _out(view)
    # Read first, commit second: the RLS context is transaction-local.
    await db.commit()
    return out


@router.delete("/{saved_hypothesis_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_hypothesis(
    saved_hypothesis_id: uuid.UUID, db: SessionDep, identity: IdentityDep
) -> None:
    removed = await saved_hypotheses.delete_saved_hypothesis(
        db, account_id=identity.account_id, saved_hypothesis_id=saved_hypothesis_id
    )
    if not removed:
        raise TalvrinAPIError(code=ErrorCode.NOT_FOUND, message="Not found.")
    await db.commit()
