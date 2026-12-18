"""The approved operators a plan step may use (TAL-GAP-002 §4).

Only operators registered in REGISTRY can appear in a compiled plan. Each
one calls deterministic platform services only: none can write accepted
facts or calculation results, none calls a model provider, and none takes
a source, tenant or permission from its inputs. The account and principal
always come from the run itself (the executor's OperatorContext), never
from step inputs, so a question or a document cannot widen what a step can
see (INT-05.3).

This first set is deliberately small:

retrieve_evidence v1   answers one part of the question through the same
                       deterministic evidence routes as the chat
                       (evidence_service.assemble_research_answer), PDP
                       check included. Its evidence bundle is kept with the
                       step's output, so rights can be rechecked later.
validate_publication v1 checks each part before anything is published:
                       sources still allow display, and an answer that
                       claims data cites it. Deterministic, no model.

The spec's other operators (resolve_subject, compare_series,
calculate_metric, evaluate_hypothesis, run_scenario, ...) are added with
the plan items that need them (2.2 onwards).
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.evidence import service as evidence_service
from app.modules.evidence.models import EvidenceBundle
from app.modules.research.runs.plan import OperatorSpec

RETRIEVE_EVIDENCE = "retrieve_evidence"
VALIDATE_PUBLICATION = "validate_publication"

# Per-part outcomes from validation.
PART_ANSWERED = "ANSWERED"  # evidence-backed, cited, still displayable
PART_NO_EVIDENCE = "NO_EVIDENCE"  # a reply that cites no data: a no-data message, a refusal
PART_WITHHELD = "WITHHELD"  # a source no longer allows display
PART_UNCITED = "UNCITED"  # claimed data without a citation: not published


class TransientOperatorError(Exception):
    """Worth retrying: a timeout, a dropped connection, a busy database."""


class OperatorFailed(Exception):
    def __init__(self, reason_code: str) -> None:
        super().__init__(reason_code)
        self.reason_code = reason_code


@dataclass(frozen=True)
class OperatorContext:
    session: AsyncSession
    account_id: uuid.UUID
    principal_id: uuid.UUID
    http: httpx.AsyncClient | None
    now: dt.datetime


OperatorFn = Callable[
    [OperatorContext, Mapping[str, str], Mapping[str, dict[str, Any]]],
    Awaitable[dict[str, Any]],
]


async def _retrieve_evidence(
    ctx: OperatorContext, inputs: Mapping[str, str], upstream: Mapping[str, dict[str, Any]]
) -> dict[str, Any]:
    answer = await evidence_service.assemble_research_answer(
        ctx.session,
        query_text=inputs["question"],
        principal_id=ctx.principal_id,
        account_id=ctx.account_id,
        http=ctx.http,
    )
    text = answer.text
    # The same closing lines a chat answer gets (api/v1/research.py), so a
    # part never hides what it left out or a dispute between its sources.
    if answer.unanswered:
        text = f"{text.rstrip()}\n\n**Not answered here:** {' '.join(answer.unanswered)}"
    if answer.evidence_bundle_id is not None:
        bundle = await ctx.session.get(EvidenceBundle, answer.evidence_bundle_id)
        if bundle is not None:
            bundle.status = "READY"
        notices = await evidence_service.source_conflict_notices(
            ctx.session, bundle_id=answer.evidence_bundle_id
        )
        if notices:
            text = f"{text.rstrip()}\n\n**Sources disagree:** {' '.join(notices)}"
    return {
        "text": text,
        "facts": (
            {"title": answer.facts.title, "rows": [list(r) for r in answer.facts.rows]}
            if answer.facts is not None
            else None
        ),
        "citations": [
            {"label": c.label, "meta": c.meta, "pill": c.pill, "kind": c.kind, "url": c.url}
            for c in answer.citations
        ],
        "note": answer.note,
        "unanswered": list(answer.unanswered),
        "allowed_output_type": answer.allowed_output_type.value,
        "evidence_bundle_id": (
            str(answer.evidence_bundle_id) if answer.evidence_bundle_id is not None else None
        ),
    }


async def check_parts(
    session: AsyncSession, parts: Mapping[str, dict[str, Any]]
) -> dict[str, str]:
    """The publication check for each retrieve_evidence output, by step key.
    Rechecks display rights now, not when the part was retrieved. Used by
    the validate_publication step and again by the executor at publication
    and by the API on every read (V26)."""
    bundle_ids = {
        key: uuid.UUID(out["evidence_bundle_id"])
        for key, out in parts.items()
        if out.get("evidence_bundle_id")
    }
    permitted = await evidence_service.bundles_permitting(
        session, bundle_ids=list(bundle_ids.values()), action="display"
    )
    outcome: dict[str, str] = {}
    for key, out in parts.items():
        bundle_id = bundle_ids.get(key)
        if bundle_id is None:
            outcome[key] = PART_NO_EVIDENCE
        elif not permitted.get(bundle_id, False):
            outcome[key] = PART_WITHHELD
        elif not out.get("citations"):
            outcome[key] = PART_UNCITED
        else:
            outcome[key] = PART_ANSWERED
    return outcome


async def _validate_publication(
    ctx: OperatorContext, inputs: Mapping[str, str], upstream: Mapping[str, dict[str, Any]]
) -> dict[str, Any]:
    return {"parts": await check_parts(ctx.session, upstream)}


@dataclass(frozen=True)
class Operator:
    spec: OperatorSpec
    run: OperatorFn


_OPERATORS = (
    Operator(
        OperatorSpec(RETRIEVE_EVIDENCE, 1, required_inputs=frozenset({"question"})),
        _retrieve_evidence,
    ),
    Operator(
        OperatorSpec(VALIDATE_PUBLICATION, 1, required_inputs=frozenset()),
        _validate_publication,
    ),
)

OPERATORS: dict[tuple[str, int], Operator] = {
    (op.spec.operator_id, op.spec.version): op for op in _OPERATORS
}
REGISTRY: dict[tuple[str, int], OperatorSpec] = {key: op.spec for key, op in OPERATORS.items()}


__all__ = [
    "OPERATORS",
    "PART_ANSWERED",
    "PART_NO_EVIDENCE",
    "PART_UNCITED",
    "PART_WITHHELD",
    "REGISTRY",
    "RETRIEVE_EVIDENCE",
    "VALIDATE_PUBLICATION",
    "Operator",
    "OperatorContext",
    "OperatorFailed",
    "TransientOperatorError",
    "check_parts",
]
