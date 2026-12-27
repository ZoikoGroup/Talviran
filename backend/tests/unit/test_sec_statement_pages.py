"""EDGAR statement pages into filing grids (plan item 2.7, INT-03.2; IX-06
on real filings). Fixtures are SEC's own rendered statements, captured
live on 2026-12-27 with the hidden concept-definition pop-ups removed
(the table itself is byte-for-byte as served): Apple's FY2025 10-K income
statement (US GAAP) and BP's 2025 20-F income statement (IFRS, with a
footnote column)."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

from app.modules.evidence.grids.edgar import (
    SOURCE_CLASS_SEC_FILING,
    StatementPageError,
    parse_filing_summary,
    parse_statement_page,
)
from app.modules.evidence.grids.extract import extract_grid
from app.modules.evidence.grids.model import (
    CellState,
    ColumnDefinition,
    GridDefinition,
    ParsedTable,
    RowDefinition,
    UnitKind,
)

_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
_AAPL = "sec_statement_aapl_0000320193-25-000079_R3.htm"
_BP = "sec_statement_bp_0000313807-26-000006_R2.htm"
_REVENUE = "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax"


def _page(name: str, file_name: str) -> ParsedTable:
    return parse_statement_page(
        (_FIXTURES / name).read_bytes(), document_version_id="dv", file_name=file_name
    )


def _grid(rows: tuple[RowDefinition, ...], *headers: str) -> GridDefinition:
    return GridDefinition(
        grid_id="g", version=1, document_version_ids=("dv",), rows=rows,
        columns=tuple(ColumnDefinition(f"c{i}", h, h) for i, h in enumerate(headers)),
        currency="USD", admissible_source_classes=(SOURCE_CLASS_SEC_FILING,),
    )


def test_the_filing_summary_lists_each_statement_page() -> None:
    pages = parse_filing_summary(
        (_FIXTURES / "sec_filingsummary_aapl_0000320193-25-000079.xml").read_bytes()
    )
    statements = [(p.file_name, p.short_name) for p in pages if p.category == "Statements"]
    assert statements[0] == ("R3.htm", "CONSOLIDATED STATEMENTS OF OPERATIONS")
    assert ("R5.htm", "CONSOLIDATED BALANCE SHEETS") in statements


def test_a_statement_page_keeps_its_scale_periods_concepts_and_locators() -> None:
    table = _page(_AAPL, "R3.htm")
    assert table.source_class == SOURCE_CLASS_SEC_FILING
    assert table.title == "CONSOLIDATED STATEMENTS OF OPERATIONS"
    assert table.header_text.endswith("shares in Thousands, $ in Millions")
    assert table.column_headers == (
        "12 Months Ended Sep. 27, 2025",
        "12 Months Ended Sep. 28, 2024",
        "12 Months Ended Sep. 30, 2023",
    )
    first = table.rows[0]
    assert (first.concept, first.label) == (_REVENUE, "Net sales")
    assert first.cells == ("$ 416,161", "$ 391,035", "$ 383,285")  # exactly as printed
    assert first.locator == {"file": "R3.htm", "row": 1}


def test_segment_rows_never_pose_as_the_total() -> None:
    """Products and Services repeat the total's concept and label; each
    carries its segment, so a grid bound to the total binds one row."""
    table = _page(_AAPL, "R3.htm")
    revenue_rows = [r for r in table.rows if r.concept and r.concept.startswith(_REVENUE)]
    assert [(r.concept, r.label) for r in revenue_rows] == [
        (_REVENUE, "Net sales"),
        (f"{_REVENUE}|srt:ProductOrServiceAxis=us-gaap:ProductMember", "Products - Net sales"),
        (f"{_REVENUE}|srt:ProductOrServiceAxis=us-gaap:ServiceMember", "Services - Net sales"),
    ]
    assert revenue_rows[1].locator["segment"] == "Products"


def test_a_real_filing_reads_into_verified_cells_with_the_right_scale() -> None:
    result = extract_grid(
        _grid(
            (
                RowDefinition("revenue", "Revenue", concepts=(_REVENUE,)),
                RowDefinition("eps", "Diluted EPS", unit_kind=UnitKind.PER_SHARE,
                              concepts=("us-gaap:EarningsPerShareDiluted",)),
                RowDefinition("shares", "Diluted shares", unit_kind=UnitKind.SHARES,
                              concepts=("us-gaap:WeightedAverageNumberOfDilutedSharesOutstanding",)),
                RowDefinition("other", "Other income", labels=("Other income/(expense), net",)),
            ),
            "12 Months Ended Sep. 27, 2025",
        ),
        _page(_AAPL, "R3.htm"),
        display_permitted=True,
    )
    values = {c.row_id: (c.state, c.value, c.unit) for c in result.cells}
    # The same revenue SEC's companyfacts gives for FY2025 (sec_companyfacts
    # fixture): two independent reads of one filing agree.
    assert values["revenue"] == (CellState.VERIFIED_EXTRACTION, Decimal("416161000000"), "USD")
    assert values["eps"] == (CellState.VERIFIED_EXTRACTION, Decimal("7.46"), "USD/share")
    assert values["shares"] == (CellState.VERIFIED_EXTRACTION, Decimal("15004697000"), "shares")
    assert values["other"] == (CellState.VERIFIED_EXTRACTION, Decimal("-321000000"), "USD")
    assert result.findings == ()


def test_a_footnote_column_belongs_to_the_label_and_its_note_is_kept() -> None:
    """BP's page has a column of footnote marks between label and periods:
    it never shifts a value into the wrong year."""
    table = _page(_BP, "R2.htm")
    assert table.column_headers[0] == "12 Months Ended Dec. 31, 2025"
    [profit] = [r for r in table.rows if r.concept == "ifrs-full:ProfitLoss"]
    assert profit.label == "Profit (loss) for the year [1]"
    assert profit.cells == ("1,295", "1,229", "15,880")
    assert table.footnotes == {"1": "See Note 32 for further information."}

    result = extract_grid(
        _grid((RowDefinition("profit", "Profit", concepts=("ifrs-full:ProfitLoss",)),),
              "12 Months Ended Dec. 31, 2025"),
        table, display_permitted=True,
    )
    [cell] = result.cells
    assert (cell.state, cell.value) == (CellState.VERIFIED_EXTRACTION, Decimal("1295000000"))
    assert cell.qualifications == ("[1] See Note 32 for further information.",)


def test_a_page_that_is_not_a_statement_is_refused() -> None:
    with pytest.raises(StatementPageError):
        parse_statement_page(
            b"<html><body><p>Request Rate Threshold Exceeded</p></body></html>",
            document_version_id="dv", file_name="R3.htm",
        )
    with pytest.raises(StatementPageError):
        parse_filing_summary(b"<html>Your Request Originates from an Undeclared Automated Tool")


def test_the_same_page_always_gives_the_same_table() -> None:
    assert _page(_AAPL, "R3.htm") == _page(_AAPL, "R3.htm")
