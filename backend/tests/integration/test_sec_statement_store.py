"""A real SEC statement page through the document pipeline into a stored
filing grid (plan item 2.7; scripts/read_sec_statement.py's path): the page
is kept as a document version under its rights, re-reading the same bytes
reuses it, the stored grid holds the filing's figures exactly, and display
is rechecked against the version's rights on every read."""

from __future__ import annotations

import datetime as dt
import uuid
from decimal import Decimal
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.evidence.grids.edgar import SOURCE_CLASS_SEC_FILING, parse_statement_page
from app.modules.evidence.grids.model import (
    CellState,
    ColumnDefinition,
    GridDefinition,
    RowDefinition,
)
from app.modules.evidence.grids.store import extract_and_store, load_result
from app.modules.evidence.pipeline.acquire import (
    AcquisitionRejected,
    AcquisitionResult,
    acquire_document,
)
from app.modules.rights.models import RightsGrant, RightsProfile

_PAGE = (
    Path(__file__).resolve().parents[1] / "fixtures"
    / "sec_statement_aapl_0000320193-25-000079_R3.htm"
).read_bytes()


async def _profile(session: AsyncSession, *actions: str) -> uuid.UUID:
    profile = RightsProfile(code=f"sec.edgar.test.{uuid.uuid4().hex[:8]}", status="ACTIVE")
    session.add(profile)
    await session.flush()
    for action in actions:
        session.add(
            RightsGrant(rights_profile_id=profile.id, action=action, permission_state="ALLOW")
        )
    await session.flush()
    return profile.id


async def _acquire(
    session: AsyncSession, profile_id: uuid.UUID, source: str, **kwargs: object
) -> AcquisitionResult | AcquisitionRejected:
    return await acquire_document(
        session, content=_PAGE, media_type="text/html",
        document_title="AAPL 10-K 0000320193-25-000079 CONSOLIDATED STATEMENTS OF OPERATIONS",
        source_code=source, source_name="SEC EDGAR (test)", dataset_code="filing-statements",
        dataset_name="Filing statement pages", rights_profile_id=profile_id,
        published_at=dt.datetime(2025, 10, 31, 10, 1, 26, tzinfo=dt.UTC),
        retrieved_at=dt.datetime.now(dt.UTC), **kwargs,  # type: ignore[arg-type]
    )


def _definition(version_id: str) -> GridDefinition:
    return GridDefinition(
        grid_id=f"aapl-is-{uuid.uuid4().hex[:6]}", version=1, document_version_ids=(version_id,),
        rows=(
            RowDefinition("revenue", "Net sales", concepts=(
                "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax",)),
            RowDefinition("net_income", "Net income", concepts=("us-gaap:NetIncomeLoss",)),
        ),
        columns=(ColumnDefinition("fy2025", "Reported, FY2025", "12 Months Ended Sep. 27, 2025",
                                  "2024-09-29", "2025-09-27"),),
        currency="USD", admissible_source_classes=(SOURCE_CLASS_SEC_FILING,),
    )


async def test_a_statement_page_is_stored_once_and_read_into_exact_cells(
    db_session: AsyncSession,
) -> None:
    profile_id = await _profile(db_session, "store", "display")
    source = f"sec-edgar-test-{uuid.uuid4().hex[:8]}"

    # The pipeline takes PDFs unless the caller names the type it checked.
    refused = await _acquire(db_session, profile_id, source)
    assert isinstance(refused, AcquisitionRejected)

    first = await _acquire(db_session, profile_id, source, accepted_media_types=("text/html",))
    again = await _acquire(db_session, profile_id, source, accepted_media_types=("text/html",))
    assert isinstance(first, AcquisitionResult) and isinstance(again, AcquisitionResult)
    assert again.document_version_id == first.document_version_id
    assert again.was_new_artifact is False

    version_id = str(first.document_version_id)
    table = parse_statement_page(_PAGE, document_version_id=version_id, file_name="R3.htm")
    extraction = await extract_and_store(db_session, _definition(version_id), table)
    result = await load_result(db_session, extraction.id, for_display=True)
    cells = {c.row_id: c for c in result.cells}
    assert (cells["revenue"].state, cells["revenue"].value) == (
        CellState.VERIFIED_EXTRACTION, Decimal("416161000000"),
    )
    assert cells["revenue"].original_text == "$ 416,161"
    assert cells["revenue"].locator is not None
    assert cells["revenue"].locator["file"] == "R3.htm"
    assert cells["net_income"].value == Decimal("112010000000")


async def test_without_display_rights_the_stored_figures_are_withheld(
    db_session: AsyncSession,
) -> None:
    profile_id = await _profile(db_session, "store")
    acquired = await _acquire(
        db_session, profile_id, f"sec-edgar-test-{uuid.uuid4().hex[:8]}",
        accepted_media_types=("text/html",),
    )
    assert isinstance(acquired, AcquisitionResult)
    version_id = str(acquired.document_version_id)
    table = parse_statement_page(_PAGE, document_version_id=version_id, file_name="R3.htm")
    extraction = await extract_and_store(db_session, _definition(version_id), table)

    shown = await load_result(db_session, extraction.id, for_display=True)
    assert {c.state for c in shown.cells} == {CellState.RIGHTS_BLOCKED}
    assert all(c.value is None and c.original_text is None for c in shown.cells)
