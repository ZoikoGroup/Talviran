"""FIN-001's golden-test gate for gilt_yield_shock_v1 (plan item 2.2) -
golden/v1/corpus.json.

1. TAL-GAP-002 §8's exact one-period fixture, at its own 1e-10 tolerance,
   in both implementations - expected values written in the spec, not by
   this code.
2. §8's rejections: a unitless shock is UNIT_AMBIGUOUS, a zero denominator
   is INVALID_DOMAIN, a move outside the domain of validity is OUT_OF_RANGE
   - in both implementations, and nothing is priced.
3. 40 typed shocks on the 8 DMO worked-example bonds: production
   reproduces its frozen values; the shadow (cash-flow discounting, finite
   differences) agrees on the exact repricing almost exactly and on the
   labelled approximations within finite-difference error.
4. Exact repricing is the result; the approximations are only estimates:
   the duration+convexity estimate is closer to the exact change than the
   duration-only one for every case with a non-trivial move.
"""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from app.modules.calculation.golden_manifest import verify_corpus_integrity
from app.modules.calculation.specs.gilt_price_yield_v1.implementation import (
    ConventionalGiltInputs,
)
from app.modules.calculation.specs.gilt_yield_shock_v1 import implementation as production
from app.modules.calculation.specs.gilt_yield_shock_v1 import shadow_implementation as shadow
from app.modules.calculation.specs.gilt_yield_shock_v1.implementation import (
    ShockRejected,
    YieldShock,
)

CORPUS_DIR = (
    Path(__file__).resolve().parent.parent.parent
    / "app" / "modules" / "calculation" / "specs" / "gilt_yield_shock_v1" / "golden" / "v1"
)
CORPUS = json.loads((CORPUS_DIR / "corpus.json").read_text(encoding="utf-8"))

#: The corpus froze production at 12 dp.
_FROZEN = Decimal("1E-11")
#: Exact repricing: both are the DMO price at the same yields, by two methods.
_REPRICING_AGREEMENT = Decimal("1E-20")
#: The approximations: closed-form vs 1 bp central differences.
_APPROXIMATION_AGREEMENT = Decimal("1E-4")

_IMPLEMENTATIONS = [production, shadow]


def _inputs(case: dict[str, Any]) -> ConventionalGiltInputs:
    return ConventionalGiltInputs(
        coupon_per_100=Decimal(case["c"]),
        coupons_per_year=int(case["f"]),
        days_to_next_quasi_coupon=int(case["r"]),
        days_in_quasi_coupon_period=int(case["s"]),
        full_quasi_coupon_periods_remaining=int(case["n"]),
        next_cash_flow=Decimal(case["d1"]),
        next_but_one_cash_flow=Decimal(case["d2"]),
    )


def _shock(raw: dict[str, Any]) -> YieldShock:
    return YieldShock(operation=raw["operation"], value=Decimal(raw["value"]), unit=raw["unit"])


def test_corpus_v1_bytes_have_not_silently_changed() -> None:
    verify_corpus_integrity(CORPUS_DIR)


def test_corpus_case_counts() -> None:
    assert len(CORPUS["fixture_cases"]) == 1
    assert len(CORPUS["scenario_cases"]) == 40
    assert len(CORPUS["rejection_cases"]) == 7


@pytest.mark.parametrize("impl", _IMPLEMENTATIONS, ids=["production", "shadow"])
def test_the_specs_own_one_period_fixture_is_exact(impl: Any) -> None:
    case = CORPUS["fixture_cases"][0]
    tol = Decimal(case["tolerance"])
    result = impl.compute_scenario(_inputs(case), Decimal(case["y"]), _shock(case["shock"]))
    assert abs(result.baseline_dirty_price - Decimal(case["expected_baseline_dirty_price"])) < tol
    assert abs(result.scenario_dirty_price - Decimal(case["expected_scenario_dirty_price"])) < tol
    assert abs(result.absolute_change - Decimal(case["expected_absolute_change"])) < tol
    assert abs(
        result.relative_change_pct - Decimal(case["expected_relative_change_pct"])
    ) < tol
    assert result.scenario_yield == Decimal("0.06")


@pytest.mark.parametrize("impl", _IMPLEMENTATIONS, ids=["production", "shadow"])
@pytest.mark.parametrize("case", CORPUS["rejection_cases"], ids=lambda c: c["id"])
def test_ambiguous_invalid_or_out_of_range_shocks_are_rejected(
    impl: Any, case: dict[str, Any]
) -> None:
    fixture = CORPUS["fixture_cases"][0]
    with pytest.raises(ShockRejected) as exc:
        impl.compute_scenario(_inputs(fixture), Decimal(fixture["y"]), _shock(case["shock"]))
    assert exc.value.reason_code == case["expected_reason_code"]


@pytest.mark.parametrize("case", CORPUS["scenario_cases"], ids=lambda c: c["id"])
def test_production_reproduces_its_frozen_scenarios(case: dict[str, Any]) -> None:
    r = production.compute_scenario(_inputs(case), Decimal(case["y"]), _shock(case["shock"]))
    for field in (
        "scenario_yield", "baseline_dirty_price", "scenario_dirty_price", "absolute_change",
        "relative_change_pct", "duration_estimate", "duration_convexity_estimate",
    ):
        assert abs(getattr(r, field) - Decimal(case[f"expected_{field}"])) < _FROZEN, field


@pytest.mark.parametrize("case", CORPUS["scenario_cases"], ids=lambda c: c["id"])
def test_shadow_agrees_with_production(case: dict[str, Any]) -> None:
    inputs, y, shock = _inputs(case), Decimal(case["y"]), _shock(case["shock"])
    a = production.compute_scenario(inputs, y, shock)
    b = shadow.compute_scenario(inputs, y, shock)
    assert a.scenario_yield == b.scenario_yield
    for field in ("baseline_dirty_price", "scenario_dirty_price", "absolute_change"):
        assert abs(getattr(a, field) - getattr(b, field)) < _REPRICING_AGREEMENT, field
    for field in ("duration_estimate", "duration_convexity_estimate"):
        assert abs(getattr(a, field) - getattr(b, field)) < _APPROXIMATION_AGREEMENT, field


@pytest.mark.parametrize("case", CORPUS["scenario_cases"], ids=lambda c: c["id"])
def test_convexity_improves_on_duration_alone(case: dict[str, Any]) -> None:
    r = production.compute_scenario(_inputs(case), Decimal(case["y"]), _shock(case["shock"]))
    # (within 1e-20: this subtraction runs at Python's default 28 digits,
    # the spec's at 50)
    gap = r.duration_estimate_error - (r.duration_estimate - r.absolute_change)
    assert abs(gap) < _REPRICING_AGREEMENT
    if abs(r.scenario_yield - r.baseline_yield) >= Decimal("0.0025"):
        assert abs(r.duration_convexity_estimate_error) < abs(r.duration_estimate_error)
