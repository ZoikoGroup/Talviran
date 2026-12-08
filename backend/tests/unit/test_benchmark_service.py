"""benchmark_service's formatting is the one spelling Home, Markets,
Watchlists and Compare all show (G03, live 2026-12-08: the UK 10Y read
5.162932% on Home and 4.216% on Markets)."""

import datetime as dt
from decimal import Decimal

from app.modules.market import benchmark_service as bs
from app.modules.market.pipeline.curve_ingest import curve_point_subject_id
from app.modules.market.pipeline.fx_ingest import fx_pair_subject_id
from app.modules.market.pipeline.treasury_curve_ingest import treasury_curve_point_subject_id


def _quote(value: str, previous: str | None, unit: str = bs.UNIT_PERCENT) -> bs.BenchmarkQuote:
    return bs.BenchmarkQuote(
        symbol="UK 10Y Gilt",
        value=Decimal(value),
        unit=unit,
        as_of=dt.date(2026, 12, 4),
        freshness="CURRENT",
        source="Bank of England nominal spot curve",
        previous_value=Decimal(previous) if previous is not None else None,
        previous_as_of=dt.date(2026, 12, 3) if previous is not None else None,
    )


def test_yields_show_three_decimals_and_a_percent_sign() -> None:
    assert bs.format_benchmark_value(Decimal("5.162932"), bs.UNIT_PERCENT) == "5.163%"
    assert bs.format_benchmark_value(Decimal("4.123"), bs.UNIT_PERCENT) == "4.123%"


def test_rates_show_four_decimals() -> None:
    assert bs.format_benchmark_value(Decimal("1.29841"), bs.UNIT_RATE) == "1.2984"


def test_a_yield_change_is_in_basis_points() -> None:
    assert bs.format_benchmark_change(_quote("4.10", "4.00")) == "▲ 10.0 bps"
    assert bs.format_benchmark_change(_quote("4.00", "4.10")) == "▼ 10.0 bps"


def test_a_rate_change_is_in_rate_units() -> None:
    assert bs.format_benchmark_change(_quote("1.2984", "1.2950", bs.UNIT_RATE)) == "▲ 0.0034"


def test_no_earlier_day_means_no_change_not_zero() -> None:
    assert bs.format_benchmark_change(_quote("4.10", None)) is None


def test_symbols_map_to_the_subjects_ingestion_writes() -> None:
    by = bs.BENCHMARKS_BY_SYMBOL
    assert by["UK 10Y Gilt"].subject_id == curve_point_subject_id(Decimal("10"))
    assert by["UK 2Y Gilt"].subject_id == curve_point_subject_id(Decimal("2"))
    assert by["US 10Y Treasury"].subject_id == treasury_curve_point_subject_id("BC_10YEAR")
    assert by["US 20Y Treasury"].subject_id == treasury_curve_point_subject_id("BC_20YEAR")
    assert by["GBP/USD"].subject_id == fx_pair_subject_id("GBP", "USD")


def test_every_catalog_live_benchmark_is_served() -> None:
    # Frontend data/globalAssets.ts VERIFIED_LIVE_SYMBOLS, minus the five
    # equities /market/quotes serves.
    assert set(bs.BENCHMARKS_BY_SYMBOL) == {
        "UK 2Y Gilt", "UK 5Y Gilt", "UK 10Y Gilt", "UK 30Y Gilt",
        "US 2Y Treasury", "US 5Y Treasury", "US 10Y Treasury", "US 20Y Treasury",
        "US 30Y Treasury", "GBP/USD",
    }
