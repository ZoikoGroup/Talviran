"""The plan contract and its compiler (TAL-GAP-002 INT-01.3, V07, IX-02).

A plan is a directed acyclic graph of steps. Each step names a registered
operator and version, its inputs, and the steps it depends on. compile_plan
checks the whole plan before any step runs and rejects it outright if
anything is wrong, so a bad plan never reaches an operator:

- an operator (or operator version) that is not registered;
- an input the operator does not declare, or a required input left out;
- an input that names another step it does not depend on, or a value
  outside the operator's fixed choices;
- a dependency on a step that does not exist, or on itself;
- a cycle;
- more steps than the limits allow, or a dependency chain deeper than that;
- a total cost that cannot fit the budget even with no retries.

Pure: no database, no I/O, so it is unit-tested directly.

The limits are TAL-GAP-002 §4's proposed standard-run values. They are
server configuration: nothing in a request or a plan can raise them.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

# Reason codes (TAL-GAP-002 §2 and V07). Stable strings: they are stored on
# runs and tasks and returned by the API.
PLAN_EMPTY = "PLAN_EMPTY"
PLAN_TOO_LARGE = "PLAN_TOO_LARGE"
PLAN_TOO_DEEP = "PLAN_TOO_DEEP"
PLAN_CYCLE = "PLAN_CYCLE"
PLAN_DUPLICATE_STEP = "PLAN_DUPLICATE_STEP"
PLAN_UNKNOWN_DEPENDENCY = "PLAN_UNKNOWN_DEPENDENCY"
OPERATOR_UNKNOWN = "OPERATOR_UNKNOWN"
OPERATOR_INPUT_INVALID = "OPERATOR_INPUT_INVALID"
BUDGET_EXCEEDED = "BUDGET_EXCEEDED"


@dataclass(frozen=True)
class RunLimits:
    """One server-selected resource profile."""

    name: str
    max_steps: int
    max_depth: int
    max_concurrency: int
    #: Retries after the first attempt, for transient failures only.
    max_retries: int
    deadline_seconds: int
    #: Total cost units for the run. Every attempt reserves its operator's
    #: cost before it starts, retries included, so retries can never take a
    #: run past this ceiling.
    budget_units: int
    #: Seconds a worker holds a step before another worker may take it over.
    lease_seconds: int = 60


STANDARD_LIMITS = RunLimits(
    name="standard",
    max_steps=24,
    max_depth=6,
    max_concurrency=3,
    max_retries=2,
    deadline_seconds=180,
    budget_units=40,
)


@dataclass(frozen=True)
class OperatorSpec:
    operator_id: str
    version: int
    required_inputs: frozenset[str]
    optional_inputs: frozenset[str] = frozenset()
    cost_units: int = 1
    #: Inputs whose value is the key of another step whose output this step
    #: reads. The compiler requires that step to be a declared dependency,
    #: so a step can never read a result it does not wait for.
    step_inputs: frozenset[str] = frozenset()
    #: Inputs limited to a fixed set of values (e.g. which measure). Any
    #: other value is rejected before the plan runs.
    input_choices: Mapping[str, frozenset[str]] = field(default_factory=dict)


@dataclass(frozen=True)
class PlanStep:
    key: str
    operator_id: str
    operator_version: int
    inputs: Mapping[str, str]
    depends_on: tuple[str, ...] = ()
    #: When True the step runs once every dependency has finished, whatever
    #: the outcome, and receives only the successful ones. Used by the
    #: validation step, so one failed part becomes a stated limitation
    #: rather than blocking the whole answer (INT-01.2).
    dependencies_optional: bool = False


@dataclass(frozen=True)
class CompiledStep:
    step: PlanStep
    depth: int
    cost_units: int
    position: int


@dataclass(frozen=True)
class CompiledPlan:
    steps: tuple[CompiledStep, ...]
    limits: RunLimits
    min_cost_units: int = field(default=0)


class PlanRejected(Exception):
    """The plan cannot run. `reason_code` is one of the constants above;
    `detail` names the offending step but never contains question text."""

    def __init__(self, reason_code: str, detail: str) -> None:
        super().__init__(f"{reason_code}: {detail}")
        self.reason_code = reason_code
        self.detail = detail


def compile_plan(
    steps: Sequence[PlanStep],
    *,
    registry: Mapping[tuple[str, int], OperatorSpec],
    limits: RunLimits = STANDARD_LIMITS,
) -> CompiledPlan:
    if not steps:
        raise PlanRejected(PLAN_EMPTY, "the plan has no steps")
    if len(steps) > limits.max_steps:
        raise PlanRejected(
            PLAN_TOO_LARGE, f"{len(steps)} steps; the limit is {limits.max_steps}"
        )

    by_key: dict[str, PlanStep] = {}
    for step in steps:
        if step.key in by_key:
            raise PlanRejected(PLAN_DUPLICATE_STEP, f"step {step.key!r} appears twice")
        by_key[step.key] = step

    specs: dict[str, OperatorSpec] = {}
    for step in steps:
        spec = registry.get((step.operator_id, step.operator_version))
        if spec is None:
            raise PlanRejected(
                OPERATOR_UNKNOWN,
                f"step {step.key!r} uses {step.operator_id} v{step.operator_version}, "
                "which is not an approved operator",
            )
        given = set(step.inputs)
        unknown = given - spec.required_inputs - spec.optional_inputs
        missing = spec.required_inputs - given
        if unknown or missing:
            parts = []
            if unknown:
                parts.append(f"unknown inputs {sorted(unknown)}")
            if missing:
                parts.append(f"missing inputs {sorted(missing)}")
            raise PlanRejected(
                OPERATOR_INPUT_INVALID, f"step {step.key!r}: " + ", ".join(parts)
            )
        for name in spec.step_inputs & given:
            if step.inputs[name] not in step.depends_on:
                raise PlanRejected(
                    OPERATOR_INPUT_INVALID,
                    f"step {step.key!r}: input {name!r} names a step it does not depend on",
                )
        for name, allowed in spec.input_choices.items():
            if name in given and step.inputs[name] not in allowed:
                raise PlanRejected(
                    OPERATOR_INPUT_INVALID,
                    f"step {step.key!r}: input {name!r} must be one of {sorted(allowed)}",
                )
        for dep in step.depends_on:
            if dep == step.key or dep not in by_key:
                raise PlanRejected(
                    PLAN_UNKNOWN_DEPENDENCY,
                    f"step {step.key!r} depends on {dep!r}, which is not another step",
                )
        specs[step.key] = spec

    order = _topological_order(steps)
    depth: dict[str, int] = {}
    for key in order:
        deps = by_key[key].depends_on
        depth[key] = 1 + max((depth[d] for d in deps), default=0)
        if depth[key] > limits.max_depth:
            raise PlanRejected(
                PLAN_TOO_DEEP,
                f"step {key!r} is {depth[key]} steps deep; the limit is {limits.max_depth}",
            )

    min_cost = sum(spec.cost_units for spec in specs.values())
    if min_cost > limits.budget_units:
        raise PlanRejected(
            BUDGET_EXCEEDED,
            f"the plan needs {min_cost} cost units; the budget is {limits.budget_units}",
        )

    position = {key: i for i, key in enumerate(order)}
    compiled = tuple(
        CompiledStep(
            step=by_key[key],
            depth=depth[key],
            cost_units=specs[key].cost_units,
            position=position[key],
        )
        for key in order
    )
    return CompiledPlan(steps=compiled, limits=limits, min_cost_units=min_cost)


def _topological_order(steps: Sequence[PlanStep]) -> list[str]:
    """Kahn's algorithm taking one step at a time, always the earliest ready
    step in the plan's own order. A step therefore keeps its written place
    unless it must wait for a later one, so answer parts come out in the
    order the question asked them (not grouped by depth, which would put a
    one-step comparison ahead of an earlier lookup-then-calculate part).
    Raises PLAN_CYCLE naming a step on the cycle."""
    remaining = {s.key: set(s.depends_on) for s in steps}
    order: list[str] = []
    while remaining:
        key = next((s.key for s in steps if s.key in remaining and not remaining[s.key]), None)
        if key is None:
            stuck = sorted(remaining)[0]
            raise PlanRejected(PLAN_CYCLE, f"step {stuck!r} is part of a dependency cycle")
        order.append(key)
        del remaining[key]
        for deps in remaining.values():
            deps.discard(key)
    return order


__all__ = [
    "BUDGET_EXCEEDED",
    "OPERATOR_INPUT_INVALID",
    "OPERATOR_UNKNOWN",
    "PLAN_CYCLE",
    "PLAN_DUPLICATE_STEP",
    "PLAN_EMPTY",
    "PLAN_TOO_DEEP",
    "PLAN_TOO_LARGE",
    "PLAN_UNKNOWN_DEPENDENCY",
    "STANDARD_LIMITS",
    "CompiledPlan",
    "CompiledStep",
    "OperatorSpec",
    "PlanRejected",
    "PlanStep",
    "RunLimits",
    "compile_plan",
]
