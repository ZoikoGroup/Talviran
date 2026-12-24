"""Plan item 2.1: the plan compiler and the deterministic planner.

V07 / IX-02 (TAL-GAP-002 §4): a cyclic plan, an unknown operator and a
step asking for an input its operator does not declare are all rejected by
the compiler, before any step could run. Limits (24 steps, depth 6, the
cost budget) are enforced the same way.
"""

from __future__ import annotations

import dataclasses

import pytest

from app.modules.research.runs import plan as plan_module
from app.modules.research.runs.operators import REGISTRY
from app.modules.research.runs.plan import PlanRejected, PlanStep, compile_plan
from app.modules.research.runs.planner import VALIDATE_KEY, plan_question, split_question


def _retrieve(key: str, *deps: str) -> PlanStep:
    return PlanStep(
        key=key, operator_id="retrieve_evidence", operator_version=1,
        inputs={"question": f"q {key}"}, depends_on=deps,
    )


def _reason(steps: list[PlanStep], **kw: object) -> str:
    with pytest.raises(PlanRejected) as exc:
        compile_plan(steps, registry=REGISTRY, **kw)  # type: ignore[arg-type]
    return exc.value.reason_code


def test_a_valid_plan_compiles_in_dependency_order_with_depths() -> None:
    compiled = compile_plan(
        [_retrieve("c", "a", "b"), _retrieve("a"), _retrieve("b", "a")], registry=REGISTRY
    )
    assert [c.step.key for c in compiled.steps] == ["a", "b", "c"]
    assert [c.depth for c in compiled.steps] == [1, 2, 3]
    assert compiled.min_cost_units == 3


def test_a_cycle_is_rejected() -> None:
    assert _reason([_retrieve("a", "b"), _retrieve("b", "a")]) == plan_module.PLAN_CYCLE


def test_an_unknown_operator_is_rejected() -> None:
    step = PlanStep(key="x", operator_id="run_sql", operator_version=1, inputs={})
    assert _reason([step]) == plan_module.OPERATOR_UNKNOWN


def test_an_unregistered_version_of_a_known_operator_is_rejected() -> None:
    step = dataclasses.replace(_retrieve("a"), operator_version=2)
    assert _reason([step]) == plan_module.OPERATOR_UNKNOWN


def test_an_undeclared_input_is_rejected() -> None:
    # A step cannot widen its own scope by passing, say, another account.
    step = PlanStep(
        key="a", operator_id="retrieve_evidence", operator_version=1,
        inputs={"question": "q", "account_id": "someone-else"},
    )
    assert _reason([step]) == plan_module.OPERATOR_INPUT_INVALID


def test_a_missing_required_input_is_rejected() -> None:
    step = PlanStep(key="a", operator_id="retrieve_evidence", operator_version=1, inputs={})
    assert _reason([step]) == plan_module.OPERATOR_INPUT_INVALID


def test_a_dependency_on_a_missing_step_or_itself_is_rejected() -> None:
    assert _reason([_retrieve("a", "zzz")]) == plan_module.PLAN_UNKNOWN_DEPENDENCY
    assert _reason([_retrieve("a", "a")]) == plan_module.PLAN_UNKNOWN_DEPENDENCY


def test_duplicate_step_keys_are_rejected() -> None:
    assert _reason([_retrieve("a"), _retrieve("a")]) == plan_module.PLAN_DUPLICATE_STEP


def test_an_empty_plan_is_rejected() -> None:
    assert _reason([]) == plan_module.PLAN_EMPTY


def test_more_than_24_steps_is_rejected() -> None:
    ok = [_retrieve(f"s{i}") for i in range(24)]
    assert len(compile_plan(ok, registry=REGISTRY).steps) == 24
    assert _reason([*ok, _retrieve("s24")]) == plan_module.PLAN_TOO_LARGE


def test_a_chain_deeper_than_6_is_rejected() -> None:
    chain = [_retrieve("s0")] + [_retrieve(f"s{i}", f"s{i - 1}") for i in range(1, 6)]
    assert compile_plan(chain, registry=REGISTRY).steps[-1].depth == 6
    assert _reason([*chain, _retrieve("s6", "s5")]) == plan_module.PLAN_TOO_DEEP


def test_a_plan_that_cannot_fit_the_budget_is_rejected() -> None:
    tight = dataclasses.replace(plan_module.STANDARD_LIMITS, budget_units=2)
    steps = [_retrieve("a"), _retrieve("b"), _retrieve("c")]
    assert _reason(steps, limits=tight) == plan_module.BUDGET_EXCEEDED


def test_the_standard_limits_match_the_spec() -> None:
    limits = plan_module.STANDARD_LIMITS
    assert (limits.max_steps, limits.max_depth, limits.max_concurrency) == (24, 6, 3)
    assert (limits.max_retries, limits.deadline_seconds) == (2, 180)


@pytest.mark.parametrize(
    ("question", "parts"),
    [
        ("What is the UK 10 year gilt yield?", ["What is the UK 10 year gilt yield?"]),
        (
            "What is GBP/USD? What is the latest UK inflation?",
            ["What is GBP/USD?", "What is the latest UK inflation?"],
        ),
        ("1. UK 10y yield\n2. US 10y yield\n3. GBP/USD", ["UK 10y yield", "US 10y yield",
                                                          "GBP/USD"]),
        ("gilt list; treasury list", ["gilt list", "treasury list"]),
        # Never split at "and": these are single questions the routes answer whole.
        ("How many gilts and US treasuries do you cover?",
         ["How many gilts and US treasuries do you cover?"]),
        ("Compare the UK and US 10-year yields", ["Compare the UK and US 10-year yields"]),
        # Duplicates and fragments are dropped.
        ("GBP/USD? gbp/usd? ok?", ["GBP/USD?"]),
    ],
)
def test_split_question(question: str, parts: list[str]) -> None:
    assert split_question(question) == parts


def test_plan_question_gives_one_step_per_part_then_validation() -> None:
    steps = plan_question("What is GBP/USD? What is the latest UK inflation?")
    assert [s.key for s in steps] == ["part_1", "part_2", VALIDATE_KEY]
    assert steps[-1].depends_on == ("part_1", "part_2")
    assert steps[-1].dependencies_optional is True
    compiled = compile_plan(steps, registry=REGISTRY)
    assert [c.depth for c in compiled.steps] == [1, 1, 2]


def test_a_question_with_too_many_parts_is_rejected_not_truncated() -> None:
    question = "\n".join(f"question number {i}" for i in range(30))
    with pytest.raises(PlanRejected) as exc:
        compile_plan(plan_question(question), registry=REGISTRY)
    assert exc.value.reason_code == plan_module.PLAN_TOO_LARGE


def test_a_question_with_no_real_parts_plans_nothing() -> None:
    assert plan_question("?? ;") == []


def _resolve(key: str, identifier: str = "GB0032452392") -> PlanStep:
    return PlanStep(
        key=key, operator_id="resolve_instrument", operator_version=1,
        inputs={"identifier": identifier},
    )


def _measure(key: str, instrument: str, measure: str = "dv01", *deps: str) -> PlanStep:
    return PlanStep(
        key=key, operator_id="calculate_metric", operator_version=1,
        inputs={"question": "DV01?", "instrument": instrument, "measure": measure},
        depends_on=deps,
    )


def test_a_lookup_then_calculation_plan_compiles() -> None:
    compiled = compile_plan(
        [_resolve("find"), _measure("dv01", "find", "dv01", "find")], registry=REGISTRY
    )
    assert [c.step.key for c in compiled.steps] == ["find", "dv01"]
    assert compiled.steps[1].depth == 2


def test_steps_keep_the_plans_order_unless_they_must_wait() -> None:
    """Answer parts follow these positions, so a one-step part written
    second must not jump ahead of a lookup-then-calculate part written
    first; a step written before what it waits for still moves after it."""
    compiled = compile_plan(
        [
            _resolve("find"),
            _measure("dv01", "find", "dv01", "find"),
            _retrieve("other"),
            _retrieve("early", "late"),
            _retrieve("late"),
        ],
        registry=REGISTRY,
    )
    assert [c.step.key for c in compiled.steps] == ["find", "dv01", "other", "late", "early"]
    assert [c.position for c in compiled.steps] == [0, 1, 2, 3, 4]


def test_a_step_reading_a_result_it_does_not_wait_for_is_rejected() -> None:
    """calculate_metric names the lookup step whose result it reads; that
    step must be one of its dependencies, or it could run before it."""
    assert (
        _reason([_resolve("find"), _measure("dv01", "find", "dv01")])
        == plan_module.OPERATOR_INPUT_INVALID
    )


def test_a_value_outside_an_operators_fixed_choices_is_rejected() -> None:
    assert (
        _reason([_resolve("find"), _measure("pe", "find", "price_to_earnings", "find")])
        == plan_module.OPERATOR_INPUT_INVALID
    )
    compare = PlanStep(
        key="cmp", operator_id="compare_series", operator_version=1,
        inputs={"question": "q", "left": "UK 10Y Gilt", "right": "US 10Y Treasury",
                "days": "7"},
    )
    assert _reason([compare]) == plan_module.OPERATOR_INPUT_INVALID
    ok = dataclasses.replace(compare, inputs={**compare.inputs, "days": "365"})
    assert len(compile_plan([ok], registry=REGISTRY).steps) == 1


def test_a_hypothesis_part_becomes_a_typed_evaluate_hypothesis_step() -> None:
    """Plan item 2.4: a stated hypothesis is planned as evaluate_hypothesis
    with its series, condition, dates and threshold typed; the other part
    stays a retrieval."""
    steps = plan_question(
        "What is GBP/USD? Did the US 10-year Treasury yield stay above 4% between "
        "2 January 2026 and 30 January 2026?"
    )
    assert [s.operator_id for s in steps] == [
        "retrieve_evidence", "evaluate_hypothesis", "validate_publication"
    ]
    assert steps[1].inputs == {
        "question": "Did the US 10-year Treasury yield stay above 4% between 2 January 2026 "
        "and 30 January 2026?",
        "series_kind": "UST_PAR", "series_key": "BC_10YEAR", "condition": "ALWAYS_ABOVE",
        "start": "2026-01-02", "end": "2026-01-30", "analysis_type": "DESCRIPTIVE",
        "threshold": "4",
    }
    assert len(compile_plan(steps, registry=REGISTRY).steps) == 3


def test_a_hypothesis_step_outside_its_fixed_choices_is_rejected() -> None:
    step = PlanStep(
        key="h", operator_id="evaluate_hypothesis", operator_version=1,
        inputs={"question": "q", "series_kind": "UST_PAR", "series_key": "BC_10YEAR",
                "condition": "IMPROVED", "start": "2026-01-02", "end": "2026-01-30"},
    )
    assert _reason([step]) == plan_module.OPERATOR_INPUT_INVALID
    ok = dataclasses.replace(step, inputs={**step.inputs, "condition": "NET_RISE"})
    assert len(compile_plan([ok], registry=REGISTRY).steps) == 1
