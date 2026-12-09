"""FIN-001's golden-test gate for gilt_model_risk_metrics_v1 (gilt duration,
DV01 and convexity from the curve-based model price, labelled a model
estimate) - golden/v1/corpus.json.

The exact check: on a flat curve at rate y, gilt_price_from_curve_v1's model
price equals the DMO price at yield y (its own golden test proves that), so
this spec must recover yield y and reproduce the approved
gilt_risk_metrics_v1 measures at y. Then the shadow (secant solve over the
independent shadow price, finite-difference measures) must agree, and on a
sloped curve the measures must stay within bounds no real bond breaks.
"""

import datetime as dt
import json
from decimal import Decimal
from pathlib import Path

from app.modules.calculation.golden_manifest import verify_corpus_integrity
from app.modules.calculation.specs.gilt_model_risk_metrics_v1 import (
    implementation as production,
)
from app.modules.calculation.specs.gilt_model_risk_metrics_v1 import (
    shadow_implementation as shadow,
)
from app.modules.calculation.specs.gilt_price_from_curve_v1.implementation import (
    CurvePoint,
    model_implied_price,
)
from app.modules.calculation.specs.gilt_risk_metrics_v1.implementation import (
    compute_risk_metrics as approved_risk_metrics,
)

CORPUS_DIR = (
    Path(__file__).resolve().parents[2]
    / "app"
    / "modules"
    / "calculation"
    / "specs"
    / "gilt_model_risk_metrics_v1"
    / "golden"
    / "v1"
)
CASES = json.loads((CORPUS_DIR / "corpus.json").read_text(encoding="utf-8"))["cases"]

# "Exactly", to the approved DMO yield solver's own precision: its bisection
# stops near 1E-15 in yield, so measures recomputed at the solved yield
# agree with those at y to about 1E-12.
_YIELD_EXACT = Decimal("1E-14")
_EXACT = Decimal("1E-10")
# Finite-difference truncation at a 1bp bump, as gilt_risk_metrics_v1's own
# golden test allows.
_DURATION_TOLERANCE = Decimal("1E-4")
_DV01_TOLERANCE = Decimal("1E-6")
# Relative: the shadow's 1bp second difference has truncation error that
# grows with convexity itself (~1.4e-3 on the 2073 gilt, convexity ~900;
# production there matches a 1e-7 bump to 1e-9).
_CONVEXITY_RELATIVE_TOLERANCE = Decimal("1E-5")


def _curve(points: list[tuple[str, str]]) -> list[CurvePoint]:
    return [CurvePoint(tenor_years=Decimal(t), spot_rate_pct=Decimal(r)) for t, r in points]


def _flat(rate_pct: Decimal) -> list[CurvePoint]:
    return _curve([(str(t), str(rate_pct)) for t in ("0.5", "1", "5", "10", "20", "30", "40")])


def _case_dates(case: dict[str, str]) -> tuple[Decimal, dt.date, dt.date]:
    return (
        Decimal(case["coupon_pct"]),
        dt.date.fromisoformat(case["maturity_date"]),
        dt.date.fromisoformat(case["settlement_date"]),
    )


def _model_clean(case: dict[str, str], curve: list[CurvePoint]) -> Decimal:
    coupon, maturity, settlement = _case_dates(case)
    return model_implied_price(
        coupon_per_100=coupon, maturity_date=maturity, settlement_date=settlement, curve=curve
    ).clean_price


def test_corpus_v1_bytes_have_not_silently_changed() -> None:
    assert verify_corpus_integrity(CORPUS_DIR)["version"] == "v1"
    assert len(CASES) == 6


def test_flat_curve_reproduces_the_approved_gilt_risk_metrics_at_that_yield() -> None:
    for case in CASES:
        coupon, maturity, settlement = _case_dates(case)
        rate = Decimal(case["flat_curve_rate_pct"])
        result = production.compute_model_risk_metrics(
            coupon_per_100=coupon,
            maturity_date=maturity,
            settlement_date=settlement,
            model_clean_price=_model_clean(case, _flat(rate)),
        )
        assert abs(result.yield_decimal - rate / 100) < _YIELD_EXACT, case["isin"]
        expected = approved_risk_metrics(result.inputs, rate / 100)
        assert abs(result.metrics.modified_duration - expected.modified_duration) < _EXACT
        assert abs(result.metrics.macaulay_duration - expected.macaulay_duration) < _EXACT
        assert abs(result.metrics.dv01 - expected.dv01) < _EXACT
        assert abs(result.metrics.convexity - expected.convexity) < _EXACT


def test_shadow_agrees_on_flat_and_sloped_curves() -> None:
    sloped = _curve(
        [("0.5", "3.9"), ("2", "3.8"), ("5", "4.0"), ("10", "4.5"), ("30", "5.1"), ("40", "4.9")]
    )
    for case in CASES:
        coupon, maturity, settlement = _case_dates(case)
        for curve in (_flat(Decimal(case["flat_curve_rate_pct"])), sloped):
            clean = _model_clean(case, curve)
            exact = production.compute_model_risk_metrics(
                coupon_per_100=coupon,
                maturity_date=maturity,
                settlement_date=settlement,
                model_clean_price=clean,
            )
            y, numeric = shadow.compute_model_risk_metrics(
                coupon_per_100=coupon,
                maturity_date=maturity,
                settlement_date=settlement,
                model_clean_price=clean,
            )
            assert abs(exact.yield_decimal - y) < _YIELD_EXACT, case["isin"]
            m = exact.metrics
            assert abs(m.modified_duration - numeric.modified_duration) < _DURATION_TOLERANCE
            assert abs(m.dv01 - numeric.dv01) < _DV01_TOLERANCE, case["isin"]
            assert (
                abs(m.convexity - numeric.convexity) < _CONVEXITY_RELATIVE_TOLERANCE * m.convexity
            ), case["isin"]


def test_measures_stay_within_bounds_no_real_bond_breaks() -> None:
    for case in CASES:
        coupon, maturity, settlement = _case_dates(case)
        result = production.compute_model_risk_metrics(
            coupon_per_100=coupon,
            maturity_date=maturity,
            settlement_date=settlement,
            model_clean_price=_model_clean(case, _flat(Decimal("4.5"))),
        )
        # Bond math counts time in coupon periods, not days/365.25; allow
        # that difference (a few days) when bounding by time to maturity.
        years = Decimal((maturity - settlement).days) / Decimal("365.25") + Decimal("0.02")
        m = result.metrics
        assert 0 < m.modified_duration < m.macaulay_duration <= years, case["isin"]
        assert m.dv01 > 0 and m.convexity > 0
