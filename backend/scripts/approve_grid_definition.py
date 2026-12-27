"""The only way a filing grid definition moves from DRAFT to APPROVED (plan
item 2.7, INT-03.2: extract_grid reads "approved column definitions") - never
a runtime code path, never an app request. The same discipline as
approve_calculation_spec.py.

    uv run python -m scripts.approve_grid_definition <grid_key> <version> --approver "<name>"

Approves only if
- the stored definition still has its recorded fingerprint (nothing edited it),
- the definition binds every row and column exactly (GridDefinition.problems),
- the grid acceptance fixtures pass (tests/unit/test_filing_grids.py: scale,
  sign, empty-is-not-zero, look-alike characters, shifted columns, footnotes,
  restatements),
and names who approved it. A DEPRECATED definition is refused; re-approving
one is a separate decision this script does not make.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import sys

import pytest
from sqlalchemy import select

from app.core.db import get_session_factory
from app.modules.evidence.grids.store import approval_problems
from app.modules.evidence.models import (
    GRID_STATUS_APPROVED,
    GRID_STATUS_DEPRECATED,
    GRID_STATUS_DRAFT,
    GridDefinitionRow,
)

# The acceptance fixtures, and the EDGAR statement-page reader that real
# SEC filings come through (sec_statement_pages: real pages, segments,
# footnote columns).
GATE_TESTS = ["tests/unit/test_filing_grids.py", "tests/unit/test_sec_statement_pages.py"]


async def approve(grid_key: str, version: int, approver: str) -> int:
    if not approver.strip():
        print("An approval must name who approved it (--approver).")
        return 1
    factory = get_session_factory()
    async with factory() as session:
        row = (
            await session.execute(
                select(GridDefinitionRow)
                .where(GridDefinitionRow.grid_key == grid_key, GridDefinitionRow.version == version)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if row is None:
            print(f"No grid definition {grid_key!r} version {version}.")
            return 1
        if row.status == GRID_STATUS_APPROVED:
            print(f"{grid_key} v{version} is already APPROVED (by {row.approved_by}).")
            return 0
        if row.status == GRID_STATUS_DEPRECATED:
            print(f"{grid_key} v{version} is DEPRECATED - not re-approved here.")
            return 1
        assert row.status == GRID_STATUS_DRAFT

        problems = approval_problems(row)
        if problems:
            print(f"{grid_key} v{version} cannot be approved:")
            for problem in problems:
                print(f"  - {problem}")
            return 1

        print(f"Running the grid acceptance fixtures for {grid_key} v{version}...")
        if pytest.main([*GATE_TESTS, "-q"]) != pytest.ExitCode.OK:
            print(f"\nThe grid acceptance fixtures FAILED - {grid_key} stays DRAFT.")
            return 1

        row.status = GRID_STATUS_APPROVED
        row.approved_at = dt.datetime.now(dt.UTC)
        row.approved_by = approver.strip()
        await session.commit()
        print(f"\n{grid_key} v{version} -> APPROVED by {row.approved_by}.")
        return 0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("grid_key")
    parser.add_argument("version", type=int)
    parser.add_argument("--approver", required=True)
    args = parser.parse_args()
    sys.exit(asyncio.run(approve(args.grid_key, args.version, args.approver)))


if __name__ == "__main__":
    main()
