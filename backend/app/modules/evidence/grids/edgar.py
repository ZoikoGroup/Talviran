"""SEC EDGAR statement pages into ParsedTable (plan item 2.7, INT-03.2).

EDGAR renders each XBRL financial statement of a filing as its own page
(R2.htm, R3.htm...), listed with its name and category in the filing's
FilingSummary.xml. A statement page is one table: a title cell that states
the currency and scale ("CONSOLIDATED STATEMENTS OF OPERATIONS - USD ($)
shares in Thousands, $ in Millions"), one or two header rows naming each
period ("12 Months Ended" over "Sep. 27, 2025"), and one row per line item,
each carrying the filer's XBRL concept. Footnotes, when the filer gives
any, sit in a table below, keyed by their printed mark ("[1]").

Pure and deterministic: bytes in, the same ParsedTable out. Nothing is
inferred - a column header is exactly the printed period words joined top
to bottom, a cell is exactly its printed text (marks split off by the
grid's own reader), and a page that is not a statement table is refused.
The page text is data, never an instruction.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from html.parser import HTMLParser

from app.modules.evidence.grids.model import ParsedTable, TableRow

SOURCE_CLASS_SEC_FILING = "SEC_FILING"


class StatementPageError(ValueError):
    """The bytes are not an EDGAR statement page this reader understands."""


@dataclass(frozen=True)
class StatementPage:
    file_name: str  # e.g. "R3.htm"
    short_name: str  # e.g. "CONSOLIDATED STATEMENTS OF OPERATIONS"
    category: str  # e.g. "Statements"


def _tag(block: str, name: str) -> str:
    m = re.search(rf"<{name}>(.*?)</{name}>", block, re.S)
    return " ".join(m.group(1).split()) if m else ""


def parse_filing_summary(raw: bytes) -> list[StatementPage]:
    """Every report the filing lists, in its own order."""
    text = raw.decode("utf-8", errors="replace")
    if "<FilingSummary>" not in text:
        raise StatementPageError("not an EDGAR FilingSummary.xml")
    return [
        StatementPage(_tag(b, "HtmlFileName"), _tag(b, "ShortName"), _tag(b, "MenuCategory"))
        for b in re.findall(r"<Report instance.*?</Report>", text, re.S)
        if _tag(b, "HtmlFileName")
    ]


def _concept(ref: str) -> str:
    """'us-gaap_Revenues' -> 'us-gaap:Revenues'; an axis member
    'srt_ProductOrServiceAxis=us-gaap_ProductMember' keeps both halves."""
    return "=".join(re.sub(r"^([A-Za-z0-9-]+)_", r"\1:", part) for part in ref.split("="))


@dataclass
class _Cell:
    tag: str
    classes: tuple[str, ...]
    colspan: int
    text: list[str] = field(default_factory=list)
    concept: str | None = None

    @property
    def value(self) -> str:
        return " ".join("".join(self.text).replace("\xa0", " ").split())


class _ReportParser(HTMLParser):
    """Collects the rows of the first table.report and of every footnote
    table, as cells with their printed text."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.report: list[list[_Cell]] = []
        self.report_row_classes: list[tuple[str, ...]] = []
        self.footnotes: list[list[_Cell]] = []
        self._target: list[list[_Cell]] | None = None
        self._depth = 0  # table nesting inside the current target
        self._row: list[_Cell] | None = None
        self._row_classes: tuple[str, ...] = ()
        self._cell: _Cell | None = None
        self._seen_report = False
        # The footnote table sits inside the report table; while it is open
        # the report's place is kept here and restored when it closes.
        self._saved: tuple[list[list[_Cell]] | None, int, list[_Cell] | None,
                           tuple[str, ...], _Cell | None] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k: v or "" for k, v in attrs}
        classes = tuple(a.get("class", "").split())
        if tag == "table":
            if "outerFootnotes" in classes and self._saved is None:
                self._saved = (
                    self._target, self._depth, self._row, self._row_classes, self._cell
                )
                self._target, self._depth, self._row, self._cell = self.footnotes, 0, None, None
            elif self._target is not None:
                self._depth += 1
            elif "report" in classes and not self._seen_report:
                self._target, self._depth, self._seen_report = self.report, 0, True
            return
        if self._target is None or self._depth:
            return
        if tag == "tr":
            self._row, self._row_classes = [], classes
        elif tag in ("td", "th") and self._row is not None:
            span = a.get("colspan", "1")
            self._cell = _Cell(tag, classes, int(span) if span.isdigit() else 1)
            self._row.append(self._cell)
        elif tag == "br" and self._cell is not None:
            self._cell.text.append(" ")
        elif tag == "a" and self._cell is not None:
            m = re.search(r"defref_([^']+)'", a.get("onclick", ""))
            if m and self._cell.concept is None:
                self._cell.concept = _concept(m.group(1))

    def handle_endtag(self, tag: str) -> None:
        if self._target is None:
            return
        if tag == "table":
            if self._depth:
                self._depth -= 1
            elif self._target is self.footnotes and self._saved is not None:
                (self._target, self._depth, self._row, self._row_classes,
                 self._cell) = self._saved
                self._saved = None
            else:
                self._target = None
            return
        if self._depth:
            return
        if tag in ("td", "th"):
            self._cell = None
        elif tag == "tr" and self._row is not None:
            if self._row:
                self._target.append(self._row)
                if self._target is self.report:
                    self.report_row_classes.append(self._row_classes)
            self._row = None

    def handle_data(self, data: str) -> None:
        if self._cell is not None and self._target is not None and not self._depth:
            self._cell.text.append(data)


def _column_headers(header_rows: list[list[_Cell]], width: int) -> tuple[str, ...]:
    """Each value column's printed period words, top row first: a header
    cell spanning n columns names each of them."""
    names: list[list[str]] = [[] for _ in range(width)]
    for row in header_rows:
        col = 0
        for cell in row:
            if "tl" in cell.classes:
                continue
            for i in range(col, min(col + cell.colspan, width)):
                if cell.value:
                    names[i].append(cell.value)
            col += cell.colspan
    return tuple(" ".join(n) for n in names)


def parse_statement_page(
    raw: bytes,
    *,
    document_version_id: str,
    file_name: str,
    url: str | None = None,
    published_at: str | None = None,
) -> ParsedTable:
    text = raw.decode("utf-8", errors="replace")
    parser = _ReportParser()
    parser.feed(text)
    parser.close()
    rows = parser.report
    if not rows or not any("tl" in c.classes for c in rows[0]):
        raise StatementPageError(f"{file_name} has no EDGAR statement table")

    header_rows = [r for r in rows if all(c.tag == "th" for c in r)]
    body = [
        (r, classes)
        for r, classes in zip(rows, parser.report_row_classes, strict=True)
        if r and r[0].tag == "td" and "pl" in r[0].classes
    ]
    title_cell = next(c for c in rows[0] if "tl" in c.classes)
    # The title cell spans the label columns: the label, and on some
    # filings a column holding the row's footnote mark ("[1]"), which
    # belongs to the label, never to a period.
    lead = title_cell.colspan
    width = max((len(r) - lead for r, _ in body), default=0)
    if width == 0:
        raise StatementPageError(f"{file_name} has no line items")

    # A segment heading row (class "rh", e.g. "Products", an axis member)
    # opens a breakdown whose rows repeat the total's concept and label.
    # Those rows carry the segment in both - the member after "|" in the
    # concept, the printed heading before " - " in the label - so a grid
    # bound to the total never also binds a segment's figure.
    table_rows: list[TableRow] = []
    segment: tuple[str, str | None] | None = None
    for n, (r, classes) in enumerate(body, start=1):
        label = " ".join(c.value for c in r[:lead] if c.value)
        concept = r[0].concept
        if "rh" in classes:
            segment = (label, concept)
        locator: dict[str, object] = {"file": file_name, "row": n}
        if segment is not None and "rh" not in classes:
            label = f"{segment[0]} - {label}"
            concept = f"{concept}|{segment[1]}" if concept and segment[1] else None
            locator["segment"] = segment[0]
        table_rows.append(
            TableRow(
                label=label,
                cells=tuple(c.value for c in r[lead : lead + width]),
                concept=concept,
                locator=locator,
            )
        )
    footnotes: dict[str, str] = {}
    for r in parser.footnotes:
        mark = re.fullmatch(r"\[(\d+)\]", r[0].value) if len(r) >= 2 else None
        if mark:
            footnotes[mark.group(1)] = r[1].value

    title = title_cell.value
    return ParsedTable(
        document_version_id=document_version_id,
        source_class=SOURCE_CLASS_SEC_FILING,
        title=title.split(" - ")[0].strip(),
        header_text=title,
        column_headers=_column_headers(header_rows, width),
        rows=tuple(table_rows),
        footnotes=footnotes,
        locator={"file": file_name, **({"url": url} if url else {})},
        published_at=published_at,
    )
