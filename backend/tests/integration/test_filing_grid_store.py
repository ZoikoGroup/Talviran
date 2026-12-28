"""Keeping filing grids (item 2.7, migration 0054): stored readings are
reproducible and never rewritten, a restatement keeps both readings and names
the answers that cited the old cell (fixture D, AT05), display rights are
rechecked on every read, and the database itself refuses a cell that breaks
the grid's rules."""

from __future__ import annotations

import datetime as dt
import uuid
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select, update
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.evidence.grids.compare import ChangeKind
from app.modules.evidence.grids.model import (
    CellState,
    ColumnDefinition,
    GridDefinition,
    ParsedTable,
    RowDefinition,
    TableRow,
)
from app.modules.evidence.grids.store import (
    GridStoreError,
    StoringNotPermitted,
    approval_problems,
    extract_and_store,
    load_result,
    record_comparison,
    review_finding,
    store_definition,
)
from app.modules.evidence.models import (
    Document,
    DocumentVersion,
    EvidenceBundle,
    EvidenceMember,
    GridCellRow,
    GridChange,
    GridDefinitionRow,
    GridFinding,
)
from app.modules.identity import service as identity_service
from app.modules.identity.models import Account, Principal
from app.modules.market.models import Dataset, Source, SourceArtifact
from app.modules.research.runs.operators import (
    EXTRACT_GRID,
    OPERATORS,
    OperatorContext,
    OperatorFailed,
)
from app.modules.rights.models import RightsGrant, RightsProfile


async def _profile(session: AsyncSession, *actions: str) -> RightsProfile:
    profile = RightsProfile(code=f"test.filing.{uuid.uuid4().hex[:8]}", status="ACTIVE")
    session.add(profile)
    await session.flush()
    for action in actions:
        session.add(
            RightsGrant(rights_profile_id=profile.id, action=action, permission_state="ALLOW")
        )
    await session.flush()
    return profile


async def _version(
    session: AsyncSession, profile: RightsProfile, document: Document | None = None
) -> DocumentVersion:
    source = Source(code=f"test-sec-{uuid.uuid4().hex[:8]}", name="Test filings")
    session.add(source)
    await session.flush()
    dataset = Dataset(source_id=source.id, code="filings", name="Filings")
    session.add(dataset)
    await session.flush()
    artifact = SourceArtifact(
        dataset_id=dataset.id,
        sha256=uuid.uuid4().hex + uuid.uuid4().hex,
        storage_ref="test://filing",
        media_type="text/html",
        byte_length=1,
        retrieved_at=dt.datetime.now(dt.UTC),
    )
    session.add(artifact)
    if document is None:
        document = Document(title="Annual report (test)", media_type="text/html")
        session.add(document)
    await session.flush()
    version = DocumentVersion(
        document_id=document.id,
        source_artifact_id=artifact.id,
        rights_profile_id=profile.id,
        retrieved_at=dt.datetime.now(dt.UTC),
    )
    session.add(version)
    await session.flush()
    return version


def _definition(*versions: DocumentVersion, key: str | None = None) -> GridDefinition:
    return GridDefinition(
        grid_id=key or f"income-{uuid.uuid4().hex[:8]}",
        version=1,
        document_version_ids=tuple(str(v.id) for v in versions),
        rows=(
            RowDefinition("revenue", "Revenue", labels=("Revenue",)),
            RowDefinition("expense", "Restructuring expense", labels=("Restructuring expense",)),
        ),
        columns=(ColumnDefinition("fy26", "Reported, FY2026", "FY2026", None, "2026-09-30"),),
        currency="USD",
        admissible_source_classes=("SEC_FILING",),
    )


def _table(version: DocumentVersion, revenue: str, expense: str = "(25)") -> ParsedTable:
    return ParsedTable(
        document_version_id=str(version.id),
        source_class="SEC_FILING",
        title="Statements of Operations",
        header_text="USD millions",
        column_headers=("FY2026",),
        rows=(
            TableRow("Revenue", (revenue,), locator={"row": 1}),
            TableRow("Restructuring expense", (expense,), locator={"row": 2}),
        ),
        locator={"file": "R4.htm"},
    )


async def _cell_id(session: AsyncSession, extraction_id: uuid.UUID, row_key: str) -> uuid.UUID:
    return (
        await session.execute(
            select(GridCellRow.id).where(
                GridCellRow.grid_extraction_id == extraction_id, GridCellRow.row_key == row_key
            )
        )
    ).scalar_one()


async def test_a_reading_is_stored_whole_and_reading_again_changes_nothing(
    db_session: AsyncSession,
) -> None:
    version = await _version(db_session, await _profile(db_session, "store", "display"))
    definition = _definition(version)
    first = await extract_and_store(db_session, definition, _table(version, "1,250"))
    again = await extract_and_store(db_session, definition, _table(version, "1,250"))
    await db_session.commit()
    assert again.id == first.id

    result = await load_result(db_session, first.id, for_display=True)
    revenue = result.cell("revenue", "fy26")
    assert revenue.state is CellState.VERIFIED_EXTRACTION
    assert revenue.value == Decimal("1250000000")
    assert revenue.original_text == "1,250" and revenue.source_scale == "USD millions"
    assert revenue.locator == {
        "file": "R4.htm",
        "row": 1,
        "row_label": "Revenue",
        "column": 0,
        "column_header": "FY2026",
    }
    assert result.cell("expense", "fy26").value == Decimal("-25000000")
    assert result.definition_fingerprint == definition.fingerprint()


async def test_nothing_is_kept_when_the_rights_do_not_allow_storing(
    db_session: AsyncSession,
) -> None:
    version = await _version(db_session, await _profile(db_session, "display"))
    with pytest.raises(StoringNotPermitted):
        await extract_and_store(db_session, _definition(version), _table(version, "1,250"))


async def test_display_rights_are_rechecked_on_every_read(db_session: AsyncSession) -> None:
    profile = await _profile(db_session, "store", "display")
    version = await _version(db_session, profile)
    extraction = await extract_and_store(db_session, _definition(version), _table(version, "1,25O"))
    await db_session.commit()
    assert (await load_result(db_session, extraction.id, for_display=True)).findings

    await db_session.execute(
        update(RightsGrant)
        .where(RightsGrant.rights_profile_id == profile.id, RightsGrant.action == "display")
        .values(permission_state="DENY")
    )
    await db_session.commit()
    hidden = await load_result(db_session, extraction.id, for_display=True)
    assert {c.state for c in hidden.cells} == {CellState.RIGHTS_BLOCKED}
    assert all(c.value is None and c.original_text is None for c in hidden.cells)
    assert hidden.findings == ()  # a finding quotes the source text
    # The stored reading itself is intact for the platform's own comparison.
    kept = await load_result(db_session, extraction.id, for_display=False)
    assert kept.cell("revenue", "fy26").original_text == "1,25O"


async def test_a_restatement_keeps_both_readings_and_names_the_answers_that_cited_the_cell(
    db_session: AsyncSession,
) -> None:
    profile = await _profile(db_session, "store", "display")
    original = await _version(db_session, profile)
    document = await db_session.get(Document, original.document_id)
    amended = await _version(db_session, profile, document)
    definition = _definition(original, amended)
    old = await extract_and_store(db_session, definition, _table(original, "1,250"))
    new = await extract_and_store(db_session, definition, _table(amended, "1,240"))

    message_id = uuid.uuid4()
    bundle = EvidenceBundle(
        purpose_type="FACTUAL_EXPLANATION",
        knowledge_time=dt.datetime.now(dt.UTC),
        research_message_id=message_id,
    )
    db_session.add(bundle)
    await db_session.flush()
    db_session.add(
        EvidenceMember(
            evidence_bundle_id=bundle.id,
            kind="GRID_CELL",
            grid_cell_id=await _cell_id(db_session, old.id, "revenue"),
        )
    )
    await db_session.flush()
    bundle.status = "READY"  # members first, then sealed (migration 0056)
    await db_session.flush()

    changes = await record_comparison(db_session, old.id, new.id, rule=None)
    await db_session.commit()
    [change] = changes
    assert change.row_key == "revenue" and change.kinds == [ChangeKind.VALUE_CHANGED.value]
    assert change.material is True
    assert change.affected_message_ids == [str(message_id)]

    assert (await load_result(db_session, old.id, for_display=True)).cell(
        "revenue", "fy26"
    ).value == Decimal("1250000000")
    assert (await load_result(db_session, new.id, for_display=True)).cell(
        "revenue", "fy26"
    ).value == Decimal("1240000000")

    # Recording the same comparison again keeps the one change, not two.
    again = await record_comparison(db_session, old.id, new.id, rule=None)
    assert [c.id for c in again] == [change.id]
    count = (
        (await db_session.execute(select(GridChange).where(GridChange.old_extraction_id == old.id)))
        .scalars()
        .all()
    )
    assert len(count) == 1


async def test_a_stored_cell_can_never_be_updated(db_session: AsyncSession) -> None:
    version = await _version(db_session, await _profile(db_session, "store", "display"))
    extraction = await extract_and_store(db_session, _definition(version), _table(version, "1,250"))
    await db_session.commit()
    cell_id = await _cell_id(db_session, extraction.id, "revenue")
    with pytest.raises(DBAPIError, match="immutable"):
        await db_session.execute(
            update(GridCellRow).where(GridCellRow.id == cell_id).values(value=Decimal("1"))
        )
    await db_session.rollback()


@pytest.mark.parametrize(
    "state, value, original_text",
    [
        ("MISSING", Decimal("0"), ""),  # empty is never zero
        ("VERIFIED_EXTRACTION", None, "1,250"),  # a verified cell has its value
        ("RIGHTS_BLOCKED", None, "1,250"),  # a blocked cell carries no text
        ("GUESSED", None, None),
    ],
)
async def test_the_database_refuses_a_cell_that_breaks_the_rules(
    db_session: AsyncSession,
    state: str,
    value: Decimal | None,
    original_text: str | None,
) -> None:
    version = await _version(db_session, await _profile(db_session, "store", "display"))
    extraction = await extract_and_store(db_session, _definition(version), _table(version, "1,250"))
    await db_session.commit()
    db_session.add(
        GridCellRow(
            grid_extraction_id=extraction.id,
            row_key="x",
            column_key="y",
            state=state,
            value=value,
            original_text=original_text,
        )
    )
    with pytest.raises(IntegrityError):
        await db_session.flush()
    await db_session.rollback()


async def test_a_definition_change_must_be_a_new_version(db_session: AsyncSession) -> None:
    version = await _version(db_session, await _profile(db_session, "store", "display"))
    definition = _definition(version)
    await extract_and_store(db_session, definition, _table(version, "1,250"))
    changed = GridDefinition(**{**definition.__dict__, "currency": "GBP"})
    with pytest.raises(GridStoreError, match="new version"):
        await extract_and_store(db_session, changed, _table(version, "1,250"))


async def test_a_review_names_the_reviewer_and_never_changes_the_cell(
    db_session: AsyncSession,
) -> None:
    version = await _version(db_session, await _profile(db_session, "store", "display"))
    extraction = await extract_and_store(db_session, _definition(version), _table(version, "1,25O"))
    account = Account(name=f"grid-review-{uuid.uuid4().hex[:6]}")
    db_session.add(account)
    await db_session.flush()
    await identity_service.apply_rls_context(
        db_session, account_id=account.id, principal_id=uuid.uuid4()
    )
    principal = Principal(
        account_id=account.id,
        email=f"r-{uuid.uuid4().hex[:8]}@example.test",
        supabase_user_id=uuid.uuid4(),
    )
    db_session.add(principal)
    await db_session.flush()
    finding = (
        await db_session.execute(
            select(GridFinding).where(
                GridFinding.grid_extraction_id == extraction.id, GridFinding.rule == "OCR_AMBIGUOUS"
            )
        )
    ).scalar_one()

    reviewed = await review_finding(
        db_session,
        finding.id,
        principal_id=principal.id,
        outcome="Source PDF shows 1,250; re-extract from the corrected copy.",
    )
    await db_session.commit()
    assert reviewed.reviewed_by_principal_id == principal.id and reviewed.reviewed_at is not None
    cell = (await load_result(db_session, extraction.id, for_display=True)).cell("revenue", "fy26")
    assert cell.state is CellState.NEEDS_REVIEW and cell.value is None
    with pytest.raises(GridStoreError, match="already reviewed"):
        await review_finding(db_session, finding.id, principal_id=principal.id, outcome="again")


# ---- approval, and the research run's extract_grid step


async def _run_step(session: AsyncSession, grid_key: str) -> dict[str, Any]:
    op = OPERATORS[(EXTRACT_GRID, 1)]
    ctx = OperatorContext(
        session=session,
        account_id=uuid.uuid4(),
        principal_id=uuid.uuid4(),
        http=None,
        now=dt.datetime.now(dt.UTC),
    )
    return await op.run(ctx, {"grid": grid_key}, {})


async def _approve(session: AsyncSession, grid_key: str) -> None:
    row = (
        await session.execute(
            select(GridDefinitionRow).where(GridDefinitionRow.grid_key == grid_key)
        )
    ).scalar_one()
    assert approval_problems(row) == []
    row.status, row.approved_at, row.approved_by = "APPROVED", dt.datetime.now(dt.UTC), "test"
    await session.flush()


async def test_the_run_step_reads_only_an_approved_grid_that_has_been_extracted(
    db_session: AsyncSession,
) -> None:
    profile = await _profile(db_session, "store", "display")
    original = await _version(db_session, profile)
    document = await db_session.get(Document, original.document_id)
    amended = await _version(db_session, profile, document)
    definition = _definition(original, amended)

    await store_definition(db_session, definition)
    await _approve(db_session, definition.grid_id)
    with pytest.raises(OperatorFailed) as not_extracted:
        await _run_step(db_session, definition.grid_id)
    assert not_extracted.value.reason_code == "GRID_NOT_EXTRACTED"

    other = _definition(original, key=f"draft-{uuid.uuid4().hex[:8]}")
    await extract_and_store(db_session, other, _table(original, "1,250"))
    with pytest.raises(OperatorFailed) as draft:
        await _run_step(db_session, other.grid_id)
    assert draft.value.reason_code == "GRID_NOT_APPROVED"

    old = await extract_and_store(db_session, definition, _table(original, "1,250"))
    new = await extract_and_store(db_session, definition, _table(amended, "1,240"))
    await record_comparison(db_session, old.id, new.id, rule=None)
    await db_session.commit()

    out = await _run_step(db_session, definition.grid_id)
    readings = out["readings"]
    assert isinstance(readings, list)
    assert [r["document_version_id"] for r in readings] == [str(original.id), str(amended.id)]
    revenue = [c for c in readings[1]["cells"] if c["row"] == "revenue"][0]
    assert revenue["value"] == "1240000000" and revenue["original_text"] == "1,240"
    assert revenue["locator"]["column_header"] == "FY2026"
    [change] = out["changes"]
    assert change["kinds"] == ["VALUE_CHANGED"] and "explanation" in change

    # Display withdrawn: the step still runs, but shows no value, text or why.
    await db_session.execute(
        update(RightsGrant)
        .where(RightsGrant.rights_profile_id == profile.id, RightsGrant.action == "display")
        .values(permission_state="DENY")
    )
    await db_session.commit()
    hidden = await _run_step(db_session, definition.grid_id)
    cells = [c for r in hidden["readings"] for c in r["cells"]]
    assert {c["state"] for c in cells} == {"RIGHTS_BLOCKED"}
    assert all(c["value"] is None and c["original_text"] is None for c in cells)
    [hidden_change] = hidden["changes"]
    assert "explanation" not in hidden_change


async def test_an_edited_stored_definition_cannot_be_approved(db_session: AsyncSession) -> None:
    version = await _version(db_session, await _profile(db_session, "store", "display"))
    row = await store_definition(db_session, _definition(version))
    assert approval_problems(row) == []
    row.definition = {**row.definition, "currency": "GBP"}
    assert approval_problems(row) == ["the stored definition no longer matches its fingerprint"]
    await db_session.rollback()
