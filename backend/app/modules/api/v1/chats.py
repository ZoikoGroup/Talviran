"""Conversation, project and sharing endpoints (API-001 shape).

Nothing here takes an account from the caller. The account comes from the
session via `current_identity`, and row-level security enforces it underneath,
so a handler cannot be tricked into operating on someone else's rows by a
crafted body.

Failures to find a row are reported as 404 whether the row is absent or simply
belongs to another account — see `service.NotFound`.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import uuid

from fastapi import APIRouter, status
from pydantic import BaseModel, Field

from app.core.errors import ErrorCode, TalvrinAPIError
from app.modules.api.v1.deps import DekDep, IdentityDep, SessionDep, WrapperDep
from app.modules.evidence import correction_notice
from app.modules.evidence import service as evidence_service
from app.modules.research import crypto, service

router = APIRouter(tags=["research"])

#: Model identifiers the UI offers. Validated here so an unknown value cannot
#: be persisted and then surprise a later reader.
ALLOWED_MODELS = frozenset({"talvrin-go", "talvrin-pro"})


def _not_found() -> TalvrinAPIError:
    """Deliberately says nothing about why.

    Absent and not-yours must be indistinguishable, or the endpoint becomes
    a way to test whether an identifier exists in another account.
    """
    return TalvrinAPIError(code=ErrorCode.NOT_FOUND, message="Not found.")


def _too_long(exc: service.ContentTooLong) -> TalvrinAPIError:
    return TalvrinAPIError(code=ErrorCode.VALIDATION_ERROR, message=str(exc))


def _unreadable() -> TalvrinAPIError:
    """Stored content did not decrypt.

    The expected cause is SEC-001 §15.2 cryptographic erasure: the
    account's wrapped data key was destroyed, so its ciphertext is gone for
    good. Reported distinctly from a generic 500 because it is a known,
    explainable state rather than a crash — though it is not in fact
    retryable, which the shared DATA_UNAVAILABLE code implies.
    """
    return TalvrinAPIError(
        code=ErrorCode.DATA_UNAVAILABLE,
        message="This content could not be decrypted.",
    )


# ------------------------------------------------------------------ schemas


class ProjectIn(BaseModel):
    name: str = Field(min_length=1, max_length=service.MAX_TITLE_LENGTH)


class ProjectOut(BaseModel):
    id: uuid.UUID
    name: str
    created_at: dt.datetime


class ConversationIn(BaseModel):
    model: str = "talvrin-go"
    title: str | None = Field(default=None, max_length=service.MAX_TITLE_LENGTH)
    project_id: uuid.UUID | None = None


class ConversationPatch(BaseModel):
    title: str | None = Field(default=None, max_length=service.MAX_TITLE_LENGTH)
    model: str | None = None
    #: Present-and-null means "remove from its project", so the field is
    #: distinguished from absent by `model_fields_set`.
    project_id: uuid.UUID | None = None


class ConversationOut(BaseModel):
    id: uuid.UUID
    title: str | None
    model: str
    project_id: uuid.UUID | None
    created_at: dt.datetime
    last_message_at: dt.datetime
    #: Plan item 2.3: answers here a material correction has reached since
    #: they were given; the sidebar marks the chat and totals its project.
    corrected_answers: int = 0


class MessageIn(BaseModel):
    """A message from the person typing.

    There is deliberately no `role` field. A client that could post an
    ASSISTANT message could fabricate something Talvrin never said — and then
    share the link, where it would read as the platform's own output. For a
    product whose whole claim is sourced research and no recommendations, that
    is the forgery worth designing out rather than policing later. Assistant
    and system turns are written by the server, through the service layer.
    """

    content: str = Field(min_length=1, max_length=service.MAX_MESSAGE_LENGTH)


class RecalculationOut(BaseModel):
    label: str
    #: RECALCULATED, UNCHANGED, PENDING, NEEDS_REVIEW or REVIEWED.
    status: str


class CorrectionNoticeOut(BaseModel):
    """Plan item 2.3: shown beside a saved answer a material correction
    reached. The answer itself is never rewritten."""

    correction_id: uuid.UUID
    corrected_at: dt.datetime
    label: str
    #: All three None when a source behind the corrected fact does not
    #: allow display.
    old_value: str | None
    new_value: str | None
    explanation: str | None
    recalculations: list[RecalculationOut]


class MessageOut(BaseModel):
    id: uuid.UUID
    seq: int
    role: str
    content: str
    created_at: dt.datetime
    #: UAT gap-analysis G12 - non-null means a fact this message's evidence
    #: cited has since been materially corrected; see
    #: GET /research/{message_id}/evidence for what changed.
    reassessment_correction_id: uuid.UUID | None = None
    correction: CorrectionNoticeOut | None = None


class ConversationDetailOut(ConversationOut):
    messages: list[MessageOut]


class ShareIn(BaseModel):
    expires_at: dt.datetime | None = None


class ShareOut(BaseModel):
    id: uuid.UUID
    #: Returned exactly once, at creation. Not recoverable afterwards.
    token: str
    shared_up_to_seq: int
    expires_at: dt.datetime | None
    #: Answers the link will not show, because a source they cite does not
    #: allow redistribution (rechecked again every time the link is opened).
    withheld_answers: int = 0


class ShareSummaryOut(BaseModel):
    id: uuid.UUID
    created_at: dt.datetime
    expires_at: dt.datetime | None


WITHHELD_FROM_SHARE = (
    "This answer is not shown in a shared link: a source it cites does not "
    "allow its data to be shared outside the owner's Talvrin account."
)


class SharedViewOut(BaseModel):
    """What a link holder sees. Carries no owner identity by design."""

    conversation_id: uuid.UUID
    title: str | None
    model: str
    created_at: dt.datetime
    messages: list[MessageOut]


def _project_out(p: service.Project) -> ProjectOut:
    return ProjectOut(id=p.id, name=p.name, created_at=p.created_at)


def _conversation_out(c: service.Conversation) -> ConversationOut:
    return ConversationOut(
        id=c.id,
        title=c.title,
        model=c.model,
        project_id=c.project_id,
        created_at=c.created_at,
        last_message_at=c.last_message_at,
        corrected_answers=c.corrected_answers,
    )


def _message_out(
    m: service.Message, notice: correction_notice.CorrectionNotice | None = None
) -> MessageOut:
    return MessageOut(
        id=m.id,
        seq=m.seq,
        role=m.role,
        content=m.content,
        created_at=m.created_at,
        reassessment_correction_id=m.reassessment_correction_id,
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


# ----------------------------------------------------------------- projects


@router.get("/projects")
async def list_projects(
    db: SessionDep, identity: IdentityDep, dek: DekDep
) -> list[ProjectOut]:
    # Read first, commit second. The RLS context is transaction-local, so
    # committing beforehand drops it and every row is then filtered out —
    # which reads as "no projects" rather than as an error.
    try:
        projects = await service.list_projects(db, dek=dek)
    except crypto.DecryptionFailed as exc:
        raise _unreadable() from exc
    await db.commit()
    return [_project_out(p) for p in projects]


@router.post("/projects", status_code=status.HTTP_201_CREATED)
async def create_project(
    body: ProjectIn, db: SessionDep, identity: IdentityDep, dek: DekDep
) -> ProjectOut:
    try:
        project = await service.create_project(
            db,
            account_id=identity.account_id,
            principal_id=identity.principal_id,
            name=body.name,
            dek=dek,
        )
    except service.ContentTooLong as exc:
        raise _too_long(exc) from exc
    await db.commit()
    return _project_out(project)


@router.patch(
    "/projects/{project_id}", status_code=status.HTTP_204_NO_CONTENT, response_model=None
)
async def rename_project(
    project_id: uuid.UUID,
    body: ProjectIn,
    db: SessionDep,
    identity: IdentityDep,
    dek: DekDep,
) -> None:
    try:
        await service.rename_project(
            db, project_id=project_id, name=body.name, dek=dek
        )
    except service.NotFound as exc:
        raise _not_found() from exc
    except service.ContentTooLong as exc:
        raise _too_long(exc) from exc
    await db.commit()


@router.delete(
    "/projects/{project_id}", status_code=status.HTTP_204_NO_CONTENT, response_model=None
)
async def delete_project(
    project_id: uuid.UUID, db: SessionDep, identity: IdentityDep
) -> None:
    try:
        await service.delete_project(db, project_id=project_id)
    except service.NotFound as exc:
        raise _not_found() from exc
    await db.commit()


# ------------------------------------------------------------------- chats


@router.get("/chats")
async def list_chats(
    db: SessionDep, identity: IdentityDep, dek: DekDep
) -> list[ConversationOut]:
    try:
        conversations = await service.list_conversations(db, dek=dek)
    except crypto.DecryptionFailed as exc:
        raise _unreadable() from exc
    await db.commit()
    return [_conversation_out(c) for c in conversations]


@router.post("/chats", status_code=status.HTTP_201_CREATED)
async def create_chat(
    body: ConversationIn, db: SessionDep, identity: IdentityDep, dek: DekDep
) -> ConversationOut:
    if body.model not in ALLOWED_MODELS:
        raise TalvrinAPIError(
            code=ErrorCode.VALIDATION_ERROR,
            message=f"Unknown model {body.model!r}.",
        )
    try:
        conversation = await service.create_conversation(
            db,
            account_id=identity.account_id,
            principal_id=identity.principal_id,
            model=body.model,
            title=body.title,
            project_id=body.project_id,
            dek=dek,
        )
    except service.NotFound as exc:
        raise _not_found() from exc
    except service.ContentTooLong as exc:
        raise _too_long(exc) from exc
    await db.commit()
    return _conversation_out(conversation)


@router.get("/chats/{chat_id}")
async def get_chat(
    chat_id: uuid.UUID, db: SessionDep, identity: IdentityDep, dek: DekDep
) -> ConversationDetailOut:
    try:
        conversation = await service.get_conversation(
            db, conversation_id=chat_id, dek=dek
        )
        messages = await service.list_messages(
            db, conversation_id=chat_id, dek=dek
        )
    except service.NotFound as exc:
        raise _not_found() from exc
    except crypto.DecryptionFailed as exc:
        raise _unreadable() from exc
    # V26 (item 1.11): a stored answer is shown again only while its
    # sources still allow display - the same recheck a share link makes.
    displayable = await evidence_service.messages_permitting(
        db,
        message_ids=[m.id for m in messages if m.role == service.ROLE_ASSISTANT],
        action="display",
    )
    # Plan item 2.3: a notice beside each shown answer a material
    # correction reached (none for a withheld one - it shows nothing).
    notices = await correction_notice.correction_notices(
        db,
        corrections={
            m.id: m.reassessment_correction_id
            for m in messages
            if m.reassessment_correction_id is not None and displayable.get(m.id, True)
        },
    )
    await db.commit()
    return ConversationDetailOut(
        **_conversation_out(conversation).model_dump(),
        messages=[
            _message_out(
                (
                    m
                    if displayable.get(m.id, True)
                    else dataclasses.replace(m, content=evidence_service.WITHHELD_FROM_DISPLAY)
                ),
                notices.get(m.id),
            )
            for m in messages
        ],
    )


@router.patch(
    "/chats/{chat_id}", status_code=status.HTTP_204_NO_CONTENT, response_model=None
)
async def patch_chat(
    chat_id: uuid.UUID,
    body: ConversationPatch,
    db: SessionDep,
    identity: IdentityDep,
    dek: DekDep,
) -> None:
    fields = body.model_fields_set
    try:
        if "title" in fields and body.title is not None:
            await service.rename_conversation(
                db, conversation_id=chat_id, title=body.title, dek=dek
            )
        if "model" in fields and body.model is not None:
            if body.model not in ALLOWED_MODELS:
                raise TalvrinAPIError(
                    code=ErrorCode.VALIDATION_ERROR,
                    message=f"Unknown model {body.model!r}.",
                )
            await service.set_conversation_model(
                db, conversation_id=chat_id, model=body.model
            )
        if "project_id" in fields:
            await service.move_conversation(
                db, conversation_id=chat_id, project_id=body.project_id
            )
    except service.NotFound as exc:
        raise _not_found() from exc
    except service.ContentTooLong as exc:
        raise _too_long(exc) from exc
    await db.commit()


@router.delete(
    "/chats/{chat_id}", status_code=status.HTTP_204_NO_CONTENT, response_model=None
)
async def delete_chat(
    chat_id: uuid.UUID, db: SessionDep, identity: IdentityDep
) -> None:
    try:
        await service.delete_conversation(db, conversation_id=chat_id)
    except service.NotFound as exc:
        raise _not_found() from exc
    await db.commit()


@router.post("/chats/{chat_id}/messages", status_code=status.HTTP_201_CREATED)
async def append_message(
    chat_id: uuid.UUID,
    body: MessageIn,
    db: SessionDep,
    identity: IdentityDep,
    dek: DekDep,
) -> MessageOut:
    try:
        message = await service.append_message(
            db,
            account_id=identity.account_id,
            conversation_id=chat_id,
            role=service.ROLE_USER,
            content=body.content,
            dek=dek,
        )
    except service.NotFound as exc:
        raise _not_found() from exc
    except service.ContentTooLong as exc:
        raise _too_long(exc) from exc
    except service.ResearchError as exc:
        raise TalvrinAPIError(
            code=ErrorCode.VALIDATION_ERROR, message=str(exc)
        ) from exc
    await db.commit()
    return _message_out(message)


# ------------------------------------------------------------------ shares


@router.post("/chats/{chat_id}/share", status_code=status.HTTP_201_CREATED)
async def create_share(
    chat_id: uuid.UUID,
    body: ShareIn,
    db: SessionDep,
    identity: IdentityDep,
) -> ShareOut:
    try:
        share = await service.create_share(
            db,
            account_id=identity.account_id,
            principal_id=identity.principal_id,
            conversation_id=chat_id,
            expires_at=body.expires_at,
        )
    except service.NotFound as exc:
        raise _not_found() from exc
    answer_ids = await service.assistant_message_ids(
        db, conversation_id=chat_id, up_to_seq=share.shared_up_to_seq
    )
    permitted = await evidence_service.messages_permitting(
        db, message_ids=answer_ids, action="redistribute"
    )
    await db.commit()
    return ShareOut(
        id=share.id,
        token=share.token,
        shared_up_to_seq=share.shared_up_to_seq,
        expires_at=share.expires_at,
        withheld_answers=sum(1 for allowed in permitted.values() if not allowed),
    )


@router.get("/chats/{chat_id}/shares")
async def list_shares(
    chat_id: uuid.UUID, db: SessionDep, identity: IdentityDep
) -> list[ShareSummaryOut]:
    try:
        rows = await service.list_shares(db, conversation_id=chat_id)
    except service.NotFound as exc:
        raise _not_found() from exc
    await db.commit()
    return [
        ShareSummaryOut(id=i, created_at=created, expires_at=expires)
        for i, created, expires in rows
    ]


@router.delete(
    "/shares/{share_id}", status_code=status.HTTP_204_NO_CONTENT, response_model=None
)
async def revoke_share(
    share_id: uuid.UUID, db: SessionDep, identity: IdentityDep
) -> None:
    try:
        await service.revoke_share(db, share_id=share_id)
    except service.NotFound as exc:
        raise _not_found() from exc
    await db.commit()


@router.get("/shared/{token}")
async def read_shared(
    token: str, db: SessionDep, wrapper: WrapperDep
) -> SharedViewOut:
    """Public. Deliberately takes no identity: the token is the whole
    authorisation, and signing in must not change what a link shows.

    Source rights are rechecked on every open, not just when the link was
    made: an answer citing a source that does not (or no longer) allows
    redistribution is replaced by a notice (G13, item 1.8)."""
    try:
        view = await service.resolve_share(db, token=token, wrapper=wrapper)
    except crypto.DecryptionFailed as exc:
        raise _unreadable() from exc
    if view is None:
        await db.commit()
        raise TalvrinAPIError(
            code=ErrorCode.NOT_FOUND,
            message="This link is no longer available.",
        )
    permitted = await evidence_service.messages_permitting(
        db,
        message_ids=[m.id for m in view.messages if m.role == service.ROLE_ASSISTANT],
        action="redistribute",
    )
    await db.commit()
    messages = [
        m
        if permitted.get(m.id, True)
        else dataclasses.replace(m, content=WITHHELD_FROM_SHARE)
        for m in view.messages
    ]
    return SharedViewOut(
        conversation_id=view.conversation_id,
        title=view.title,
        model=view.model,
        created_at=view.created_at,
        messages=[_message_out(m) for m in messages],
    )
