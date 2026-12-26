"""extract_grid: one bound table in, one GridResult out, deterministically.

Binding is exact, never fuzzy (the same doctrine as identity resolution): a row
binds by the filer's concept, else by its printed label; a column binds by its
printed period header, never by position, so a shifted or reordered column can
never silently put one year's number under another year.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from app.modules.evidence.grids.cells import (
    CellReading,
    ReadKind,
    TableScale,
    read_cell,
    read_scale,
    split_marks,
)
from app.modules.evidence.grids.model import (
    CellState,
    ColumnDefinition,
    GridCell,
    GridDefinition,
    GridResult,
    ParsedTable,
    RowDefinition,
    Severity,
    TableRow,
    UnitKind,
    ValidationFinding,
)

PARSER_VERSION = "grid-table-1.0.0"

_SYMBOL_CURRENCY = {"$": "USD", "£": "GBP", "€": "EUR"}


class GridBindingError(ValueError):
    """The table is not one the definition admits (wrong document version or
    source class). Nothing is extracted from it."""


def _norm(text: str) -> str:
    return " ".join(text.split()).casefold().rstrip(":").strip()


@dataclass(frozen=True)
class _Hit:
    row: TableRow
    index: int
    text: str
    reading: CellReading
    label_marks: tuple[str, ...]


def _rows_for(
    definition: RowDefinition, table: ParsedTable
) -> list[tuple[TableRow, tuple[str, ...]]]:
    by_concept = [r for r in table.rows if r.concept and r.concept in definition.concepts]
    if by_concept:
        return [(r, split_marks(r.label)[1]) for r in by_concept]
    wanted = {_norm(label) for label in definition.labels}
    out = []
    for r in table.rows:
        label, marks = split_marks(r.label)
        if _norm(label) in wanted:
            out.append((r, marks))
    return out


def _columns_for(column: ColumnDefinition, table: ParsedTable) -> list[int]:
    wanted = _norm(column.period_header)
    return [i for i, h in enumerate(table.column_headers) if _norm(h) == wanted]


def extract_grid(
    definition: GridDefinition,
    table: ParsedTable,
    *,
    display_permitted: bool,
) -> GridResult:
    if table.document_version_id not in definition.document_version_ids:
        raise GridBindingError(
            f"document version {table.document_version_id}"
            f" is not bound by grid {definition.grid_id}"
        )
    if table.source_class not in definition.admissible_source_classes:
        raise GridBindingError(
            f"source class {table.source_class} is not admissible for grid {definition.grid_id}"
        )

    scale = read_scale(f"{table.title} {table.header_text}")
    cells: list[GridCell] = []
    findings: list[ValidationFinding] = []

    for row_def in definition.rows:
        rows = _rows_for(row_def, table)
        for col_def in definition.columns:
            cell, cell_findings = _extract_cell(
                definition, table, scale, row_def, col_def, rows, display_permitted
            )
            cells.append(cell)
            findings.extend(cell_findings)

    if display_permitted:
        findings.extend(_sum_checks(definition, cells))

    return GridResult(
        grid_id=definition.grid_id,
        grid_version=definition.version,
        definition_fingerprint=definition.fingerprint(),
        document_version_id=table.document_version_id,
        parser_version=PARSER_VERSION,
        cells=tuple(cells),
        findings=tuple(findings),
    )


def _extract_cell(
    definition: GridDefinition,
    table: ParsedTable,
    scale: TableScale,
    row_def: RowDefinition,
    col_def: ColumnDefinition,
    rows: list[tuple[TableRow, tuple[str, ...]]],
    display_permitted: bool,
) -> tuple[GridCell, list[ValidationFinding]]:
    findings: list[ValidationFinding] = []

    def finding(
        rule: str,
        severity: Severity,
        observed: str | None,
        expected: str | None,
        disposition: str,
        reviewer: bool = False,
    ) -> None:
        findings.append(
            ValidationFinding(
                row_def.row_id,
                col_def.column_id,
                rule,
                severity,
                observed,
                expected,
                disposition,
                reviewer,
            )
        )

    def cell(
        state: CellState,
        *,
        value: Decimal | None = None,
        hit: _Hit | None = None,
        qualifications: tuple[str, ...] = (),
    ) -> tuple[GridCell, list[ValidationFinding]]:
        locator: dict[str, object] | None = None
        if hit is not None:
            locator = {
                **table.locator,
                **hit.row.locator,
                "row_label": hit.row.label,
                "column": hit.index,
                "column_header": table.column_headers[hit.index],
            }
        blocked = state is CellState.RIGHTS_BLOCKED
        return GridCell(
            row_id=row_def.row_id,
            column_id=col_def.column_id,
            state=state,
            value=None if blocked else value,
            original_text=None if blocked or hit is None else hit.text,
            unit=scale.unit_for(row_def.unit_kind),
            source_scale=scale.label,
            multiplier=scale.multiplier_for(row_def.unit_kind),
            period_end=col_def.period_end,
            locator=locator,
            document_version_id=table.document_version_id,
            parser_version=PARSER_VERSION,
            qualifications=() if blocked else qualifications,
        ), findings

    columns = _columns_for(col_def, table)
    if not columns:
        finding(
            "COLUMN_NOT_FOUND",
            Severity.WARNING,
            None,
            col_def.period_header,
            "No column carries this period header; the cell is missing, not zero.",
        )
        return cell(CellState.MISSING)
    if not rows:
        finding(
            "ROW_NOT_FOUND",
            Severity.WARNING,
            None,
            row_def.subject,
            "No row matches this subject exactly; the cell is missing, not zero.",
        )
        return cell(CellState.MISSING)

    hits: list[_Hit] = []
    for row, label_marks in rows:
        if len(row.cells) != len(table.column_headers):
            first = _Hit(row, columns[0], "", read_cell(""), label_marks)
            if not display_permitted:
                return cell(CellState.RIGHTS_BLOCKED, hit=first)
            finding(
                "COLUMN_MISALIGNED",
                Severity.ERROR,
                f"{len(row.cells)} cells",
                f"{len(table.column_headers)} column headers",
                "The row does not line up with the headers; routed to review, no value read.",
                True,
            )
            return cell(CellState.NEEDS_REVIEW, hit=first)
        for index in columns:
            text = row.cells[index]
            hits.append(_Hit(row, index, text, read_cell(text), label_marks))

    hit = hits[0]
    if not display_permitted:
        return cell(CellState.RIGHTS_BLOCKED, hit=hit)

    values = {(h.reading.kind, h.reading.magnitude, h.reading.negative) for h in hits}
    if len(values) > 1:
        finding(
            "CONFLICTING_READINGS",
            Severity.ERROR,
            "; ".join(h.text for h in hits),
            None,
            "More than one matching cell, with different values; none is chosen.",
            True,
        )
        return cell(CellState.CONFLICTED, hit=hit)

    marks = hit.label_marks + hit.reading.footnote_marks
    qualifications = []
    for mark in marks:
        note = table.footnotes.get(mark)
        if note is None:
            finding(
                "FOOTNOTE_NOT_FOUND",
                Severity.WARNING,
                mark,
                None,
                "The cell carries a footnote mark with no footnote text in the table;"
                " kept as printed.",
            )
            qualifications.append(f"[{mark}]")
        else:
            qualifications.append(f"[{mark}] {note}")
    if qualifications:
        finding(
            "QUALIFIED_BY_FOOTNOTE",
            Severity.INFO,
            ", ".join(marks),
            None,
            "The footnote is kept with the value.",
        )
    quals = tuple(qualifications)

    reading = hit.reading
    if reading.kind is ReadKind.EMPTY:
        return cell(CellState.MISSING, hit=hit, qualifications=quals)
    if reading.kind is ReadKind.AMBIGUOUS:
        finding(
            "OCR_AMBIGUOUS",
            Severity.ERROR,
            hit.text,
            reading.possible_reading,
            "A character only looks like a digit; routed to review, not corrected.",
            True,
        )
        return cell(CellState.NEEDS_REVIEW, hit=hit, qualifications=quals)
    if reading.kind is ReadKind.UNREADABLE:
        finding(
            "UNREADABLE_VALUE",
            Severity.ERROR,
            hit.text,
            None,
            "The cell is not a number as printed; routed to review.",
            True,
        )
        return cell(CellState.NEEDS_REVIEW, hit=hit, qualifications=quals)

    if row_def.unit_kind is UnitKind.MONETARY:
        if definition.currency and scale.currency and scale.currency != definition.currency:
            finding(
                "CURRENCY_NOT_COMPARABLE",
                Severity.WARNING,
                scale.currency,
                definition.currency,
                "The table is in another currency; no conversion is made.",
            )
            return cell(CellState.NOT_COMPARABLE, hit=hit, qualifications=quals)
        cell_currency = _SYMBOL_CURRENCY.get(reading.currency_symbol or "")
        if scale.currency_ambiguous or (
            cell_currency and scale.currency and cell_currency != scale.currency
        ):
            finding(
                "CURRENCY_AMBIGUOUS",
                Severity.ERROR,
                cell_currency or "several",
                scale.currency,
                "The currency is not certain; routed to review.",
                True,
            )
            return cell(CellState.NEEDS_REVIEW, hit=hit, qualifications=quals)
    if reading.percent != (row_def.unit_kind is UnitKind.PERCENT):
        finding(
            "UNIT_MISMATCH",
            Severity.ERROR,
            hit.text,
            row_def.unit_kind.value,
            "The printed unit does not match the row's unit; routed to review.",
            True,
        )
        return cell(CellState.NEEDS_REVIEW, hit=hit, qualifications=quals)

    assert reading.magnitude is not None
    value = reading.magnitude * scale.multiplier_for(row_def.unit_kind)
    if reading.negative:
        value = -value
    return cell(CellState.VERIFIED_EXTRACTION, value=value, hit=hit, qualifications=quals)


def _sum_checks(definition: GridDefinition, cells: list[GridCell]) -> list[ValidationFinding]:
    """Flag a total that does not equal its parts. The tolerance is one printed
    unit per part, since every printed figure is already rounded. Nothing is changed."""
    by_key = {(c.row_id, c.column_id): c for c in cells}
    out: list[ValidationFinding] = []
    for check in definition.checks:
        for col in definition.columns:
            total = by_key.get((check.total_row, col.column_id))
            parts = [by_key.get((p, col.column_id)) for p in check.part_rows]
            if (
                total is None
                or total.state is not CellState.VERIFIED_EXTRACTION
                or total.value is None
            ):
                continue
            if any(
                p is None or p.state is not CellState.VERIFIED_EXTRACTION or p.value is None
                for p in parts
            ):
                continue
            summed = sum((p.value for p in parts if p and p.value is not None), Decimal(0))
            tolerance = len(parts) * (total.multiplier or Decimal(1))
            if abs(summed - total.value) > tolerance:
                out.append(
                    ValidationFinding(
                        check.total_row,
                        col.column_id,
                        "ARITHMETIC_INCONSISTENT",
                        Severity.WARNING,
                        observed=str(total.value),
                        expected=str(summed),
                        disposition=(
                            "The parts do not add up to the printed total;"
                            " both are kept as printed."
                        ),
                        reviewer_required=True,
                    )
                )
    return out
