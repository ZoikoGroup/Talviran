"""FIN-001's golden-test gate for hypothesis_test_v1 (plan item 2.4) -
golden/v1/corpus.json.

1. TAL-GAP-002 §6's fixture (V10, V11) and hand-worked edge cases:
   production reproduces each expected outcome, net change, finding,
   missing period, comparability break and limitation exactly.
2. 11 tests on real accepted facts (US Treasury and gilt 10-year yields,
   GBP/USD), the same way.
3. The shadow implementation (every ordered pair, coverage counted) agrees
   with production on every case.
4. Seven malformed propositions are rejected by both, with the same code.
"""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from app.modules.calculation.golden_manifest import verify_corpus_integrity
from app.modules.calculation.specs.hypothesis_test_v1 import implementation as production
from app.modules.calculation.specs.hypothesis_test_v1 import shadow_implementation as shadow

CORPUS_DIR = (
    Path(__file__).resolve().parent.parent.parent
    / "app" / "modules" / "calculation" / "specs" / "hypothesis_test_v1" / "golden" / "v1"
)
CORPUS = json.loads((CORPUS_DIR / "corpus.json").read_text(encoding="utf-8"))
_DECIDED = CORPUS["fixture_cases"] + CORPUS["real_cases"]


def _load(case: dict[str, Any]) -> tuple[production.Proposition, list[production.Observation]]:
    p = case["proposition"]
    proposition = production.Proposition(
        condition=p["condition"],
        periods=tuple(p["periods"]),
        definition=p["definition"],
        analysis_type=p["analysis_type"],
        threshold=Decimal(p["threshold"]) if p["threshold"] is not None else None,
    )
    observations = [
        production.Observation(
            period=o["period"],
            value=Decimal(o["value"]) if o["value"] is not None else None,
            definition=o["definition"],
            ref=o["ref"],
        )
        for o in case["observations"]
    ]
    return proposition, observations


def _findings(findings: tuple[production.Finding, ...]) -> list[dict[str, Any]]:
    return [
        {"kind": f.kind, "periods": list(f.periods), "values": [str(v) for v in f.values]}
        for f in findings
    ]


def test_corpus_v1_bytes_have_not_silently_changed() -> None:
    verify_corpus_integrity(CORPUS_DIR)


def test_corpus_case_counts() -> None:
    assert len(CORPUS["fixture_cases"]) == 10
    assert len(CORPUS["real_cases"]) == 11
    assert len(CORPUS["rejection_cases"]) == 7


def test_the_specs_own_fixture_is_contradicted_with_net_plus_one() -> None:
    """V10 / IX-05, stated outright rather than only through the corpus."""
    proposition, observations = _load(
        next(c for c in CORPUS["fixture_cases"] if c["name"] == "v10_every_year")
    )
    out = production.evaluate(proposition, observations)
    assert out.outcome == production.CONTRADICTED
    assert out.net_change == Decimal("1")
    assert [f.periods for f in out.opposing] == [("Y2", "Y3")]


@pytest.mark.parametrize("case", _DECIDED, ids=lambda c: c["name"])
def test_production_reproduces_the_corpus(case: dict[str, Any]) -> None:
    out = production.evaluate(*_load(case))
    expected = case["expected"]
    assert out.outcome == expected["outcome"]
    assert (str(out.net_change) if out.net_change is not None else None) == expected[
        "net_change"
    ]
    assert _findings(out.supporting) == expected["supporting"]
    assert _findings(out.opposing) == expected["opposing"]
    assert list(out.missing_periods) == expected["missing_periods"]
    assert list(out.comparability_breaks) == expected["comparability_breaks"]
    assert list(out.limitations) == expected["limitations"]
    assert out.falsification_rule == expected["falsification_rule"]


@pytest.mark.parametrize("case", _DECIDED, ids=lambda c: c["name"])
def test_shadow_agrees_with_production(case: dict[str, Any]) -> None:
    proposition, observations = _load(case)
    out = production.evaluate(proposition, observations)
    other = shadow.evaluate(proposition, observations)
    assert (other.outcome, other.net_change, other.missing_periods,
            other.comparability_breaks, other.limitations) == (
        out.outcome, out.net_change, out.missing_periods,
        out.comparability_breaks, out.limitations,
    )


@pytest.mark.parametrize("case", CORPUS["rejection_cases"], ids=lambda c: c["name"])
@pytest.mark.parametrize("implementation", [production, shadow], ids=["production", "shadow"])
def test_malformed_propositions_are_rejected(case: dict[str, Any], implementation: Any) -> None:
    with pytest.raises(production.HypothesisRejected) as raised:
        implementation.evaluate(*_load(case))
    assert raised.value.code == case["expected_rejection"]


def test_no_outcome_is_a_rating() -> None:
    """Hypothesis outcomes only - never buy/sell/hold or a score."""
    outcomes = {c["expected"]["outcome"] for c in _DECIDED}
    assert outcomes == {production.SUPPORTED, production.CONTRADICTED, production.INCONCLUSIVE}
