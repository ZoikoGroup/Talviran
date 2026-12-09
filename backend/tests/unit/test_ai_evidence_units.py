"""Bond risk figures reach the AI with their units (a local check on
2026-12-09 saw a 7.42-year duration written as "7.4169 days")."""

from app.modules.ai_gateway.evidence_path import _render_item
from app.modules.evidence.service import EvidenceItem


def _item(metric_id: str) -> EvidenceItem:
    return EvidenceItem(
        kind="CALCULATION",
        subject_type="INSTRUMENT",
        metric_id=metric_id,
        value={"outputs": {"modified_duration": "7.416947", "dv01": "0.07068340"}},
        basis="MODEL_IMPLIED",
        as_of="2026-12-07",
    )


def test_gilt_model_figures_carry_units_and_the_model_estimate_label() -> None:
    line = _render_item(1, _item("GILT_MODEL_RISK_METRICS"))
    assert "durations in years" in line
    assert "per GBP 100 nominal" in line
    assert "MODEL ESTIMATE" in line


def test_treasury_figures_carry_dollar_units() -> None:
    line = _render_item(2, _item("TREASURY_RISK_METRICS"))
    assert "per USD 100 face value" in line and "durations in years" in line


def test_other_metrics_render_as_before() -> None:
    line = _render_item(3, _item("EQUITY_EOD_PRICE"))
    assert "Units:" not in line
