"""The grid contract (INT-03.2): GridDefinition, GridCell, ValidationFinding,
and the parsed-table shape extraction reads from.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from enum import StrEnum


class CellState(StrEnum):
    VERIFIED_EXTRACTION = "VERIFIED_EXTRACTION"
    NEEDS_REVIEW = "NEEDS_REVIEW"
    MISSING = "MISSING"
    CONFLICTED = "CONFLICTED"
    NOT_COMPARABLE = "NOT_COMPARABLE"
    RIGHTS_BLOCKED = "RIGHTS_BLOCKED"


class UnitKind(StrEnum):
    """What a row's numbers are, which decides whether the table's stated scale
    applies: a table "in millions, except per-share data" scales revenue but
    never earnings per share."""

    MONETARY = "MONETARY"
    PER_SHARE = "PER_SHARE"
    SHARES = "SHARES"
    PERCENT = "PERCENT"
    PURE = "PURE"


class Severity(StrEnum):
    INFO = "INFO"
    WARNING = "WARNING"
    ERROR = "ERROR"


# ---- the table extraction reads (one parsed statement from one document version)


@dataclass(frozen=True)
class TableRow:
    label: str
    cells: tuple[str, ...]
    # The filer's own machine identity for the row when the source gives one
    # (an XBRL concept on an EDGAR statement page); matched exactly, never fuzzily.
    concept: str | None = None
    # Where the row sits in the document, e.g. {"row": 3} or {"page": 41, "row": 7}.
    locator: dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class ParsedTable:
    document_version_id: str
    source_class: str  # e.g. "SEC_FILING", "COMPANIES_HOUSE_ACCOUNTS"
    title: str
    # Every header line as printed, e.g. ["CONSOLIDATED STATEMENTS OF OPERATIONS -
    # USD ($) shares in Thousands, $ in Millions"]; the scale is read from here.
    header_text: str
    column_headers: tuple[str, ...]
    rows: tuple[TableRow, ...]
    footnotes: dict[str, str] = field(default_factory=dict)  # mark -> footnote text
    locator: dict[str, object] = field(default_factory=dict)  # e.g. {"file": "R4.htm"}
    published_at: str | None = None


# ---- the definition


@dataclass(frozen=True)
class RowDefinition:
    row_id: str
    subject: str  # what the row is about, e.g. "Revenue"
    unit_kind: UnitKind = UnitKind.MONETARY
    concepts: tuple[str, ...] = ()  # exact concept matches, tried first
    labels: tuple[str, ...] = ()  # exact label matches (case and spacing ignored)


@dataclass(frozen=True)
class ColumnDefinition:
    column_id: str
    metric: str  # what the column measures, e.g. "Reported value, FY2026"
    period_header: str  # the column header that names this period, matched exactly
    period_start: str | None = None
    period_end: str | None = None


@dataclass(frozen=True)
class SumCheck:
    """total_row should equal the sum of part_rows (in each column). A mismatch is
    a finding; no cell is ever changed by it."""

    total_row: str
    part_rows: tuple[str, ...]


@dataclass(frozen=True)
class GridDefinition:
    grid_id: str
    version: int
    document_version_ids: tuple[str, ...]
    rows: tuple[RowDefinition, ...]
    columns: tuple[ColumnDefinition, ...]
    currency: str | None  # target currency; a table in another one is NOT_COMPARABLE
    admissible_source_classes: tuple[str, ...]
    as_of: str | None = None  # temporal context: the cutoff the grid is read at
    extraction_method: str = "deterministic-table-v1"
    checks: tuple[SumCheck, ...] = ()

    def fingerprint(self) -> str:
        """A stable hash of everything the definition binds, so a stored grid
        names exactly the definition it was read under."""
        payload = json.dumps(asdict(self), sort_keys=True, default=str)
        return hashlib.sha256(payload.encode()).hexdigest()


# ---- the output


@dataclass(frozen=True)
class GridCell:
    row_id: str
    column_id: str
    state: CellState
    value: Decimal | None  # normalised (scale applied, sign applied); None unless read
    original_text: str | None  # exactly as printed in the source cell
    unit: str | None  # e.g. "USD", "USD/share", "shares", "%"
    source_scale: str | None  # the scale as the table printed it, e.g. "$ in Millions"
    multiplier: Decimal | None
    period_end: str | None
    locator: dict[str, object] | None
    document_version_id: str | None
    parser_version: str
    qualifications: tuple[str, ...] = ()  # footnote text attached to the cell, kept whole


@dataclass(frozen=True)
class ValidationFinding:
    row_id: str
    column_id: str
    rule: str
    severity: Severity
    observed: str | None
    expected: str | None
    disposition: str  # what happened to the cell, e.g. "Routed to review; value withheld"
    reviewer_required: bool = False


@dataclass(frozen=True)
class GridResult:
    grid_id: str
    grid_version: int
    definition_fingerprint: str
    document_version_id: str | None
    parser_version: str
    cells: tuple[GridCell, ...]
    findings: tuple[ValidationFinding, ...]

    def cell(self, row_id: str, column_id: str) -> GridCell:
        for c in self.cells:
            if c.row_id == row_id and c.column_id == column_id:
                return c
        raise KeyError((row_id, column_id))
