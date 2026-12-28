"""Keeping grids (migration 0054): the only code that writes evidence.grid_*.

- A definition is stored once per fingerprint; reusing a key and version for a
  different definition is refused (a changed definition is a new version).
- A table is read only if its document version's rights allow storing it, and
  the reading is stored whole. Re-reading the same version under the same
  definition and parser returns the stored extraction untouched.
- Display rights are not baked in at storage: `load_result(for_display=True)`
  rechecks them on every read, so a grant that is later withdrawn hides the
  cells, and one that is later given shows them, without re-extracting.
- `record_comparison` compares two extractions of the same grid, stores each
  change once with both cells, and names the answers that cited the old cell.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import uuid
from decimal import Decimal
from typing import Any, cast

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.evidence.grids.compare import CellChange, compare_grids
from app.modules.evidence.grids.extract import PARSER_VERSION, extract_grid
from app.modules.evidence.grids.model import (
    CellState,
    GridCell,
    GridDefinition,
    GridResult,
    ParsedTable,
    Severity,
    ValidationFinding,
    definition_from_json,
)
from app.modules.evidence.models import (
    GRID_STATUS_APPROVED,
    DocumentVersion,
    EvidenceBundle,
    EvidenceMember,
    GridCellRow,
    GridChange,
    GridDefinitionRow,
    GridExtraction,
    GridFinding,
)
from app.modules.market.materiality import MaterialityRule
from app.modules.rights.engine import RightsDecision, evaluate_action


class GridStoreError(ValueError):
    pass


class StoringNotPermitted(GridStoreError):
    """The document version's rights do not allow keeping its content."""


async def store_definition(session: AsyncSession, definition: GridDefinition) -> GridDefinitionRow:
    fingerprint = definition.fingerprint()
    existing = (
        await session.execute(
            select(GridDefinitionRow).where(GridDefinitionRow.fingerprint == fingerprint)
        )
    ).scalar_one_or_none()
    if existing is not None:
        return existing
    clash = (
        await session.execute(
            select(GridDefinitionRow.id).where(
                GridDefinitionRow.grid_key == definition.grid_id,
                GridDefinitionRow.version == definition.version,
            )
        )
    ).scalar_one_or_none()
    if clash is not None:
        raise GridStoreError(
            f"grid {definition.grid_id} version {definition.version} already exists with a"
            " different definition; store the change as a new version"
        )
    row = GridDefinitionRow(
        grid_key=definition.grid_id,
        version=definition.version,
        fingerprint=fingerprint,
        definition=cast(dict[str, Any], _jsonable(dataclasses.asdict(definition))),
    )
    session.add(row)
    await session.flush()
    return row


async def extract_and_store(
    session: AsyncSession, definition: GridDefinition, table: ParsedTable
) -> GridExtraction:
    version = await session.get(DocumentVersion, uuid.UUID(table.document_version_id))
    if version is None:
        raise GridStoreError(f"document version {table.document_version_id} does not exist")
    if (
        await evaluate_action(session, "store", version.rights_profile_id)
        is not RightsDecision.ALLOW
    ):
        raise StoringNotPermitted(
            f"the rights for document version {version.id} do not allow storing its content"
        )

    definition_row = await store_definition(session, definition)
    existing = (
        await session.execute(
            select(GridExtraction).where(
                GridExtraction.grid_definition_id == definition_row.id,
                GridExtraction.document_version_id == version.id,
                GridExtraction.parser_version == PARSER_VERSION,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        return existing

    result = extract_grid(definition, table, display_permitted=True)
    extraction = GridExtraction(
        grid_definition_id=definition_row.id,
        document_version_id=version.id,
        parser_version=result.parser_version,
    )
    session.add(extraction)
    await session.flush()
    for cell in result.cells:
        session.add(
            GridCellRow(
                grid_extraction_id=extraction.id,
                row_key=cell.row_id,
                column_key=cell.column_id,
                state=cell.state.value,
                value=cell.value,
                original_text=cell.original_text,
                unit=cell.unit,
                source_scale=cell.source_scale,
                multiplier=cell.multiplier,
                period_end=dt.date.fromisoformat(cell.period_end) if cell.period_end else None,
                locator=(
                    cast(dict[str, Any], _jsonable(cell.locator))
                    if cell.locator is not None
                    else None
                ),
                qualifications=list(cell.qualifications),
            )
        )
    for f in result.findings:
        session.add(
            GridFinding(
                grid_extraction_id=extraction.id,
                row_key=f.row_id,
                column_key=f.column_id,
                rule=f.rule,
                severity=f.severity.value,
                observed=f.observed,
                expected=f.expected,
                disposition=f.disposition,
                reviewer_required=f.reviewer_required,
            )
        )
    await session.flush()
    return extraction


async def _cell_rows(session: AsyncSession, extraction_id: uuid.UUID) -> list[GridCellRow]:
    return list(
        (
            await session.execute(
                select(GridCellRow)
                .where(GridCellRow.grid_extraction_id == extraction_id)
                .order_by(GridCellRow.row_key, GridCellRow.column_key)
            )
        ).scalars()
    )


async def load_result(
    session: AsyncSession, extraction_id: uuid.UUID, *, for_display: bool
) -> GridResult:
    """A stored extraction as a GridResult. With for_display, the document
    version's display rights are checked now, and if they do not allow it
    every cell comes back RIGHTS_BLOCKED with no value, text or footnote,
    and no finding (a finding quotes the source)."""
    extraction = await session.get(GridExtraction, extraction_id)
    if extraction is None:
        raise GridStoreError(f"grid extraction {extraction_id} does not exist")
    definition = await session.get(GridDefinitionRow, extraction.grid_definition_id)
    version = await session.get(DocumentVersion, extraction.document_version_id)
    assert definition is not None and version is not None
    blocked = for_display and (
        await evaluate_action(session, "display", version.rights_profile_id)
        is not RightsDecision.ALLOW
    )

    cells = []
    for row in await _cell_rows(session, extraction.id):
        cell = GridCell(
            row_id=row.row_key,
            column_id=row.column_key,
            state=CellState(row.state),
            value=row.value,
            original_text=row.original_text,
            unit=row.unit,
            source_scale=row.source_scale,
            multiplier=row.multiplier,
            period_end=row.period_end.isoformat() if row.period_end else None,
            locator=row.locator,
            document_version_id=str(extraction.document_version_id),
            parser_version=extraction.parser_version,
            qualifications=tuple(row.qualifications),
        )
        if blocked:
            cell = dataclasses.replace(
                cell,
                state=CellState.RIGHTS_BLOCKED,
                value=None,
                original_text=None,
                qualifications=(),
            )
        cells.append(cell)

    findings: tuple[ValidationFinding, ...] = ()
    if not blocked:
        rows = (
            await session.execute(
                select(GridFinding)
                .where(GridFinding.grid_extraction_id == extraction.id)
                .order_by(GridFinding.created_at, GridFinding.id)
            )
        ).scalars()
        findings = tuple(
            ValidationFinding(
                f.row_key,
                f.column_key,
                f.rule,
                Severity(f.severity),
                f.observed,
                f.expected,
                f.disposition,
                f.reviewer_required,
            )
            for f in rows
        )

    return GridResult(
        grid_id=definition.grid_key,
        grid_version=definition.version,
        definition_fingerprint=definition.fingerprint,
        document_version_id=str(extraction.document_version_id),
        parser_version=extraction.parser_version,
        cells=tuple(cells),
        findings=findings,
    )


async def _messages_citing(
    session: AsyncSession, cell_ids: list[uuid.UUID]
) -> dict[uuid.UUID, tuple[str, ...]]:
    if not cell_ids:
        return {}
    rows = (
        await session.execute(
            select(EvidenceMember.grid_cell_id, EvidenceBundle.research_message_id)
            .join(EvidenceBundle, EvidenceBundle.id == EvidenceMember.evidence_bundle_id)
            .where(
                EvidenceMember.grid_cell_id.in_(cell_ids),
                EvidenceBundle.research_message_id.is_not(None),
            )
        )
    ).all()
    out: dict[uuid.UUID, set[str]] = {}
    for cell_id, message_id in rows:
        out.setdefault(cell_id, set()).add(str(message_id))
    return {k: tuple(sorted(v)) for k, v in out.items()}


async def record_comparison(
    session: AsyncSession,
    old_extraction_id: uuid.UUID,
    new_extraction_id: uuid.UUID,
    *,
    rule: MaterialityRule | None,
) -> list[GridChange]:
    """Compare two stored readings of the same grid (earlier filing first) and
    keep each change once. Run again, it returns the changes already kept."""
    old_ext = await session.get(GridExtraction, old_extraction_id)
    new_ext = await session.get(GridExtraction, new_extraction_id)
    if old_ext is None or new_ext is None:
        raise GridStoreError("both extractions must exist")
    old_def = await session.get(GridDefinitionRow, old_ext.grid_definition_id)
    new_def = await session.get(GridDefinitionRow, new_ext.grid_definition_id)
    assert old_def is not None and new_def is not None
    if old_def.grid_key != new_def.grid_key:
        raise GridStoreError("only two readings of the same grid can be compared")

    kept = list(
        (
            await session.execute(
                select(GridChange).where(
                    GridChange.old_extraction_id == old_ext.id,
                    GridChange.new_extraction_id == new_ext.id,
                )
            )
        ).scalars()
    )
    if kept:
        return kept

    old_rows = {(r.row_key, r.column_key): r for r in await _cell_rows(session, old_ext.id)}
    new_rows = {(r.row_key, r.column_key): r for r in await _cell_rows(session, new_ext.id)}
    citing = await _messages_citing(session, [r.id for r in old_rows.values()])
    claims = {key: citing.get(row.id, ()) for key, row in old_rows.items()}

    comparison = compare_grids(
        await load_result(session, old_ext.id, for_display=False),
        await load_result(session, new_ext.id, for_display=False),
        rule=rule,
        claims_by_cell=claims,
    )
    stored: list[GridChange] = []
    for change in comparison.changes:
        key = (change.row_id, change.column_id)
        stored.append(
            _change_row(
                change,
                old_ext.id,
                new_ext.id,
                old_rows[key].id,
                new_rows[key].id,
                claims.get(key, ()),
            )
        )
    session.add_all(stored)
    await session.flush()
    return stored


def _change_row(
    change: CellChange,
    old_extraction_id: uuid.UUID,
    new_extraction_id: uuid.UUID,
    old_cell_id: uuid.UUID,
    new_cell_id: uuid.UUID,
    message_ids: tuple[str, ...],
) -> GridChange:
    return GridChange(
        old_extraction_id=old_extraction_id,
        new_extraction_id=new_extraction_id,
        old_cell_id=old_cell_id,
        new_cell_id=new_cell_id,
        row_key=change.row_id,
        column_key=change.column_id,
        kinds=[k.value for k in change.kinds],
        material=change.material,
        explanation=change.explanation,
        affected_message_ids=list(message_ids),
    )


async def review_finding(
    session: AsyncSession, finding_id: uuid.UUID, *, principal_id: uuid.UUID, outcome: str
) -> GridFinding:
    """Record a person's decision on a finding. The cell itself never changes:
    a corrected reading is a new extraction, not an edit."""
    finding = await session.get(GridFinding, finding_id, with_for_update=True)
    if finding is None:
        raise GridStoreError(f"grid finding {finding_id} does not exist")
    if finding.reviewed_at is not None:
        raise GridStoreError(f"grid finding {finding_id} was already reviewed")
    if not outcome.strip():
        raise GridStoreError("a review needs a stated outcome")
    finding.reviewed_by_principal_id = principal_id
    finding.reviewed_at = dt.datetime.now(dt.UTC)
    finding.review_outcome = outcome.strip()
    await session.flush()
    return finding


def _jsonable(value: object) -> object:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_jsonable(v) for v in value]
    return value


class GridNotApproved(GridStoreError):
    pass


class GridNotExtracted(GridStoreError):
    pass


def _plain(value: Decimal) -> str:
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _cell_out(cell: GridCell) -> dict[str, Any]:
    return {
        "row": cell.row_id,
        "column": cell.column_id,
        "state": cell.state.value,
        # Plain notation, never "1.24000E+9", however Postgres returns it.
        "value": _plain(cell.value) if cell.value is not None else None,
        "original_text": cell.original_text,
        "unit": cell.unit,
        "source_scale": cell.source_scale,
        "period_end": cell.period_end,
        "locator": cell.locator,
        "qualifications": list(cell.qualifications),
    }


async def read_approved_grid(session: AsyncSession, grid_key: str) -> dict[str, Any]:
    """Every stored reading of the newest APPROVED version of a grid, oldest
    filing first, rechecked for display now, with the changes recorded
    between them. Read-only: nothing is extracted, approved or changed here."""
    definition = (
        await session.execute(
            select(GridDefinitionRow)
            .where(
                GridDefinitionRow.grid_key == grid_key,
                GridDefinitionRow.status == GRID_STATUS_APPROVED,
            )
            .order_by(GridDefinitionRow.version.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if definition is None:
        raise GridNotApproved(grid_key)
    extractions = list(
        (
            await session.execute(
                select(GridExtraction)
                .join(DocumentVersion, DocumentVersion.id == GridExtraction.document_version_id)
                .where(GridExtraction.grid_definition_id == definition.id)
                .order_by(
                    DocumentVersion.published_at.asc().nulls_last(),
                    DocumentVersion.retrieved_at.asc(),
                    GridExtraction.created_at.asc(),
                )
            )
        ).scalars()
    )
    if not extractions:
        raise GridNotExtracted(grid_key)

    readings = []
    blocked_versions: set[uuid.UUID] = set()
    for extraction in extractions:
        result = await load_result(session, extraction.id, for_display=True)
        if any(c.state is CellState.RIGHTS_BLOCKED for c in result.cells):
            blocked_versions.add(extraction.id)
        readings.append(
            {
                "extraction_id": str(extraction.id),
                "document_version_id": result.document_version_id,
                "parser_version": result.parser_version,
                "cells": [_cell_out(c) for c in result.cells],
                "findings": [
                    {
                        "row": f.row_id,
                        "column": f.column_id,
                        "rule": f.rule,
                        "severity": f.severity.value,
                        "observed": f.observed,
                        "expected": f.expected,
                        "disposition": f.disposition,
                        "reviewer_required": f.reviewer_required,
                    }
                    for f in result.findings
                ],
            }
        )

    ids = [e.id for e in extractions]
    changes = (
        await session.execute(
            select(GridChange)
            .where(GridChange.old_extraction_id.in_(ids), GridChange.new_extraction_id.in_(ids))
            .order_by(GridChange.created_at, GridChange.row_key, GridChange.column_key)
        )
    ).scalars()
    return {
        "grid": definition.grid_key,
        "version": definition.version,
        "fingerprint": definition.fingerprint,
        "readings": readings,
        # A change between readings whose source no longer allows display
        # would reveal values; it is named by cell only.
        "changes": [
            {
                "old_extraction_id": str(c.old_extraction_id),
                "new_extraction_id": str(c.new_extraction_id),
                "row": c.row_key,
                "column": c.column_key,
                "kinds": list(c.kinds),
                "material": c.material,
                **(
                    {}
                    if {c.old_extraction_id, c.new_extraction_id} & blocked_versions
                    else {"explanation": c.explanation}
                ),
            }
            for c in changes
        ],
    }


def approval_problems(row: GridDefinitionRow) -> list[str]:
    """What stops a stored definition being approved (scripts/
    approve_grid_definition.py): an edited row whose definition no longer
    matches its fingerprint, or a definition that cannot bind exactly."""
    try:
        definition = definition_from_json(row.definition)
    except (KeyError, TypeError, ValueError) as exc:
        return [f"the stored definition cannot be read ({type(exc).__name__})"]
    if definition.fingerprint() != row.fingerprint:
        return ["the stored definition no longer matches its fingerprint"]
    if definition.grid_id != row.grid_key or definition.version != row.version:
        return ["the stored definition names a different grid or version"]
    return definition.problems()
