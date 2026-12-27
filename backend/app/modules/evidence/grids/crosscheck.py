"""Cross-checks the figures Talvrin holds from SEC's companyfacts API against
the same filing's printed statement page (TAL-DATA-REG-003 independent
reconciliation; plan items 2.7 and 5.1).

The two are separate SEC products - companyfacts is SEC's aggregation of
every filing's XBRL, a statement page is SEC's rendering of one filing -
read by separate code paths here (sec_company_facts/mapping.py vs
grids/edgar.py + extract_grid). Both come from the filer's XBRL, so a
DIFFERS is not a filer error: it means one of the two reads picked a
different period, unit, concept or scale, or the figure was restated after
this filing. Either way it is shown, never resolved by picking one.

Pure: a figure is matched to the row with exactly its concept (never a
segment row) and to the column whose printed period ends on its period end
(a flow under "12 Months Ended", a balance under its date alone); the cell is read by the
grid's own extract_grid, scale and per-share rules included.
"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

from app.modules.evidence.grids.extract import extract_grid
from app.modules.evidence.grids.model import (
    CellState,
    ColumnDefinition,
    GridDefinition,
    ParsedTable,
    RowDefinition,
    UnitKind,
)

_MONTHS = {
    m: i for i, m in enumerate(
        ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"),
        start=1,
    )
}
_HEADER_DATE = re.compile(r"\b([A-Z][a-z]{2})\.? (\d{1,2}), (\d{4})$")
_ANNUAL = "12 Months Ended"


class CrossCheckOutcome(StrEnum):
    AGREES = "AGREES"
    DIFFERS = "DIFFERS"
    #: The page has the period but no total row with this concept, or the
    #: printed cell could not be read as a verified number.
    NOT_ON_PAGE = "NOT_ON_PAGE"


@dataclass(frozen=True)
class HeldFigure:
    """One figure as Talvrin holds it (an accepted fact's value)."""

    metric_id: str
    concept: str  # "us-gaap:NetIncomeLoss"
    period_start: dt.date | None  # None for an instant (a year-end balance)
    period_end: dt.date
    value: Decimal
    unit: str  # "USD", "EUR", "USD/shares"


@dataclass(frozen=True)
class CrossCheck:
    figure: HeldFigure
    outcome: CrossCheckOutcome
    page_value: Decimal | None
    page_text: str | None
    locator: dict[str, object] | None


def header_end_date(header: str) -> dt.date | None:
    m = _HEADER_DATE.search(header)
    if m is None or m.group(1) not in _MONTHS:
        return None
    return dt.date(int(m.group(3)), _MONTHS[m.group(1)], int(m.group(2)))


def _column_for(table: ParsedTable, figure: HeldFigure) -> str | None:
    for header in table.column_headers:
        if header_end_date(header) != figure.period_end:
            continue
        if figure.period_start is not None and not header.startswith(_ANNUAL):
            continue  # a year's flow is printed under "12 Months Ended"
        if figure.period_start is None and "Months Ended" in header:
            continue  # a balance is printed under its date alone
        return header
    return None


def crosscheck(table: ParsedTable, figures: list[HeldFigure]) -> list[CrossCheck]:
    """One result per figure whose period the page prints; figures for
    periods the page does not cover are left out (nothing to compare)."""
    out: list[CrossCheck] = []
    for figure in figures:
        header = _column_for(table, figure)
        if header is None:
            continue
        per_share = "/" in figure.unit
        definition = GridDefinition(
            grid_id="sec-crosscheck", version=1,
            document_version_ids=(table.document_version_id,),
            rows=(
                RowDefinition(
                    "figure", figure.metric_id,
                    unit_kind=UnitKind.PER_SHARE if per_share else UnitKind.MONETARY,
                    concepts=(figure.concept,),
                ),
            ),
            columns=(ColumnDefinition("period", figure.metric_id, header),),
            currency=figure.unit.split("/")[0],
            admissible_source_classes=(table.source_class,),
        )
        [cell] = extract_grid(definition, table, display_permitted=True).cells
        if cell.state is not CellState.VERIFIED_EXTRACTION or cell.value is None:
            out.append(CrossCheck(figure, CrossCheckOutcome.NOT_ON_PAGE, None,
                                  cell.original_text, cell.locator))
            continue
        outcome = (
            CrossCheckOutcome.AGREES if cell.value == figure.value else CrossCheckOutcome.DIFFERS
        )
        out.append(CrossCheck(figure, outcome, cell.value, cell.original_text, cell.locator))
    return out
