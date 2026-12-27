"""The deterministic planner: one question becomes a plan (TAL-GAP-002 §4).

Splits the question into its parts at sentence boundaries only: a question
mark, a semicolon, a new line, or a numbered/bulleted list item. Each part
gets one retrieve_evidence step - or, when the part states a complete
hypothesis (evidence/hypothesis_question.py, plan item 2.4), one typed
evaluate_hypothesis step; one validate_publication step depends on all of
them. Nothing is split at "and": "how many gilts and US Treasuries"
and "compare the UK and US 10-year yields" are single questions that the
evidence routes already answer whole.

No model is involved, so a run plans the same way whether or not the AI
Gateway is available ("AI is fully removable"). A model-proposed plan, when
one is added, must go through the same compile_plan checks.
"""

from __future__ import annotations

import re

from app.modules.evidence.hypothesis_question import parse_hypothesis
from app.modules.research.runs.operators import (
    EVALUATE_HYPOTHESIS,
    RETRIEVE_EVIDENCE,
    VALIDATE_PUBLICATION,
)
from app.modules.research.runs.plan import PlanStep

VALIDATE_KEY = "validate"

_BOUNDARY = re.compile(r"\?+|;|\r?\n")
_LIST_MARKER = re.compile(r"^\s*(?:\(?\d{1,2}[.)]|[-*•])\s+")
_MIN_PART_LENGTH = 3


def split_question(question: str) -> list[str]:
    """The question's parts, in order, without duplicates. A part keeps its
    question mark when it had one."""
    parts: list[str] = []
    seen: set[str] = set()
    pos = 0
    for match in _BOUNDARY.finditer(question):
        chunk = question[pos : match.end()]
        pos = match.end()
        _add_part(chunk, parts, seen)
    _add_part(question[pos:], parts, seen)
    return parts


def _add_part(chunk: str, parts: list[str], seen: set[str]) -> None:
    text = _LIST_MARKER.sub("", chunk).strip().rstrip(";").strip()
    if text.endswith("?"):
        text = text.rstrip("?").strip() + "?"
    if len(text.rstrip("?")) < _MIN_PART_LENGTH:
        return
    key = " ".join(text.lower().split())
    if key in seen:
        return
    seen.add(key)
    parts.append(text)


def hypothesis_inputs(part: str) -> dict[str, str] | None:
    """The evaluate_hypothesis inputs a part states, read deterministically
    from the user's words; None when the part is not a complete hypothesis.
    A model-proposed plan must use exactly these (planning.check_faithful)."""
    hypothesis = parse_hypothesis(part)
    if hypothesis is None:
        return None
    request = hypothesis.request
    inputs = {
        "question": part,
        "series_kind": request.series.kind,
        "series_key": request.series.key,
        "condition": request.condition,
        "start": request.start.isoformat(),
        "end": request.end.isoformat(),
        "analysis_type": request.analysis_type,
    }
    if request.threshold is not None:
        inputs["threshold"] = str(request.threshold)
    return inputs


def _part_step(key: str, part: str) -> PlanStep:
    inputs = hypothesis_inputs(part)
    if inputs is None:
        return PlanStep(
            key=key, operator_id=RETRIEVE_EVIDENCE, operator_version=1,
            inputs={"question": part},
        )
    return PlanStep(
        key=key, operator_id=EVALUATE_HYPOTHESIS, operator_version=1, inputs=inputs
    )


def plan_question(question: str) -> list[PlanStep]:
    parts = split_question(question)
    steps = [_part_step(f"part_{i}", part) for i, part in enumerate(parts, start=1)]
    if steps:
        steps.append(
            PlanStep(
                key=VALIDATE_KEY,
                operator_id=VALIDATE_PUBLICATION,
                operator_version=1,
                inputs={},
                depends_on=tuple(s.key for s in steps),
                dependencies_optional=True,
            )
        )
    return steps


__all__ = ["VALIDATE_KEY", "hypothesis_inputs", "plan_question", "split_question"]
