"""The approved operators a plan step may use (TAL-GAP-002 §4).

Only operators registered in REGISTRY can appear in a compiled plan. Each
one calls deterministic platform services only: none can write accepted
facts or calculation results, none calls a model provider, and none takes
a source, tenant or permission from its inputs. The account and principal
always come from the run itself (the executor's OperatorContext), never
from step inputs, so a question or a document cannot widen what a step can
see (INT-05.3).

The registered set:

retrieve_evidence v1    answers one part of the question through the same
                        deterministic evidence routes as the chat
                        (evidence_service.assemble_research_answer), PDP
                        check included. Its evidence bundle is kept with the
                        step's output, so rights can be rechecked later.
resolve_instrument v1   one instrument from an exact identifier (ISIN,
                        CUSIP, ticker or exact name). Not found or ambiguous
                        fails the step; it never guesses.
calculate_metric v1     one risk measure (yield, modified or Macaulay
                        duration, DV01, convexity) of the instrument a
                        resolve_instrument step found, read from its latest
                        approved calculation result. Never computes.
compare_series v1       two series (benchmarks or covered equities) over a
                        30, 90, 180 or 365-day window: latest values,
                        changes and the gap between them.
validate_publication v1 checks each answer before anything is published:
                        sources still allow display, and an answer that
                        claims data cites it. Deterministic, no model.

evaluate_hypothesis v1  a stated hypothesis about one series (plan item 2.4):
                        series, condition, dates and threshold, typed and
                        checked by the compiler; tested by the approved
                        hypothesis_test_v1, never by this operator.

extract_grid v1         the stored readings of one APPROVED filing grid (plan
                        item 2.7): cells with locators and states, validation
                        findings, and the changes between filed versions,
                        display rights rechecked now. Reads only; extraction
                        and approval happen outside a run.

The answering operators (ANSWER_OPERATORS) each take a "question": the part
of the user's question the step answers, shown as its heading. The spec's
other operators are added with the plan items that need them.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.calculation.pipeline import hypothesis_test
from app.modules.calculation.specs.gilt_yield_shock_v1 import implementation as gilt_yield_shock
from app.modules.calculation.specs.hypothesis_test_v1 import implementation as hypothesis_spec
from app.modules.evidence import service as evidence_service
from app.modules.evidence.grids import store as grid_store
from app.modules.evidence.hypothesis_question import HypothesisQuestion, proposition_text
from app.modules.evidence.models import EvidenceBundle
from app.modules.market import instrument_resolver
from app.modules.research.runs.plan import OperatorSpec

RETRIEVE_EVIDENCE = "retrieve_evidence"
VALIDATE_PUBLICATION = "validate_publication"
RESOLVE_INSTRUMENT = "resolve_instrument"
CALCULATE_METRIC = "calculate_metric"
COMPARE_SERIES = "compare_series"
RUN_SCENARIO = "run_scenario"
EVALUATE_HYPOTHESIS = "evaluate_hypothesis"
EXTRACT_GRID = "extract_grid"

#: Operators whose output is an answer shown to the user: each one is a
#: "part" of the run's result and of the chat transcript.
ANSWER_OPERATORS = frozenset(
    {RETRIEVE_EVIDENCE, CALCULATE_METRIC, COMPARE_SERIES, RUN_SCENARIO, EVALUATE_HYPOTHESIS}
)

# Step failure reasons.
INSTRUMENT_NOT_FOUND = "INSTRUMENT_NOT_FOUND"
INSTRUMENT_AMBIGUOUS = "INSTRUMENT_AMBIGUOUS"
SHOCK_VALUE_INVALID = "SHOCK_VALUE_INVALID"
HYPOTHESIS_INPUT_INVALID = "HYPOTHESIS_INPUT_INVALID"
GRID_NOT_APPROVED = "GRID_NOT_APPROVED"
GRID_NOT_EXTRACTED = "GRID_NOT_EXTRACTED"

DEFAULT_COMPARE_DAYS = "90"
COMPARE_WINDOWS = frozenset({"30", "90", "180", "365"})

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


async def _answer_output(
    ctx: OperatorContext, answer: evidence_service.ResearchAnswer
) -> dict[str, Any]:
    """The output every answering step returns: what the chat would show,
    plus the evidence bundle, so validation and publication can recheck it.
    It gets the same closing lines a chat answer gets (api/v1/research.py),
    so a part never hides what it left out or a dispute between sources."""
    text = answer.text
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


def is_answer_output(output: Mapping[str, Any]) -> bool:
    """True for an answering step's output (see _answer_output), as opposed
    to an intermediate result such as a resolved instrument."""
    return "text" in output and "citations" in output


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
    return await _answer_output(ctx, answer)


async def _resolve_instrument(
    ctx: OperatorContext, inputs: Mapping[str, str], upstream: Mapping[str, dict[str, Any]]
) -> dict[str, Any]:
    """One instrument from an exact identifier (instrument_resolver.
    resolve_identifier). Not found or ambiguous fails the step with a
    reason code, so every step that depends on it is skipped and the part
    says why: a guessed instrument is worse than none (DATA-002)."""
    resolution = await instrument_resolver.resolve_identifier(ctx.session, inputs["identifier"])
    if resolution.status == instrument_resolver.ResolutionStatus.AMBIGUOUS:
        raise OperatorFailed(INSTRUMENT_AMBIGUOUS)
    if resolution.instrument is None:
        raise OperatorFailed(INSTRUMENT_NOT_FOUND)
    found = resolution.instrument
    return {
        "instrument_id": str(found.instrument_id),
        "name": found.name,
        "instrument_type": found.instrument_type,
        "currency_code": found.currency_code,
        "matched_on": found.matched_on,
    }


async def _calculate_metric(
    ctx: OperatorContext, inputs: Mapping[str, str], upstream: Mapping[str, dict[str, Any]]
) -> dict[str, Any]:
    """One risk measure of a resolved instrument, read from its latest
    approved calculation result (evidence_service.instrument_measure_answer).
    Reads, never computes: calculations run in the calculation pipeline
    under an approved specification."""
    instrument = upstream.get(inputs["instrument"])
    if instrument is None or "instrument_id" not in instrument:
        raise OperatorFailed(INSTRUMENT_NOT_FOUND)
    answer = await evidence_service.instrument_measure_answer(
        ctx.session,
        instrument_id=uuid.UUID(instrument["instrument_id"]),
        measure=inputs["measure"],
        principal_id=ctx.principal_id,
        account_id=ctx.account_id,
    )
    return await _answer_output(ctx, answer)


async def _run_scenario(
    ctx: OperatorContext, inputs: Mapping[str, str], upstream: Mapping[str, dict[str, Any]]
) -> dict[str, Any]:
    """A yield-shock scenario for a resolved gilt or US Treasury Note or Bond
    (evidence_service.scenario_answer, plan item 2.2): run by the
    calculation pipeline under the approved gilt_yield_shock_v1 or
    treasury_yield_shock_v1, never by this operator."""
    instrument = upstream.get(inputs["instrument"])
    if instrument is None or "instrument_id" not in instrument:
        raise OperatorFailed(INSTRUMENT_NOT_FOUND)
    try:
        value = Decimal(inputs["value"])
    except InvalidOperation:
        raise OperatorFailed(SHOCK_VALUE_INVALID) from None
    if not value.is_finite():
        raise OperatorFailed(SHOCK_VALUE_INVALID)
    answer = await evidence_service.scenario_answer(
        ctx.session,
        instrument_id=uuid.UUID(instrument["instrument_id"]),
        shock=gilt_yield_shock.YieldShock(
            operation=inputs["operation"], value=value, unit=inputs["unit"]
        ),
        principal_id=ctx.principal_id,
        account_id=ctx.account_id,
    )
    return await _answer_output(ctx, answer)


async def _evaluate_hypothesis(
    ctx: OperatorContext, inputs: Mapping[str, str], upstream: Mapping[str, dict[str, Any]]
) -> dict[str, Any]:
    """A stated hypothesis about one series (evidence_service.
    hypothesis_answer, plan item 2.4), tested by the calculation pipeline
    under the approved hypothesis_test_v1, never by this operator."""
    try:
        start = dt.date.fromisoformat(inputs["start"])
        end = dt.date.fromisoformat(inputs["end"])
        raw = inputs.get("threshold")
        threshold = Decimal(raw) if raw else None
    except (ValueError, InvalidOperation):
        raise OperatorFailed(HYPOTHESIS_INPUT_INVALID) from None
    if threshold is not None and not threshold.is_finite():
        raise OperatorFailed(HYPOTHESIS_INPUT_INVALID)
    request = hypothesis_test.HypothesisRequest(
        series=hypothesis_test.Series(inputs["series_kind"], inputs["series_key"]),
        condition=inputs["condition"],
        start=start,
        end=end,
        threshold=threshold,
        analysis_type=inputs.get("analysis_type") or hypothesis_spec.DESCRIPTIVE,
    )
    answer = await evidence_service.hypothesis_answer(
        ctx.session,
        question=HypothesisQuestion(request=request, proposition=proposition_text(request)),
        principal_id=ctx.principal_id,
        account_id=ctx.account_id,
    )
    return await _answer_output(ctx, answer)


async def _compare_series(
    ctx: OperatorContext, inputs: Mapping[str, str], upstream: Mapping[str, dict[str, Any]]
) -> dict[str, Any]:
    """Two series over a window (evidence_service.series_comparison_answer):
    benchmarks such as "UK 10Y Gilt" / "US 10Y Treasury" / "GBP/USD", or a
    covered equity's ticker."""
    answer = await evidence_service.series_comparison_answer(
        ctx.session,
        left=inputs["left"],
        right=inputs["right"],
        days=int(inputs.get("days", DEFAULT_COMPARE_DAYS)),
        principal_id=ctx.principal_id,
        account_id=ctx.account_id,
    )
    return await _answer_output(ctx, answer)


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
    answers = {key: out for key, out in upstream.items() if is_answer_output(out)}
    return {"parts": await check_parts(ctx.session, answers)}


async def _extract_grid(
    ctx: OperatorContext, inputs: Mapping[str, str], upstream: Mapping[str, dict[str, Any]]
) -> dict[str, Any]:
    """An unapproved or never-extracted grid fails the step with a reason
    code; the step never extracts, approves or guesses a grid itself."""
    try:
        return await grid_store.read_approved_grid(ctx.session, inputs["grid"])
    except grid_store.GridNotApproved as exc:
        raise OperatorFailed(GRID_NOT_APPROVED) from exc
    except grid_store.GridNotExtracted as exc:
        raise OperatorFailed(GRID_NOT_EXTRACTED) from exc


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
    Operator(
        OperatorSpec(RESOLVE_INSTRUMENT, 1, required_inputs=frozenset({"identifier"})),
        _resolve_instrument,
    ),
    Operator(
        OperatorSpec(
            CALCULATE_METRIC,
            1,
            required_inputs=frozenset({"question", "instrument", "measure"}),
            step_inputs=frozenset({"instrument"}),
            input_choices={"measure": frozenset(evidence_service.RISK_MEASURES)},
        ),
        _calculate_metric,
    ),
    Operator(
        OperatorSpec(
            COMPARE_SERIES,
            1,
            required_inputs=frozenset({"question", "left", "right"}),
            optional_inputs=frozenset({"days"}),
            input_choices={"days": COMPARE_WINDOWS},
        ),
        _compare_series,
    ),
    Operator(
        OperatorSpec(
            RUN_SCENARIO,
            1,
            required_inputs=frozenset({"question", "instrument", "operation", "value", "unit"}),
            step_inputs=frozenset({"instrument"}),
            input_choices={
                "operation": frozenset(gilt_yield_shock.UNITS_BY_OPERATION),
                "unit": frozenset().union(*gilt_yield_shock.UNITS_BY_OPERATION.values()),
            },
        ),
        _run_scenario,
    ),
    Operator(
        OperatorSpec(
            EVALUATE_HYPOTHESIS,
            1,
            required_inputs=frozenset(
                {"question", "series_kind", "series_key", "condition", "start", "end"}
            ),
            optional_inputs=frozenset({"threshold", "analysis_type"}),
            input_choices={
                "series_kind": frozenset(
                    {
                        hypothesis_test.SERIES_GILT_SPOT,
                        hypothesis_test.SERIES_UST_PAR,
                        hypothesis_test.SERIES_FX,
                        hypothesis_test.SERIES_MACRO_MONTHLY,
                    }
                ),
                "condition": frozenset(hypothesis_spec.CONDITIONS),
                "analysis_type": frozenset(hypothesis_spec.ANALYSIS_TYPES),
            },
        ),
        _evaluate_hypothesis,
    ),
    Operator(
        OperatorSpec(EXTRACT_GRID, 1, required_inputs=frozenset({"grid"})),
        _extract_grid,
    ),
)

OPERATORS: dict[tuple[str, int], Operator] = {
    (op.spec.operator_id, op.spec.version): op for op in _OPERATORS
}
REGISTRY: dict[tuple[str, int], OperatorSpec] = {key: op.spec for key, op in OPERATORS.items()}


__all__ = [
    "ANSWER_OPERATORS",
    "CALCULATE_METRIC",
    "COMPARE_SERIES",
    "EVALUATE_HYPOTHESIS",
    "HYPOTHESIS_INPUT_INVALID",
    "INSTRUMENT_AMBIGUOUS",
    "INSTRUMENT_NOT_FOUND",
    "OPERATORS",
    "PART_ANSWERED",
    "PART_NO_EVIDENCE",
    "PART_UNCITED",
    "PART_WITHHELD",
    "REGISTRY",
    "RESOLVE_INSTRUMENT",
    "RETRIEVE_EVIDENCE",
    "RUN_SCENARIO",
    "SHOCK_VALUE_INVALID",
    "VALIDATE_PUBLICATION",
    "Operator",
    "OperatorContext",
    "OperatorFailed",
    "TransientOperatorError",
    "check_parts",
    "is_answer_output",
]
