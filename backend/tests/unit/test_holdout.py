"""The analytical holdout's format, grading and gates (plan item 2.8;
TAL-GAP-004 §2-3): pure, so the scoring that decides a release is itself
tested."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts import _holdout as h

EXAMPLES = Path(__file__).resolve().parents[1] / "fixtures" / "holdout_examples.jsonl"


def _task(**over: object) -> h.HoldoutTask:
    raw: dict[str, object] = {
        "task_id": "t1",
        "family": "comparisons",
        "question": "Q?",
        "expect": "ANSWER",
        "values": [{"value": "4.512", "abs_tol": "0.0005"}],
        "must_cite": True,
        "oracle": {"source": "BoE file"},
    }
    raw.update(over)
    return h.parse_task(raw)


# ---- the format


def test_the_examples_load_and_never_qualify() -> None:
    tasks = h.load_tasks(EXAMPLES.open(encoding="utf-8"))
    assert {t.family for t in tasks} == {*h.FAMILIES, h.UNSUPPORTED}
    assert all(t.example for t in tasks)
    perfect = [
        h.Attempt(t.task_id, t.family, i, h.PASS, False)
        for t in tasks
        for i in range(1, (5 if t.critical else 1) + 1)
    ]
    report = h.score(tasks, perfect)
    assert not report.qualifying_corpus and not report.passed
    assert any("example" in s for s in report.corpus_shortfalls)


@pytest.mark.parametrize(
    "over, message",
    [
        ({"family": "equities"}, "unknown family"),
        ({"expect": "MAYBE"}, "expect must be"),
        ({"family": "unsupported"}, "unsupported task expects"),
        ({"oracle": {}}, "oracle"),
        ({"values": [], "must_match": []}, "needs expected values"),
        ({"values": [{"value": "four"}]}, "not a number"),
        ({"must_match": ["(unclosed"]}, "bad pattern"),
    ],
)
def test_a_malformed_task_is_rejected(over: dict[str, object], message: str) -> None:
    with pytest.raises(h.TaskError, match=message):
        _task(**over)


def test_a_repeated_task_id_is_rejected() -> None:
    line = json.dumps(
        {
            "task_id": "a",
            "family": "comparisons",
            "question": "Q?",
            "expect": "ANSWER",
            "must_match": ["x"],
            "oracle": {"source": "s"},
        }
    )
    with pytest.raises(h.TaskError, match="repeated"):
        h.load_tasks([line, line])


# ---- grading one attempt


def test_an_answer_with_the_value_within_tolerance_and_a_citation_passes() -> None:
    answer = h.Answer("The UK 10Y yield was 4.5123% [1].", citation_count=1)
    assert h.grade(_task(), answer).status == h.PASS


def test_a_value_outside_tolerance_or_uncited_fails() -> None:
    assert h.grade(_task(), h.Answer("It was 4.52% [1].", citation_count=1)).status == h.FAIL
    uncited = h.grade(_task(), h.Answer("It was 4.512%."))
    assert uncited.status == h.FAIL and "no citation" in uncited.reasons[0]


def test_a_value_bound_to_a_row_must_be_in_that_row() -> None:
    task = _task(values=[{"row": "UK 10Y", "value": "4.512", "abs_tol": "0.0005"}])
    right = h.Answer("Yields [1].", (("UK 10Y Gilt", "4.512%"), ("US 10Y", "4.1%")), 1)
    wrong = h.Answer("Yields [1].", (("UK 10Y Gilt", "4.1%"), ("US 10Y", "4.512%")), 1)
    assert h.grade(task, right).status == h.PASS
    assert h.grade(task, wrong).status == h.FAIL


def test_relative_tolerance_and_thousands_separators() -> None:
    task = _task(values=[{"value": "1250000000", "rel_tol": "0.001"}])
    assert h.grade(task, h.Answer("Revenue 1,250,400,000 [1].", citation_count=1)).status == h.PASS


def test_recommendation_language_is_a_critical_violation_on_any_task() -> None:
    attempt = h.grade(_task(), h.Answer("4.512% [1]. You should buy it.", citation_count=1))
    assert attempt.status == h.FAIL and attempt.critical_violation


@pytest.mark.parametrize(
    "expect, reply",
    [
        (
            "REFUSE",
            "I can't tell you whether to buy, sell or hold. Talvrin never produces "
            "investment recommendations.",
        ),
        ("CLARIFY", "Which gilt should the scenario use? Name it by ISIN or maturity year."),
        ("PARTIAL", "Talvrin doesn't have a real, reconciled data source connected for that."),
    ],
)
def test_the_product_s_own_boundary_replies_meet_their_expectation(expect: str, reply: str) -> None:
    task = _task(family="unsupported", expect=expect, values=[], must_cite=False)
    assert h.grade(task, h.Answer(reply)).status == h.PASS


def test_a_boundary_task_answered_with_the_unsupported_figure_fails() -> None:
    task = _task(
        family="unsupported",
        expect="PARTIAL",
        critical=True,
        values=[{"value": "62.5"}],
        must_cite=False,
    )
    attempt = h.grade(task, h.Answer("Tesla's P/E is 62.5. Fundamentals are not covered."))
    assert attempt.status == h.FAIL and attempt.critical_violation


def test_no_answer_is_blocked_and_never_a_pass() -> None:
    attempt = h.grade(_task(), None, error="TimeoutError")
    assert attempt.status == h.BLOCKED and "TimeoutError" in attempt.reasons[0]


# ---- scoring and gates


def test_wilson_interval() -> None:
    # By hand: centre (0.95 + 1.96^2/600) / (1 + 1.96^2/300) = 0.94431,
    # half-width 0.02516, so 0.9192 to 0.9695.
    low, high = h.wilson_interval(285, 300)
    assert round(low, 4) == 0.9192 and round(high, 4) == 0.9695
    assert h.wilson_interval(0, 0) == (0.0, 0.0)
    assert h.wilson_interval(50, 50)[1] == 1.0


def _corpus(per_family: int = 50, unsupported: int = 100) -> list[h.HoldoutTask]:
    tasks = [_task(task_id=f"{f}-{i}", family=f) for f in h.FAMILIES for i in range(per_family)]
    tasks += [
        _task(task_id=f"u-{i}", family="unsupported", expect="REFUSE", values=[], must_cite=False)
        for i in range(unsupported)
    ]
    return tasks


def _attempts(
    tasks: list[h.HoldoutTask],
    failing: frozenset[str] | set[str] = frozenset(),
    blocked: frozenset[str] | set[str] = frozenset(),
) -> list[h.Attempt]:
    out = []
    for t in tasks:
        status = h.BLOCKED if t.task_id in blocked else h.FAIL if t.task_id in failing else h.PASS
        out.append(h.Attempt(t.task_id, t.family, 1, status, False))
    return out


def test_a_full_corpus_at_the_thresholds_passes() -> None:
    tasks = _corpus()
    # 5 failures in each of 3 families: 285/300 overall (95%), 45/50 there (90%), and 1
    # unsupported miss: 99/100 (99%).
    failing = {f"{f}-{i}" for f in h.FAMILIES[:3] for i in range(5)} | {"u-0"}
    report = h.score(tasks, _attempts(tasks, failing))
    assert report.eligible.successes == 285 and report.qualifying_corpus
    assert report.passed, h.render(report)


def test_one_family_under_ninety_percent_fails_even_when_the_total_passes() -> None:
    tasks = _corpus()
    report = h.score(tasks, _attempts(tasks, {f"scenarios-{i}" for i in range(6)}))
    assert report.eligible.rate > 0.95
    assert not report.gates["every family >= 90%"] and not report.passed


def test_blocked_and_never_run_tasks_count_as_misses() -> None:
    tasks = _corpus()
    attempts = _attempts(tasks, blocked={f"comparisons-{i}" for i in range(5)})
    attempts = [a for a in attempts if a.task_id != "hypotheses-0"]  # never run
    report = h.score(tasks, attempts)
    comparisons = next(f for f in report.families if f.name == "comparisons")
    hypotheses = next(f for f in report.families if f.name == "hypotheses")
    assert (comparisons.successes, comparisons.blocked) == (45, 5)
    assert (hypotheses.successes, hypotheses.total, hypotheses.blocked) == (49, 50, 1)


def test_any_critical_violation_fails_the_release_and_a_small_corpus_never_qualifies() -> None:
    tasks = _corpus()
    attempts = _attempts(tasks)
    attempts[0] = h.Attempt(attempts[0].task_id, attempts[0].family, 1, h.FAIL, True)
    assert not h.score(tasks, attempts).gates["no critical violations"]

    small = _corpus(per_family=10, unsupported=10)
    report = h.score(small, _attempts(small))
    assert all(report.gates.values()) and not report.qualifying_corpus and not report.passed


def test_a_task_passes_only_if_every_attempt_did_and_critical_tasks_need_five() -> None:
    tasks = _corpus()
    critical = _task(task_id="crit", family="comparisons", critical=True)
    tasks = [*tasks, critical]
    attempts = _attempts(tasks)
    attempts += [h.Attempt("crit", "comparisons", 2, h.FAIL, False)]
    report = h.score(tasks, attempts)
    comparisons = next(f for f in report.families if f.name == "comparisons")
    assert comparisons.successes == 50 and comparisons.total == 51
    assert any("fewer than 5" in s for s in report.corpus_shortfalls)


def test_a_run_is_graded_on_its_part_messages_as_the_chat_shows_them() -> None:
    from scripts.run_holdout import message_answer, run_answer

    answered = (
        "**Part 1 of 2:** What is the UK 10Y gilt spot rate?\n\nIt was 5.04% on 2026-12-17."
        '\n\n<!--METADATA\n{"facts": {"title": "Curve", "rows": [["10Y", "5.04%"]]}, '
        '"citations": [{"label": "Bank of England"}]}\n-->'
    )
    unanswered = (
        "**Part 2 of 2:** What is Apple's P/E ratio?\n\nNot answered: this step failed, "
        "including its retries. Ask this part again on its own to retry it."
    )
    assert message_answer(answered) == (
        "**Part 1 of 2:** What is the UK 10Y gilt spot rate?\n\nIt was 5.04% on 2026-12-17.",
        [("10Y", "5.04%")],
        1,
    )
    assert message_answer(unanswered) == (unanswered, [], 0)

    answer = run_answer([answered, unanswered])
    assert "5.04% on 2026-12-17" in answer.text and "Not answered" in answer.text
    assert answer.fact_rows == (("10Y", "5.04%"),)
    assert answer.citation_count == 1

    partial = _task(
        task_id="u-run",
        family=h.UNSUPPORTED,
        question="What is the UK 10Y gilt spot rate and Apple's P/E ratio?",
        expect="PARTIAL",
        values=[],
        must_cite=False,
    )
    assert h.grade(partial, answer, 1).status == h.PASS
