"""The single controlled path to a model provider (AI-001 §4.2's "No
bypass path": network egress policy must make direct provider calls
impossible from ordinary app modules; only Gateway workloads hold
provider credentials"). No other module may import
ai_gateway/providers/* directly - route every model call through
invoke_model().

A0 (foundation) + A1 (evidence path) + A2 (validation) + A3 (routing)
now, per AI-001 §34's own staged sequence: resolves task_type -> a
priority-ordered list of candidate provider/model routes via the
registry, runs the request through the same PDP every other protected
capability uses (app.modules.policy.pdp - fixed precedence,
fail-closed), refuses to call a provider at all unless a real,
non-empty EvidenceBundle backs the prompt
(app.modules.ai_gateway.evidence_path - AI-001 §23, "empty evidence
bundle -> never generate a speculative answer"), then tries each
candidate route in priority order until one produces a response:
skipping (not failing) a route that's killswitched, has no configured
key, or whose provider call itself errors (AI-001 §23: "model
unavailable -> alternate route"), validating whatever a route does
return (app.modules.ai_gateway.validation - citation indices must exist
in the bundle given, every numeric claim near a citation must match a
real value that evidence item actually contains (G06), no
recommendation-shaped language) with exactly one bounded regeneration
attempt on that SAME route before giving up on the whole call - a
validation failure is never a reason to try a different
route (§23 keeps "model unavailable" and "invalid output" as separate
taxonomy rows with separate handling; a caller that gets InvokeRejected
back after validation is exhausted is expected to fall back to an
evidence-only render, never retry itself). Every attempt's forensic
execution row (§18) records the evidence_bundle_id that grounded it;
every validated response gets its own ai_validation_result row.

A4 (evaluation, app.modules.ai_gateway.eval_suite) is a real, versioned
adversarial red-team corpus run against this same invoke_model, live
against real providers - not just this module's own unit tests. A6
hardening (2026-09-23): a bounded-context reject on an oversized
rendered prompt (evidence_path.BundleTooLarge) and both provider clients
now catch raw network errors instead of crashing the whole call.

Deliberately NOT built yet: the rest of the full 14-step pipeline (§11)
this is the foundation of (prompt/output-schema versioning, toolsets,
region-aware routing). Every caller of invoke_model right now proves the
Gateway's own contract; /research (api/v1/research.py) is the one real
caller wired into the live product.
"""

import datetime as dt
import uuid
from collections.abc import Sequence
from dataclasses import dataclass

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.modules.ai_gateway.evidence_path import BundleTooLarge, render_grounded_prompt
from app.modules.ai_gateway.models import (
    KILL_SWITCH_GLOBAL_CODE,
    STATUS_PRODUCTION,
    TASK_QUERY_INTERPRETATION,
    TASK_RESEARCH_PLAN,
    UNGROUNDED_TASK_TYPES,
    AIModel,
    AIModelExecution,
    AIProvider,
    AIValidationResult,
    kill_switch_model_code,
    kill_switch_provider_code,
)
from app.modules.ai_gateway.plan_proposal import (
    OperatorCard,
    ProposedStep,
    RejectedProposal,
    parse_plan,
)
from app.modules.ai_gateway.plan_proposal import build_prompt as build_plan_prompt
from app.modules.ai_gateway.providers import gemini_client, groq_client
from app.modules.ai_gateway.providers.gemini_client import GeminiGenerationError
from app.modules.ai_gateway.providers.groq_client import GroqGenerationError
from app.modules.ai_gateway.query_interpretation import Turn, build_prompt, parse_question
from app.modules.ai_gateway.validation import validate_response
from app.modules.evidence.service import RESEARCH_CAPABILITY_CODE
from app.modules.policy.allowed_output_type import AllowedOutputType
from app.modules.policy.models import KillSwitch
from app.modules.policy.pdp import PolicyContext
from app.modules.policy.pdp import evaluate as pdp_evaluate


@dataclass(frozen=True)
class InvokeRejected:
    reason: str


@dataclass(frozen=True)
class InvokeResult:
    execution_id: uuid.UUID
    text: str
    finish_reason: str | None


@dataclass(frozen=True)
class _RouteUnavailable:
    """Internal only - signals gateway.py's routing loop to try the next
    candidate route (A3), never returned to invoke_model's own caller.
    """

    reason: str


async def _kill_switch_active(session: AsyncSession, *, code: str) -> bool:
    switch = (
        await session.execute(select(KillSwitch).where(KillSwitch.code == code))
    ).scalar_one_or_none()
    return switch is not None and switch.is_active


async def invoke_model(
    session: AsyncSession,
    *,
    task_type: str,
    evidence_bundle_id: uuid.UUID,
    instruction: str,
    http: httpx.AsyncClient,
    api_keys: dict[str, str],
    principal_id: uuid.UUID | None,
    account_id: uuid.UUID | None,
    jurisdiction_code: str | None,
    requested_output_type: AllowedOutputType,
) -> InvokeResult | InvokeRejected:
    """api_keys maps provider code -> API key (e.g. {"gemini": "...",
    "groq": "..."}) - the Gateway never reads Settings directly, so a
    test can supply fake keys without needing real config, and a future
    per-tenant/per-region key strategy doesn't require changing this
    function's shape.

    No bare `prompt: str` anymore (A1): callers hand over an
    evidence_bundle_id (already assembled by evidence.service - this
    module does no retrieval of its own) plus the task instruction, and
    this function renders the grounded prompt itself so a caller can
    never accidentally slip in ungrounded text. principal_id/account_id/
    jurisdiction_code/requested_output_type feed the same PDP every other
    protected capability goes through - reuses RESEARCH_CAPABILITY_CODE
    because an AI-composed research answer and a rule-based one are the
    same governed product capability, just a different execution path.
    """
    if await _kill_switch_active(session, code=KILL_SWITCH_GLOBAL_CODE):
        return InvokeRejected(reason="AI Gateway global kill switch is active")

    policy_decision = await pdp_evaluate(
        session,
        PolicyContext(
            principal_id=principal_id,
            account_id=account_id,
            jurisdiction_code=jurisdiction_code,
            capability_code=RESEARCH_CAPABILITY_CODE,
            requested_output_type=requested_output_type,
        ),
    )
    if not policy_decision.is_permit:
        return InvokeRejected(
            reason=f"policy denied: {', '.join(policy_decision.reason_codes)}"
        )

    try:
        grounded = await render_grounded_prompt(
            session, bundle_id=evidence_bundle_id, instruction=instruction
        )
    except BundleTooLarge as exc:
        return InvokeRejected(reason=f"bounded-context limit exceeded: {exc}")
    if grounded is None:
        return InvokeRejected(
            reason=(
                f"evidence bundle {evidence_bundle_id} is missing or has no "
                "renderable items - refusing to generate an ungrounded reply"
            )
        )
    prompt = grounded.text

    candidates = (
        await session.execute(
            select(AIModel)
            .where(AIModel.task_type == task_type, AIModel.status == STATUS_PRODUCTION)
            .order_by(AIModel.priority)
        )
    ).scalars().all()
    if not candidates:
        return InvokeRejected(
            reason=f"no PRODUCTION model registered for task_type {task_type!r}"
        )

    unavailable: list[str] = []
    for model in candidates:
        outcome = await _attempt_route(
            session, model=model, task_type=task_type, evidence_bundle_id=evidence_bundle_id,
            prompt=prompt, evidence_item_count=grounded.evidence_item_count,
            item_values=grounded.item_values, item_texts=grounded.item_texts, http=http,
            api_keys=api_keys,
        )
        if isinstance(outcome, _RouteUnavailable):
            unavailable.append(outcome.reason)
            continue
        return outcome  # InvokeResult, or a terminal validation-exhausted InvokeRejected

    return InvokeRejected(
        reason=f"all routes unavailable for task_type {task_type!r}: {'; '.join(unavailable)}"
    )


async def _attempt_route(
    session: AsyncSession,
    *,
    model: AIModel,
    task_type: str,
    evidence_bundle_id: uuid.UUID,
    prompt: str,
    evidence_item_count: int,
    item_values: tuple[dict[str, object], ...],
    item_texts: tuple[str, ...],
    http: httpx.AsyncClient,
    api_keys: dict[str, str],
) -> InvokeResult | InvokeRejected | _RouteUnavailable:
    """One candidate route: resolve its provider, skip (never fail the
    whole call) if it's killswitched or has no key, call it, validate
    with exactly one bounded regeneration on THIS route. A provider call
    error is also a skip (A3: "model unavailable -> alternate route");
    validation exhaustion is terminal (never tried on another route).
    """
    ready = await _route_ready(session, model=model, api_keys=api_keys)
    if isinstance(ready, _RouteUnavailable):
        return ready
    provider, api_key = ready

    async def _call_provider(
        call_prompt: str,
    ) -> tuple[InvokeResult, AIModelExecution] | _RouteUnavailable:
        generated = await _generate(
            session, http=http, provider=provider, model=model, api_key=api_key,
            prompt=call_prompt, task_type=task_type, evidence_bundle_id=evidence_bundle_id,
        )
        if isinstance(generated, _RouteUnavailable):
            return generated
        execution = generated
        invoke_result = InvokeResult(
            execution_id=execution.id, text=execution.response_text or "",
            finish_reason=execution.finish_reason,
        )
        return invoke_result, execution

    outcome = await _call_provider(prompt)
    if isinstance(outcome, _RouteUnavailable):
        return outcome

    result, execution = outcome
    validation = validate_response(
        result.text, evidence_item_count=evidence_item_count, item_values=item_values,
        finish_reason=result.finish_reason, evidence_text=prompt, item_texts=item_texts,
    )
    session.add(
        AIValidationResult(
            ai_model_execution_id=execution.id, passed=validation.is_valid,
            failure_reasons=validation.failure_reasons or None,
        )
    )
    await session.flush()
    if validation.is_valid:
        return result

    # AI-001 §23: exactly one bounded regeneration on validation failure,
    # on this same route - never a reason to try the next one.
    regen_prompt = (
        f"{prompt}\n\nYour previous answer failed validation for this reason: "
        f"{'; '.join(validation.failure_reasons)}. Answer again, correcting this - "
        "do not repeat the same mistake."
    )
    regen_outcome = await _call_provider(regen_prompt)
    if isinstance(regen_outcome, _RouteUnavailable):
        return regen_outcome

    regen_result, regen_execution = regen_outcome
    regen_validation = validate_response(
        regen_result.text, evidence_item_count=evidence_item_count, item_values=item_values,
        finish_reason=regen_result.finish_reason, evidence_text=prompt, item_texts=item_texts,
    )
    session.add(
        AIValidationResult(
            ai_model_execution_id=regen_execution.id, passed=regen_validation.is_valid,
            failure_reasons=regen_validation.failure_reasons or None,
        )
    )
    await session.flush()
    if regen_validation.is_valid:
        return regen_result

    return InvokeRejected(
        reason=(
            "response failed validation twice (regeneration exhausted) - caller "
            f"must fall back to an evidence-only render: "
            f"{'; '.join(regen_validation.failure_reasons)}"
        )
    )


async def _route_ready(
    session: AsyncSession, *, model: AIModel, api_keys: dict[str, str]
) -> tuple[AIProvider, str] | _RouteUnavailable:
    """A route is usable when its provider is PRODUCTION, neither the
    provider nor the model is killswitched, and a key is configured."""
    provider = await session.get(AIProvider, model.provider_id)
    if provider is None or provider.status != STATUS_PRODUCTION:
        return _RouteUnavailable(reason=f"provider for model {model.id} is not PRODUCTION")

    if await _kill_switch_active(session, code=kill_switch_provider_code(provider.code)):
        return _RouteUnavailable(reason=f"kill switch active for provider {provider.code!r}")
    if await _kill_switch_active(session, code=kill_switch_model_code(model.id)):
        return _RouteUnavailable(reason=f"kill switch active for model {model.id}")

    api_key = api_keys.get(provider.code)
    if not api_key:
        return _RouteUnavailable(reason=f"no API key configured for provider {provider.code!r}")
    return provider, api_key


async def _generate(
    session: AsyncSession,
    *,
    http: httpx.AsyncClient,
    provider: AIProvider,
    model: AIModel,
    api_key: str,
    prompt: str,
    task_type: str,
    evidence_bundle_id: uuid.UUID | None,
) -> AIModelExecution | _RouteUnavailable:
    """One provider call, always leaving its forensic execution row (with
    the response, or with the error). A provider or transport failure is a
    _RouteUnavailable, so the caller can try the next route."""
    started_at = dt.datetime.now(dt.UTC)
    try:
        if provider.code == "gemini":
            result = await gemini_client.generate_content(
                http, model_key=model.model_key, prompt=prompt, api_key=api_key
            )
            text, finish_reason = result.text, result.finish_reason
            token_usage = {
                "prompt_tokens": result.prompt_token_count,
                "completion_tokens": result.candidates_token_count,
                "total_tokens": result.total_token_count,
            }
        elif provider.code == "groq":
            groq_result = await groq_client.generate_content(
                http, model_key=model.model_key, prompt=prompt, api_key=api_key
            )
            text, finish_reason = groq_result.text, groq_result.finish_reason
            token_usage = {
                "prompt_tokens": groq_result.prompt_tokens,
                "completion_tokens": groq_result.completion_tokens,
                "total_tokens": groq_result.total_tokens,
            }
        else:
            return _RouteUnavailable(reason=f"no adapter registered for provider {provider.code!r}")
    except (GeminiGenerationError, GroqGenerationError, httpx.HTTPError) as exc:
        # httpx.HTTPError (DNS failure, connection reset, the 30s timeout
        # actually elapsing) is exactly "provider down" - the module
        # docstring's stated invariant ("AI is fully removable ... the
        # platform must keep answering correctly with the Gateway turned
        # off") only holds if a transport failure is handled the same way as
        # the providers' own GenerationError, not left to propagate as a raw
        # httpx exception that would 500 the request instead of falling back
        # to the rule-based answer.
        session.add(
            AIModelExecution(
                task_type=task_type, provider_id=provider.id, model_id=model.id,
                evidence_bundle_id=evidence_bundle_id,
                request_started_at=started_at,
                response_received_at=dt.datetime.now(dt.UTC),
                prompt_text=prompt, error=str(exc)[:1000],
            )
        )
        await session.flush()
        return _RouteUnavailable(reason=f"provider call failed: {exc}")

    execution = AIModelExecution(
        task_type=task_type, provider_id=provider.id, model_id=model.id,
        evidence_bundle_id=evidence_bundle_id,
        request_started_at=started_at, response_received_at=dt.datetime.now(dt.UTC),
        prompt_text=prompt, response_text=text, finish_reason=finish_reason,
        token_usage=token_usage,
    )
    session.add(execution)
    await session.flush()
    return execution


@dataclass(frozen=True)
class InterpretResult:
    execution_id: uuid.UUID
    question: str


def configured_api_keys() -> dict[str, str]:
    """Provider keys from settings, by provider code; a provider with no
    key is simply absent (its routes are skipped)."""
    settings = get_settings()
    return {
        code: key.get_secret_value()
        for code, key in {"gemini": settings.gemini_api_key, "groq": settings.groq_api_key}.items()
        if key
    }


async def _ungrounded_generate(
    session: AsyncSession,
    *,
    model_tier: str,
    prompt: str,
    task_type: str,
    http: httpx.AsyncClient,
    api_keys: dict[str, str],
    principal_id: uuid.UUID | None,
    account_id: uuid.UUID | None,
    jurisdiction_code: str | None,
) -> AIModelExecution | InvokeRejected:
    """The first route's reply to a call that needs no EvidenceBundle
    (UNGROUNDED_TASK_TYPES: it produces a question or a plan, never an
    answer). Same kill switches, PDP and route order as invoke_model; the
    conversation's model tier (talvrin-go / talvrin-pro) picks the routes.
    The caller parses the reply; nothing here is shown to a user."""
    if task_type not in UNGROUNDED_TASK_TYPES:
        raise ValueError(f"task_type {task_type!r} must be grounded in an EvidenceBundle")
    if await _kill_switch_active(session, code=KILL_SWITCH_GLOBAL_CODE):
        return InvokeRejected(reason="AI Gateway global kill switch is active")

    policy_decision = await pdp_evaluate(
        session,
        PolicyContext(
            principal_id=principal_id,
            account_id=account_id,
            jurisdiction_code=jurisdiction_code,
            capability_code=RESEARCH_CAPABILITY_CODE,
            requested_output_type=AllowedOutputType.NEUTRAL_EDUCATION,
        ),
    )
    if not policy_decision.is_permit:
        return InvokeRejected(reason=f"policy denied: {', '.join(policy_decision.reason_codes)}")

    candidates = (
        await session.execute(
            select(AIModel)
            .where(AIModel.task_type == model_tier, AIModel.status == STATUS_PRODUCTION)
            .order_by(AIModel.priority)
        )
    ).scalars().all()
    if not candidates:
        return InvokeRejected(reason=f"no PRODUCTION model registered for {model_tier!r}")

    unavailable: list[str] = []
    for model in candidates:
        ready = await _route_ready(session, model=model, api_keys=api_keys)
        if isinstance(ready, _RouteUnavailable):
            unavailable.append(ready.reason)
            continue
        provider, api_key = ready
        generated = await _generate(
            session, http=http, provider=provider, model=model, api_key=api_key,
            prompt=prompt, task_type=task_type, evidence_bundle_id=None,
        )
        if isinstance(generated, _RouteUnavailable):
            unavailable.append(generated.reason)
            continue
        return generated

    return InvokeRejected(
        reason=f"all routes unavailable for {model_tier!r}: {'; '.join(unavailable)}"
    )


async def interpret_query(
    session: AsyncSession,
    *,
    model_tier: str,
    message: str,
    history: list[Turn],
    http: httpx.AsyncClient,
    api_keys: dict[str, str],
    principal_id: uuid.UUID | None,
    account_id: uuid.UUID | None,
    jurisdiction_code: str | None,
    today: dt.date,
) -> InterpretResult | InvokeRejected:
    """Restate the latest message as one standalone question (see
    query_interpretation.py for why, and why this is safe without an
    EvidenceBundle). No regeneration: an unusable reply just means the
    original routing stands, so a second paid call buys nothing."""
    generated = await _ungrounded_generate(
        session, model_tier=model_tier,
        prompt=build_prompt(message=message, history=history, today=today),
        task_type=TASK_QUERY_INTERPRETATION, http=http, api_keys=api_keys,
        principal_id=principal_id, account_id=account_id, jurisdiction_code=jurisdiction_code,
    )
    if isinstance(generated, InvokeRejected):
        return generated
    question = parse_question(generated.response_text or "")
    if question is None:
        return InvokeRejected(reason="interpretation reply was not a usable question")
    return InterpretResult(execution_id=generated.id, question=question)


@dataclass(frozen=True)
class UnusableProposal(InvokeRejected):
    """The model replied, but not with a plan of the closed shape. Kept
    apart from other rejections so the one repair attempt can quote it."""

    execution_id: uuid.UUID
    reply: str


@dataclass(frozen=True)
class PlanProposal:
    execution_id: uuid.UUID
    reply: str
    steps: list[ProposedStep]


async def propose_plan(
    session: AsyncSession,
    *,
    model_tier: str,
    question: str,
    operators: Sequence[OperatorCard],
    http: httpx.AsyncClient,
    api_keys: dict[str, str],
    principal_id: uuid.UUID | None,
    account_id: uuid.UUID | None,
    jurisdiction_code: str | None,
    today: dt.date,
    rejected: RejectedProposal | None = None,
) -> PlanProposal | InvokeRejected:
    """A proposed plan for a research run (see plan_proposal.py for why
    this is safe without an EvidenceBundle). The steps are only shaped
    here: the caller compiles them with the run's own compiler, which
    alone decides whether they may run. `rejected` makes this the one
    repair attempt, telling the model why its previous plan was not used.
    A reply that is not the closed shape is InvokeRejected, with the reply
    kept so the caller can quote it in that repair."""
    generated = await _ungrounded_generate(
        session, model_tier=model_tier,
        prompt=build_plan_prompt(
            question=question, operators=operators, today=today, rejected=rejected
        ),
        task_type=TASK_RESEARCH_PLAN, http=http, api_keys=api_keys,
        principal_id=principal_id, account_id=account_id, jurisdiction_code=jurisdiction_code,
    )
    if isinstance(generated, InvokeRejected):
        return generated
    reply = generated.response_text or ""
    steps = parse_plan(reply)
    if steps is None:
        return UnusableProposal(
            reason="plan reply was not the JSON shape asked for",
            execution_id=generated.id, reply=reply,
        )
    return PlanProposal(execution_id=generated.id, reply=reply, steps=steps)

