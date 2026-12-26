"""Comparing two filed versions (INT-03.2 DocumentChange, AT05 restatement).

A revised filing never overwrites the earlier grid: both GridResults are kept,
and comparing them names each difference as one or more of

- EDITORIAL: the printed text changed but the reading did not ("1,250" -> "1250",
  or the same amount restated from thousands to millions);
- VALUE_CHANGED: the normalised value changed;
- DEFINITION_CHANGED: the row the value sits on is now labelled differently, or
  its unit changed;
- NEWLY_QUALIFIED: a footnote now qualifies the value;
- DISCLOSURE_REMOVED: a value was printed and now is not. This records only that
  the filing no longer shows it - never that the thing it described has stopped;
- NEW_DISCLOSURE: a value is printed that was not before;
- UNRESOLVED: either side needs a person (review, conflict, rights), so nothing
  is concluded.

Materiality is decided by an explicit policy (market/materiality.py's rule
shape), never implied. Every non-editorial change emits an affected-claim event
naming the claims (chat answers, saved research, alerts) that cited the cell.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

from app.modules.evidence.grids.cells import split_marks
from app.modules.evidence.grids.model import CellState, GridCell, GridResult
from app.modules.market.materiality import MaterialityRule, classify_materiality


class ChangeKind(StrEnum):
    EDITORIAL = "EDITORIAL"
    VALUE_CHANGED = "VALUE_CHANGED"
    DEFINITION_CHANGED = "DEFINITION_CHANGED"
    NEWLY_QUALIFIED = "NEWLY_QUALIFIED"
    DISCLOSURE_REMOVED = "DISCLOSURE_REMOVED"
    NEW_DISCLOSURE = "NEW_DISCLOSURE"
    UNRESOLVED = "UNRESOLVED"


_NEEDS_PERSON = {
    CellState.NEEDS_REVIEW,
    CellState.CONFLICTED,
    CellState.RIGHTS_BLOCKED,
    CellState.NOT_COMPARABLE,
}


@dataclass(frozen=True)
class CellChange:
    row_id: str
    column_id: str
    kinds: tuple[ChangeKind, ...]
    old: GridCell
    new: GridCell
    material: bool
    explanation: str


@dataclass(frozen=True)
class AffectedClaimEvent:
    row_id: str
    column_id: str
    old_document_version_id: str | None
    new_document_version_id: str | None
    old_value: Decimal | None
    new_value: Decimal | None
    kinds: tuple[ChangeKind, ...]
    material: bool
    claim_ids: tuple[str, ...]


@dataclass(frozen=True)
class GridComparison:
    changes: tuple[CellChange, ...]
    events: tuple[AffectedClaimEvent, ...]


def _label(cell: GridCell) -> str | None:
    if not cell.locator or "row_label" not in cell.locator:
        return None
    return " ".join(split_marks(str(cell.locator["row_label"]))[0].split()).casefold()


def _has_value(cell: GridCell) -> bool:
    return cell.state is CellState.VERIFIED_EXTRACTION and cell.value is not None


def _kinds(old: GridCell, new: GridCell) -> tuple[ChangeKind, ...]:
    if old.state in _NEEDS_PERSON or new.state in _NEEDS_PERSON:
        if old.state == new.state and old.original_text == new.original_text:
            return ()
        return (ChangeKind.UNRESOLVED,)
    if _has_value(old) and not _has_value(new):
        return (ChangeKind.DISCLOSURE_REMOVED,)
    if not _has_value(old) and _has_value(new):
        return (ChangeKind.NEW_DISCLOSURE,)
    if not _has_value(old) and not _has_value(new):
        return ()

    kinds: list[ChangeKind] = []
    if old.value != new.value:
        kinds.append(ChangeKind.VALUE_CHANGED)
    old_label, new_label = _label(old), _label(new)
    if (old_label and new_label and old_label != new_label) or old.unit != new.unit:
        kinds.append(ChangeKind.DEFINITION_CHANGED)
    if set(new.qualifications) - set(old.qualifications):
        kinds.append(ChangeKind.NEWLY_QUALIFIED)
    if not kinds and (
        old.original_text != new.original_text or old.source_scale != new.source_scale
    ):
        kinds.append(ChangeKind.EDITORIAL)
    return tuple(kinds)


def compare_grids(
    old: GridResult,
    new: GridResult,
    *,
    rule: MaterialityRule | None,
    claims_by_cell: dict[tuple[str, str], tuple[str, ...]] | None = None,
) -> GridComparison:
    """Compare the same grid read over an earlier and a later document version.
    With no rule, every value change is material (the same fail-safe default as
    market/materiality.py)."""
    if old.grid_id != new.grid_id:
        raise ValueError("only two readings of the same grid can be compared")
    claims_by_cell = claims_by_cell or {}
    new_cells = {(c.row_id, c.column_id): c for c in new.cells}
    changes: list[CellChange] = []
    events: list[AffectedClaimEvent] = []

    for o in old.cells:
        key = (o.row_id, o.column_id)
        n = new_cells.get(key)
        if n is None:
            continue
        kinds = _kinds(o, n)
        if not kinds:
            continue
        if ChangeKind.VALUE_CHANGED in kinds:
            material, explanation = classify_materiality(
                {"value": str(o.value)}, {"value": str(n.value)}, rule
            )
        elif kinds == (ChangeKind.EDITORIAL,):
            material, explanation = False, "Only the printed form changed; the value is the same."
        else:
            material = True
            explanation = {
                ChangeKind.DISCLOSURE_REMOVED: "The later filing no longer shows this value. "
                "That alone does not show the item it described has ceased.",
                ChangeKind.NEW_DISCLOSURE: "The later filing shows a value"
                " the earlier one did not.",
                ChangeKind.UNRESOLVED: "One version needs review, so no change is concluded.",
            }.get(kinds[0], "The value's label, unit or qualification changed.")
        change = CellChange(o.row_id, o.column_id, kinds, o, n, material, explanation)
        changes.append(change)
        if kinds != (ChangeKind.EDITORIAL,):
            events.append(
                AffectedClaimEvent(
                    row_id=o.row_id,
                    column_id=o.column_id,
                    old_document_version_id=o.document_version_id,
                    new_document_version_id=n.document_version_id,
                    old_value=o.value,
                    new_value=n.value,
                    kinds=kinds,
                    material=material,
                    claim_ids=claims_by_cell.get(key, ()),
                )
            )
    return GridComparison(tuple(changes), tuple(events))


# ---- narrative passages (notes, risk factors, accounting policies)

_QUALIFIERS = (
    "subject to",
    "except",
    "excluding",
    "unless",
    "may",
    "might",
    "could",
    "approximately",
    "substantially",
    "material uncertainty",
    "going concern",
    "not yet",
    "pending",
    "estimate",
    "uncertain",
)
_DEFINITION = re.compile(r"\b(?:is|are) defined as\b|\bwe define\b|\bmeans\b|\brefers to\b", re.I)
_NUMBER = re.compile(r"\(?-?[$£€]?\d[\d,]*(?:\.\d+)?%?\)?")


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9%]+", re.sub(r"(?<=\d)\s+%", "%", text.casefold()))


def _defining_sentences(text: str) -> list[list[str]]:
    return [
        _words(sentence)
        for sentence in re.split(r"(?<=[.;])\s+", text)
        if _DEFINITION.search(sentence)
    ]


def _qualifiers(text: str) -> set[str]:
    lowered = " ".join(_words(text))
    return {q for q in _QUALIFIERS if re.search(rf"\b{q}\b", lowered)}


def classify_passage_change(old: str | None, new: str | None) -> tuple[ChangeKind, ...]:
    """Classify how one passage changed between two filed versions. The old and
    new passages are always kept by the caller; this only names the change."""
    if old is not None and new is None:
        return (ChangeKind.DISCLOSURE_REMOVED,)
    if old is None and new is not None:
        return (ChangeKind.NEW_DISCLOSURE,)
    if old is None or new is None or old == new:
        return ()
    if _words(old) == _words(new):
        return (ChangeKind.EDITORIAL,)
    kinds: list[ChangeKind] = []
    if [m.group(0).strip("()") for m in _NUMBER.finditer(old)] != [
        m.group(0).strip("()") for m in _NUMBER.finditer(new)
    ]:
        kinds.append(ChangeKind.VALUE_CHANGED)
    if _defining_sentences(old) != _defining_sentences(new):
        kinds.append(ChangeKind.DEFINITION_CHANGED)
    if _qualifiers(new) - _qualifiers(old):
        kinds.append(ChangeKind.NEWLY_QUALIFIED)
    # Reworded in a way none of the above names: a person reads both passages.
    return tuple(kinds) or (ChangeKind.UNRESOLVED,)
