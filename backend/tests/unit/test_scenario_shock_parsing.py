"""Plan item 2.2: reading a yield shock out of a typed question
(evidence_service.parse_yield_shock). Only explicit wording counts; a
missing or ambiguous unit is kept as None so the scenario asks for it
(TAL-GAP-002 §8: "a request adding '1' without units MUST be rejected as
ambiguous"), and a gilt's coupon is never read as a yield.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from app.modules.calculation.specs.gilt_yield_shock_v1.implementation import YieldShock
from app.modules.evidence.service import parse_yield_shock, shock_phrase


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        ("What if the 4 1/4% 2036 gilt's yield rose 50bp?", ("add", "50", "bp")),
        ("If yields on the 2036 gilt fell by 25 basis points, what happens?",
         ("add", "-25", "bp")),
        ("Suppose the 2036 gilt yield rose 0.5 percentage points", ("add", "0.5", "pct")),
        ("Stress the 2036 gilt: yields up 100 bps", ("add", "100", "bp")),
        ("Shock GB0032452392 by +75bp", ("add", "75", "bp")),
        ("Shock GB0032452392 by -10 bp", ("add", "-10", "bp")),
        ("What if the 2036 gilt's yield were 6%?", ("set", "6", "pct")),
        ("What if the 4 1/4% 2036 gilt had a yield of 5.25 per cent?", ("set", "5.25", "pct")),
        ("What if yields doubled on the 2036 gilt?", ("multiply", "2", "x")),
        ("What if we halve the yield on the 2036 gilt?", ("multiply", "0.5", "x")),
        # the scenario editor's own questions (frontend/src/lib/scenario.ts)
        ("What if GB0032452392's yield rose by 75 bp?", ("add", "75", "bp")),
        ("What if 91282CRY9's yield fell by 12.5 bp?", ("add", "-12.5", "bp")),
        ("What if GB0032452392 had a yield of 5.5%?", ("set", "5.5", "pct")),
    ],
)
def test_a_stated_shock_is_read_exactly(question: str, expected: tuple[str, str, str]) -> None:
    shock = parse_yield_shock(question)
    assert shock is not None
    assert (shock.operation, shock.value, shock.unit) == (
        expected[0], Decimal(expected[1]), expected[2]
    )


@pytest.mark.parametrize(
    "question",
    [
        "What if the 2036 gilt's yield rose by 1?",
        "What if the 2036 gilt's yield rose 1%?",  # a point, or 1% of the yield?
        "What if the 2036 gilt's yield were 6?",
    ],
)
def test_a_missing_or_ambiguous_unit_is_kept_as_none(question: str) -> None:
    shock = parse_yield_shock(question)
    assert shock is not None and shock.unit is None


@pytest.mark.parametrize(
    "question",
    [
        "What is the yield of the 4 1/4% 2036 gilt?",
        "What if the 4 1/4% 2036 gilt matured early?",
        "If I hold the 2036 gilt, what is its coupon?",
        "Did the 2036 gilt's price rise 2% last week?",
    ],
)
def test_no_shock_is_read_where_none_is_stated(question: str) -> None:
    assert parse_yield_shock(question) is None


def test_the_shock_is_described_in_words() -> None:
    assert shock_phrase(YieldShock("add", Decimal(50), "bp")) == "rose by 50 bp"
    assert shock_phrase(YieldShock("add", Decimal(-25), "bp")) == "fell by 25 bp"
    assert shock_phrase(YieldShock("add", Decimal("0.5"), "pct")) == (
        "rose by 0.5 percentage points"
    )
    assert shock_phrase(YieldShock("add", Decimal(1), "pct")) == "rose by 1 percentage point"
    assert shock_phrase(YieldShock("set", Decimal("6.00"), "pct")) == "were 6%"
    assert shock_phrase(YieldShock("multiply", Decimal(2), "x")) == "were 2 times its level"
