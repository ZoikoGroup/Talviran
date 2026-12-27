"""Plans a research run in the worker: a model-proposed plan when one is
usable, else the deterministic one (plan item 2.1, TAL-GAP-002 §4, V09).

A run created with defer_planning waits RECEIVED with no steps. The worker
calls plan_received_run, which:

1. asks the model for a plan (gateway.propose_plan) describing only the
   registered operators;
2. checks it: first that it is faithful to the question (below), then with
   the same compile_plan every plan goes through (registered operators,
   declared inputs, fixed choices, no cycles, the step/depth/budget limits);
3. if the reply was unusable or rejected, makes the one plan repair: asks
   once more, telling the model why ("one plan repair", §4 limits);
4. if there is still no accepted plan, or the model was unavailable at all,
   uses the deterministic plan ("AI is fully removable").

Each model call is charged PLAN_CALL_COST_UNITS to the run's budget, so
planning and its repair are counted in the same ceiling as the steps
(V09). The RUN_PLANNED event records where the plan came from, and each
rejected proposal is a PLAN_PROPOSAL_REJECTED event with its reason code.

Faithful to the question (INT-01.1: a request "cannot silently change
entities, dates or the analytical question"). The model chooses HOW each
part is answered, never WHAT is asked:
- its answering steps are exactly the question's own parts
  (planner.split_question), in order, each in the user's words;
- it ends with exactly one validate_publication step waiting on all of them;
- an instrument identifier must appear in the question, and a series to
  compare must be a fixed benchmark or a word of the question: a model
  can never introduce an ISIN or ticker the user did not write;
- a hypothesis step's series, dates, condition and threshold are exactly
  what the deterministic parser reads from its part, and a comparison's
  period is one the part states (AT07: words inside a question cannot
  widen what a step reads).

The model calls happen outside the run lock (they can take seconds); the
plan is then stored under the lock only if the run is still RECEIVED, so
a cancel in the meantime wins and a second worker's plan is discarded.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import logging
import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.ai_gateway.gateway import (
    InvokeRejected,
    PlanProposal,
    UnusableProposal,
    propose_plan,
)
from app.modules.ai_gateway.plan_proposal import (
    OperatorCard,
    ProposedStep,
    RejectedProposal,
    reply_summary,
)
from app.modules.evidence.service import (
    DEV_JURISDICTION,
    RISK_MEASURES,
    comparison_window_days,
)
from app.modules.identity.service import apply_rls_context
from app.modules.market import benchmark_service
from app.modules.research import service as research_service
from app.modules.research.runs import plan as plan_module
from app.modules.research.runs import service as runs
from app.modules.research.runs.operators import (
    ANSWER_OPERATORS,
    CALCULATE_METRIC,
    COMPARE_SERIES,
    COMPARE_WINDOWS,
    DEFAULT_COMPARE_DAYS,
    EVALUATE_HYPOTHESIS,
    EXTRACT_GRID,
    REGISTRY,
    RESOLVE_INSTRUMENT,
    RETRIEVE_EVIDENCE,
    RUN_SCENARIO,
    VALIDATE_PUBLICATION,
)
from app.modules.research.runs.planner import (
    hypothesis_inputs,
    plan_question,
    split_question,
)

logger = logging.getLogger(__name__)

#: Budget units charged for each model planning call (the first proposal
#: and the repair), against the run's own budget (V09).
PLAN_CALL_COST_UNITS = 1

#: A proposed plan that answers something other than what was asked.
PLAN_NOT_FAITHFUL = "PLAN_NOT_FAITHFUL"
#: The model's reply was not a plan of the shape asked for.
PLAN_REPLY_UNUSABLE = "PLAN_REPLY_UNUSABLE"

LIMITS_BY_PROFILE = {plan_module.STANDARD_LIMITS.name: plan_module.STANDARD_LIMITS}

_PURPOSES = {
    RETRIEVE_EVIDENCE: (
        "answers one part of the question from Talvrin's facts and documents, the "
        "same way a typed question is answered. Fits any part."
    ),
    RESOLVE_INSTRUMENT: (
        "finds one gilt, Treasury or share by an identifier the user wrote: an ISIN, "
        "CUSIP, ticker or exact name. Fails rather than guessing."
    ),
    CALCULATE_METRIC: (
        "one risk measure of the instrument an earlier resolve_instrument step found."
    ),
    COMPARE_SERIES: (
        "compares two daily series over a window: latest values, changes and the gap."
    ),
    RUN_SCENARIO: (
        "reprices the UK gilt or US Treasury note or bond an earlier resolve_instrument "
        "step found after a change to "
        "its yield the user stated: add (unit bp or pct), set (unit pct) or multiply "
        "(unit x). A conditional calculation, never a forecast."
    ),
    VALIDATE_PUBLICATION: "checks every answer before it is published. Always last.",
}


#: Registered, but not offered to the model: extract_grid's output is a grid,
#: not an answer a chat part can show yet, and a model could only name a grid
#: key the user never wrote. Offered once the chat can present a grid.
NOT_OFFERED_TO_MODEL = frozenset({EXTRACT_GRID})


def operator_cards() -> list[OperatorCard]:
    """The registered operators, described for the model. Built from the
    registry itself, so the model is never told about an operator, input or
    choice the compiler would not accept."""
    series = ", ".join(spec.symbol for spec in benchmark_service.BENCHMARKS)
    notes = {
        COMPARE_SERIES: {
            "left": f"a series: one of {series}, or a US equity ticker the user wrote",
            "right": "a series, as for left",
        },
        RESOLVE_INSTRUMENT: {"identifier": "an ISIN, CUSIP, ticker or name the user wrote"},
        RUN_SCENARIO: {"value": "the number the user wrote, without its unit (e.g. 50 or -0.25)"},
    }
    cards = []
    for (operator_id, version), spec in sorted(REGISTRY.items()):
        if operator_id in NOT_OFFERED_TO_MODEL:
            continue
        cards.append(
            OperatorCard(
                operator_id=operator_id,
                version=version,
                purpose=_PURPOSES.get(operator_id, ""),
                required_inputs=tuple(sorted(spec.required_inputs)),
                optional_inputs=tuple(sorted(spec.optional_inputs)),
                step_inputs=tuple(sorted(spec.step_inputs)),
                input_choices={k: tuple(_ordered(v)) for k, v in spec.input_choices.items()},
                input_notes=notes.get(operator_id, {}),
            )
        )
    return cards


def _ordered(values: frozenset[str]) -> list[str]:
    if values == COMPARE_WINDOWS:
        return sorted(values, key=int)
    if values == frozenset(RISK_MEASURES):
        return list(RISK_MEASURES)
    return sorted(values)


def _norm(value: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", value.lower()).split())


_NUMBER = re.compile(r"\d+(?:\.\d+)?")


def _number(text: str) -> Decimal | None:
    try:
        value = Decimal(text.strip())
    except InvalidOperation:
        return None
    return value if value.is_finite() else None


def _numbers(question: str) -> set[Decimal]:
    """Every number written in the question, as a magnitude ("-25bp" and
    "fall 25 bp" both give 25)."""
    return {Decimal(n) for n in _NUMBER.findall(question.replace(",", ""))}


def to_plan_steps(proposed: Sequence[ProposedStep]) -> list[plan_module.PlanStep]:
    """The proposal as plan steps. The validation step always takes its
    dependencies as optional, as the deterministic plan's does, so one
    failed part is a stated limitation rather than blocking the answer."""
    return [
        plan_module.PlanStep(
            key=s.key,
            operator_id=s.operator_id,
            operator_version=s.operator_version,
            inputs=dict(s.inputs),
            depends_on=s.depends_on,
            dependencies_optional=s.operator_id == VALIDATE_PUBLICATION,
        )
        for s in proposed
    ]


#: "the last 3 months" is 89-92 calendar days and offered as 90; a stated
#: window matches the fixed choice within this many days.
_WINDOW_SLACK_DAYS = 5


def check_faithful(question: str, steps: Sequence[plan_module.PlanStep]) -> str | None:
    """None when the plan answers exactly the question asked (module
    docstring), else why not. The reason never quotes the user's words or
    any input value: it is stored in the run's (unencrypted) events."""
    for step in steps:
        if step.operator_id in NOT_OFFERED_TO_MODEL:
            return f"step {step.key!r} uses an operator a proposed plan may not use"
    parts = [_norm(p) for p in split_question(question)]
    answering = [s for s in steps if s.operator_id in ANSWER_OPERATORS]
    asked = [_norm(s.inputs.get("question", "")) for s in answering]
    if asked != parts:
        return (
            f"the plan answers {len(answering)} part(s); the question has {len(parts)}, "
            "and each must be answered once, in order, in the question's own words"
        )
    validators = [s for s in steps if s.operator_id == VALIDATE_PUBLICATION]
    if len(validators) != 1 or validators[0] is not steps[-1]:
        return "the plan must end with exactly one validate_publication step"
    if set(validators[0].depends_on) != {s.key for s in answering}:
        return "the validate_publication step must wait on every answering step and only them"

    words = set(_norm(question).split())
    benchmarks = {spec.symbol for spec in benchmark_service.BENCHMARKS}
    for step in steps:
        if step.operator_id == RESOLVE_INSTRUMENT:
            identifier = _norm(step.inputs.get("identifier", ""))
            if not identifier or f" {identifier} " not in f" {_norm(question)} ":
                return f"step {step.key!r} looks up an identifier the question does not contain"
        if step.operator_id == RUN_SCENARIO:
            size = _number(step.inputs.get("value", ""))
            if size is None or abs(size) not in _numbers(question):
                return (
                    f"step {step.key!r} uses a size of change the question does not state"
                )
        if step.operator_id == EVALUATE_HYPOTHESIS:
            # Series, dates, condition and threshold exactly as the user's
            # own words state them (AT07, INT-01.1): never a model's choice.
            expected = hypothesis_inputs(step.inputs.get("question", ""))
            if expected is None or dict(step.inputs) != expected:
                return (
                    f"step {step.key!r} tests a hypothesis other than the one its part states"
                )
        if step.operator_id == COMPARE_SERIES and "days" in step.inputs:
            # A question that states no period gets the default the
            # deterministic plan uses, never a model-chosen one.
            stated = comparison_window_days(step.inputs.get("question", "")) or int(
                DEFAULT_COMPARE_DAYS
            )
            days = _number(step.inputs["days"])
            if days is None or abs(days - stated) > _WINDOW_SLACK_DAYS:
                return (
                    f"step {step.key!r} compares over a period the question does not state"
                )
        if step.operator_id == COMPARE_SERIES:
            for side in ("left", "right"):
                value = step.inputs.get(side, "")
                if value not in benchmarks and _norm(value) not in words:
                    return (
                        f"step {step.key!r} compares a series that is neither a benchmark "
                        "nor named in the question"
                    )
    return None


@dataclass(frozen=True)
class _Attempt:
    steps: list[plan_module.PlanStep] | None  # accepted steps
    rejected: RejectedProposal | None  # why not, for the repair
    reason_code: str | None
    execution_id: uuid.UUID | None
    unavailable: bool  # the model could not be asked at all


def _review(
    question: str,
    outcome: PlanProposal | InvokeRejected,
    limits: plan_module.RunLimits,
) -> _Attempt:
    if isinstance(outcome, UnusableProposal):
        return _Attempt(
            None, RejectedProposal(reply=outcome.reply, reason=outcome.reason),
            PLAN_REPLY_UNUSABLE, outcome.execution_id, unavailable=False,
        )
    if isinstance(outcome, InvokeRejected):
        return _Attempt(None, None, None, None, unavailable=True)

    steps = to_plan_steps(outcome.steps)
    reply = reply_summary(outcome.steps)
    unfaithful = check_faithful(question, steps)
    if unfaithful is not None:
        return _Attempt(
            None, RejectedProposal(reply=reply, reason=unfaithful),
            PLAN_NOT_FAITHFUL, outcome.execution_id, unavailable=False,
        )
    try:
        plan_module.compile_plan(steps, registry=REGISTRY, limits=limits)
    except plan_module.PlanRejected as exc:
        return _Attempt(
            None, RejectedProposal(reply=reply, reason=f"{exc.reason_code}: {exc.detail}"),
            exc.reason_code, outcome.execution_id, unavailable=False,
        )
    return _Attempt(steps, None, None, outcome.execution_id, unavailable=False)


async def plan_received_run(
    session: AsyncSession,
    *,
    run_id: uuid.UUID,
    account_id: uuid.UUID,
    principal_id: uuid.UUID,
    dek: bytes,
    http: httpx.AsyncClient | None,
    api_keys: dict[str, str],
    today: dt.date | None = None,
) -> bool:
    """Plans one RECEIVED run (module docstring). Returns whether this call
    planned it (False when it was no longer RECEIVED). Commits."""
    await apply_rls_context(
        session, account_id=account_id, principal_id=principal_id
    )
    run = await runs.get_run(session, run_id=run_id)
    if run is None or run.state != runs.RECEIVED:
        await session.commit()
        return False
    question = run.question(dek=dek)
    base_limits = LIMITS_BY_PROFILE.get(run.limits_profile, plan_module.STANDARD_LIMITS)
    conversation = await research_service.get_conversation(
        session, conversation_id=run.conversation_id, dek=dek
    )
    await session.commit()

    calls = 0
    attempts: list[_Attempt] = []
    accepted: list[plan_module.PlanStep] | None = None
    if http is not None and api_keys:
        rejected: RejectedProposal | None = None
        for _ in range(2):  # the proposal, then at most one repair
            limits = dataclasses.replace(
                base_limits,
                budget_units=(
                    run.budget_units - run.budget_used - (calls + 1) * PLAN_CALL_COST_UNITS
                ),
            )
            await apply_rls_context(
                session, account_id=account_id, principal_id=principal_id
            )
            try:
                outcome = await propose_plan(
                    session, model_tier=conversation.model, question=question,
                    operators=operator_cards(), http=http, api_keys=api_keys,
                    principal_id=principal_id, account_id=account_id,
                    jurisdiction_code=DEV_JURISDICTION,
                    today=today or dt.datetime.now(dt.UTC).date(), rejected=rejected,
                )
            except Exception:  # noqa: BLE001 - the deterministic plan stands
                await session.rollback()
                logger.exception("research run %s: plan proposal failed unexpectedly", run_id)
                break
            await session.commit()  # the forensic execution row, whatever happens next
            attempt = _review(question, outcome, limits)
            if attempt.unavailable:
                logger.info("research run %s: model plan not used: %s", run_id, outcome)
                break
            calls += 1
            attempts.append(attempt)
            if attempt.steps is not None:
                accepted = attempt.steps
                break
            rejected = attempt.rejected

    await apply_rls_context(
        session, account_id=account_id, principal_id=principal_id
    )
    run = await runs.lock_run(session, run_id=run_id)
    if run is None or run.state != runs.RECEIVED:
        await session.commit()  # canceled, or planned by another worker
        return False
    if calls:
        await session.execute(
            text("UPDATE research.research_run SET budget_used = budget_used + :c WHERE id = :id"),
            {"c": calls * PLAN_CALL_COST_UNITS, "id": run_id},
        )
    for number, attempt in enumerate(attempts, start=1):
        if attempt.steps is None:
            await runs.append_event(
                session, run_id=run_id, kind="PLAN_PROPOSAL_REJECTED",
                detail={
                    "attempt": number,
                    "reason_code": attempt.reason_code,
                    "execution_id": str(attempt.execution_id),
                },
            )
    if accepted is not None:
        source = runs.PLAN_SOURCE_MODEL if len(attempts) == 1 else runs.PLAN_SOURCE_MODEL_REPAIRED
        steps: Sequence[plan_module.PlanStep] = accepted
    else:
        source, steps = runs.PLAN_SOURCE_DETERMINISTIC, plan_question(question)
    await runs.compile_and_queue(
        session, run_id=run_id, account_id=account_id, conversation_id=run.conversation_id,
        steps=steps,
        limits=dataclasses.replace(
            base_limits,
            budget_units=run.budget_units - run.budget_used - calls * PLAN_CALL_COST_UNITS,
        ),
        dek=dek, source=source,
    )
    await session.commit()
    return True


__all__ = [
    "LIMITS_BY_PROFILE",
    "PLAN_CALL_COST_UNITS",
    "PLAN_NOT_FAITHFUL",
    "PLAN_REPLY_UNUSABLE",
    "check_faithful",
    "operator_cards",
    "plan_received_run",
    "to_plan_steps",
]
