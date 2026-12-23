"""Writes a finished research run into its conversation (plan item 2.1).

A run's answer has to read the same in the chat while it is live and after
the chat is reopened, so the run is stored as ordinary messages: the
question as the user's message, then one assistant message per part. An
answered part keeps its facts, citations and evidence bundle (linked to its
message), so the Evidence panel and the export check work on it exactly as
on any other answer. A part that was not shown says why, in its own message.

Written in the same transaction that publishes the run (executor._finalize),
so the messages exist if and only if the run reached PUBLISHED, PARTIAL or
FAILED. A canceled run writes nothing, like a canceled research job.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.evidence import service as evidence_service
from app.modules.research import service as research_service
from app.modules.research.runs.operators import PART_ANSWERED, PART_NO_EVIDENCE

logger = logging.getLogger(__name__)


def part_heading(index: int, total: int, question: str) -> str:
    """"**Part 2 of 3:** <question>", or nothing for a one-part run."""
    if total <= 1:
        return ""
    return f"**Part {index} of {total}:** {question}\n\n"


async def write_transcript(
    session: AsyncSession,
    *,
    account_id: uuid.UUID,
    conversation_id: uuid.UUID,
    question: str,
    parts: list[dict[str, Any]],
    limitation_text: dict[str, str],
    dek: bytes,
) -> None:
    """Appends the messages and sets each part's "message_id". A conversation
    deleted while the run was in flight is skipped (logged): the run itself
    must still finish."""
    try:
        await research_service.append_message(
            session,
            account_id=account_id,
            conversation_id=conversation_id,
            role=research_service.ROLE_USER,
            content=question,
            dek=dek,
        )
    except research_service.NotFound:
        logger.info("research run's conversation %s is gone; no transcript", conversation_id)
        return

    total = len(parts)
    for index, part in enumerate(parts, start=1):
        heading = part_heading(index, total, part["question"])
        answer = part.get("answer")
        if part["outcome"] in (PART_ANSWERED, PART_NO_EVIDENCE) and answer is not None:
            content = research_service.answer_message_content(
                text=heading + answer["text"],
                facts=answer.get("facts"),
                citations=answer.get("citations") or [],
                note=answer.get("note"),
            )
        else:
            content = heading + limitation_text[part["step"]]
        message = await research_service.append_message(
            session,
            account_id=account_id,
            conversation_id=conversation_id,
            role=research_service.ROLE_ASSISTANT,
            content=content,
            dek=dek,
        )
        part["message_id"] = str(message.id)
        bundle_id = answer.get("evidence_bundle_id") if answer is not None else None
        if bundle_id:
            await evidence_service.link_bundle_to_message(
                session, bundle_id=uuid.UUID(bundle_id), message_id=message.id
            )


__all__ = ["part_heading", "write_transcript"]
