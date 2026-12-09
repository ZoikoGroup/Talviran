"""FIN-001's golden-test gate for treasury_risk_metrics_v1 (yield, duration,
DV01 and convexity of a US Treasury Note/Bond from an observed price) -
golden/v1/corpus.json.

Unlike gilt_risk_metrics_v1, half of this spec has an external, published
truth: every corpus case is a real Treasury auction, with the high yield
and the price the Treasury itself computed from it. So:

  1. price from the published yield reproduces the published price, to
     within one unit of its 6th decimal (production and shadow);
  2. yield from the published price reproduces the published yield, to its
     0.001% bid increment (production and shadow);
  3. accrued interest matches the Treasury's own figure where it publishes
     one (reopenings);
  4. duration, DV01 and convexity - no published source exists - agree
     between the analytic production derivatives and the shadow's finite
     differences, at tolerances set by finite-difference truncation error;
  5. sanity bounds no real bond breaks (DV01 = modified duration x price x
     1bp; Macaulay > modified; a 30-year is longer than a 2-year).
"""

import datetime as dt
import json
from decimal import Decimal
from pathlib import Path

from app.modules.calculation.golden_manifest import verify_corpus_integrity
from app.modules.calculation.specs.treasury_risk_metrics_v1 import (
    implementation as production,
)
from app.modules.calculation.specs.treasury_risk_metrics_v1 import (
    shadow_implementation as shadow,
)

CORPUS_DIR = (
    Path(__file__).resolve().parents[2]
    / "app"
    / "modules"
    / "calculation"
    / "specs"
    / "treasury_risk_metrics_v1"
    / "golden"
    / "v1"
)
CORPUS = json.loads((CORPUS_DIR / "corpus.json").read_text(encoding="utf-8"))
CASES = CORPUS["cases"]

# One unit of the published 6th decimal: the Treasury rounds the price and
# the accrued interest separately, so the sum can land a rounding step off.
_PRICE_TOLERANCE = Decimal("0.000001")
_YIELD_TOLERANCE = Decimal("0.0005")  # half the 0.001% bid increment, in %
_ACCRUED_TOLERANCE = Decimal("0.000001")  # published to 6 decimals per 100
# Central-difference truncation at a 1bp bump, largest on 30-year bonds
# (~1.4E-5 measured); gilt_risk_metrics_v1 uses the same 1E-4.
_DURATION_TOLERANCE = Decimal("1E-4")
_DV01_TOLERANCE = Decimal("1E-6")  # the duration truncation x price x 1bp, as gilts
_CONVEXITY_TOLERANCE = Decimal("1E-3")


def _inputs(case: dict[str, str]) -> production.TreasuryBondInputs:
    return production.inputs_from_dates(
        coupon_per_100=Decimal(case["coupon_pct"]),
        maturity_date=dt.date.fromisoformat(case["maturity_date"]),
        settlement_date=dt.date.fromisoformat(case["settlement_date"]),
    )


def _dirty(case: dict[str, str]) -> Decimal:
    inputs = _inputs(case)
    return Decimal(case["high_price_clean"]) + production.accrued_interest(inputs)


def test_corpus_v1_bytes_have_not_silently_changed() -> None:
    manifest = verify_corpus_integrity(CORPUS_DIR)
    assert manifest["version"] == "v1"
    assert len(CASES) == 12


def test_price_from_published_yield_matches_the_treasury_price() -> None:
    for case in CASES:
        inputs = _inputs(case)
        y = Decimal(case["high_yield_pct"]) / 100
        accrued = production.accrued_interest(inputs)
        for impl in (production, shadow):
            clean = impl.dirty_price_from_yield(inputs, y) - accrued
            assert abs(clean - Decimal(case["high_price_clean"])) < _PRICE_TOLERANCE, (
                impl.__name__,
                case["cusip"],
                case["settlement_date"],
            )


def test_yield_from_published_price_matches_the_treasury_yield() -> None:
    for case in CASES:
        inputs = _inputs(case)
        for impl in (production, shadow):
            y = impl.yield_from_price(inputs, _dirty(case)) * 100
            assert abs(y - Decimal(case["high_yield_pct"])) < _YIELD_TOLERANCE, (
                impl.__name__,
                case["cusip"],
            )


def test_accrued_interest_matches_the_treasury_figure() -> None:
    published = [c for c in CASES if c["accrued_interest_per_1000"]]
    assert published, "the corpus must hold reopenings with published accrued interest"
    for case in published:
        ours = production.accrued_interest(_inputs(case))
        theirs = Decimal(case["accrued_interest_per_1000"]) / 10
        assert abs(ours - theirs) < _ACCRUED_TOLERANCE, case["cusip"]


def test_analytic_and_finite_difference_risk_measures_agree() -> None:
    for case in CASES:
        inputs = _inputs(case)
        exact = production.compute_risk_metrics(inputs, _dirty(case))
        numeric = shadow.compute_risk_metrics(inputs, _dirty(case))
        assert abs(exact.modified_duration - numeric.modified_duration) < _DURATION_TOLERANCE
        assert abs(exact.macaulay_duration - numeric.macaulay_duration) < _DURATION_TOLERANCE
        assert abs(exact.dv01 - numeric.dv01) < _DV01_TOLERANCE, case["cusip"]
        assert abs(exact.convexity - numeric.convexity) < _CONVEXITY_TOLERANCE, case["cusip"]


def test_risk_measures_are_within_bounds_no_real_bond_breaks() -> None:
    by_term: dict[str, production.TreasuryRiskMetrics] = {}
    for case in CASES:
        inputs = _inputs(case)
        dirty = _dirty(case)
        metrics = production.compute_risk_metrics(inputs, dirty)
        years = (
            dt.date.fromisoformat(case["maturity_date"])
            - dt.date.fromisoformat(case["settlement_date"])
        ).days / Decimal("365.25") + Decimal("0.02")  # coupon periods vs days/365.25
        assert 0 < metrics.modified_duration < metrics.macaulay_duration <= years
        # DV01 is defined on the model price P(y), equal to `dirty` to the
        # solver's 1E-30 tolerance.
        assert abs(metrics.dv01 - metrics.modified_duration * dirty * Decimal("0.0001")) < Decimal(
            "1E-20"
        )
        assert metrics.convexity > 0
        by_term[case["label"]] = metrics
    two, thirty = by_term["original issue, 2-Year"], by_term["original issue, 30-Year"]
    assert thirty.modified_duration > 5 * two.modified_duration
    assert thirty.dv01 > two.dv01
