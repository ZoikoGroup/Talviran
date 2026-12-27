"""Reads one financial statement of one SEC filing into Talvrin as a document
version, ready for a filing grid (plan item 2.7, INT-03.2). Manual only:

    uv run python -m scripts.read_sec_statement AAPL 0000320193-25-000079
        lists the filing's statements
    uv run python -m scripts.read_sec_statement AAPL 0000320193-25-000079 \\
        --statement "CONSOLIDATED STATEMENTS OF OPERATIONS" [--definition grid.json]
        stores that statement page and prints its rows; with --definition,
        stores the definition (DRAFT) and the grid read from the page

Only the covered shares (sec_fundamentals_ingest.COVERED_COMPANIES), and
only a filing SEC's own company record lists for that CIK - never a
filing found by name. Requests go through the SEC client (declared
contact, 0.2 s apart, stop on refusal): three or four per run. The page is
parsed before anything is stored, so a block page or a non-statement is
refused, and it is stored under the sec.edgar rights profile (retrieve,
store, display; no export). The definition file is a GridDefinition as
JSON (dataclasses.asdict form); bind it to the document version id this
prints, then approve it with scripts/approve_grid_definition.py.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

import httpx
from sqlalchemy import select

from app.core.db import get_session_factory
from app.modules.evidence.grids.edgar import (
    StatementPageError,
    parse_filing_summary,
    parse_statement_page,
)
from app.modules.evidence.grids.model import definition_from_json
from app.modules.evidence.grids.store import extract_and_store, load_result
from app.modules.evidence.pipeline.acquire import AcquisitionRejected, acquire_document
from app.modules.market.connectors.sec_company_facts.client import (
    SecAccessStopped,
    fetch_filing_file,
    fetch_submissions,
    filing_file_url,
    now_utc,
)
from app.modules.market.connectors.sec_company_facts.mapping import parse_submissions
from app.modules.market.pipeline.sec_fundamentals_ingest import (
    COVERED_COMPANIES,
    RIGHTS_PROFILE_CODE,
    SOURCE_CODE,
)
from app.modules.rights.models import RightsProfile

DATASET_CODE = "filing-statements"


async def run(ticker: str, accession: str, statement: str | None, definition: Path | None) -> int:
    company = next((c for c in COVERED_COMPANIES if c.sec_ticker == ticker.upper()), None)
    if company is None:
        print(f"{ticker} is not a covered share", file=sys.stderr)
        return 1
    async with httpx.AsyncClient() as client:
        try:
            record = parse_submissions((await fetch_submissions(client, company.cik)).content)
            if record is None or company.sec_ticker not in record.tickers:
                print(f"SEC's record does not list {company.sec_ticker}", file=sys.stderr)
                return 1
            filing = record.filings.get(accession)
            if filing is None:
                print(
                    f"SEC's record for {company.sec_ticker} lists no {accession}",
                    file=sys.stderr,
                )
                return 1
            summary = await fetch_filing_file(client, company.cik, accession, "FilingSummary.xml")
            pages = [
                p for p in parse_filing_summary(summary.content) if p.category == "Statements"
            ]
            if statement is None:
                for p in pages:
                    print(f"{p.file_name}  {p.short_name}")
                return 0
            page = next((p for p in pages if p.short_name == statement), None)
            if page is None:
                print(f"{accession} has no statement named {statement!r}", file=sys.stderr)
                return 1
            response = await fetch_filing_file(client, company.cik, accession, page.file_name)
        except (SecAccessStopped, StatementPageError, httpx.HTTPError) as exc:
            print(f"PAGE: SEC statement read stopped: {exc}", file=sys.stderr)
            return 1
    url = filing_file_url(company.cik, accession, page.file_name)
    published = filing.accepted_at.isoformat() if filing.accepted_at else None
    try:
        parse_statement_page(
            response.content, document_version_id="check", file_name=page.file_name
        )
    except StatementPageError as exc:
        print(f"PAGE: {url} is not a statement page ({exc}); nothing stored", file=sys.stderr)
        return 1

    async with get_session_factory()() as session:
        profile = (
            await session.execute(
                select(RightsProfile).where(RightsProfile.code == RIGHTS_PROFILE_CODE)
            )
        ).scalar_one_or_none()
        if profile is None:
            print(f"rights profile {RIGHTS_PROFILE_CODE} missing - run seed_dev", file=sys.stderr)
            return 1
        result = await acquire_document(
            session,
            content=response.content,
            media_type="text/html",
            document_title=f"{company.sec_ticker} {filing.form} {accession} {page.short_name}",
            source_code=SOURCE_CODE,
            source_name="SEC EDGAR",
            dataset_code=DATASET_CODE,
            dataset_name="Filing statement pages",
            rights_profile_id=profile.id,
            published_at=filing.accepted_at,
            retrieved_at=now_utc(),
            accepted_media_types=("text/html",),
        )
        if isinstance(result, AcquisitionRejected):
            print(f"PAGE: not stored: {result.reason}", file=sys.stderr)
            return 1
        table = parse_statement_page(
            response.content, document_version_id=str(result.document_version_id),
            file_name=page.file_name, url=url, published_at=published,
        )
        held = "new" if result.was_new_artifact else "already held"
        print(f"Document version {result.document_version_id} ({held})")
        print(f"{table.header_text}\nColumns: {list(table.column_headers)}")
        for row in table.rows:
            where = row.locator["row"]
            print(f"  {where:>3}  {row.concept or '-'}  {row.label}: {list(row.cells)}")
        if definition is not None:
            grid = definition_from_json(json.loads(definition.read_text(encoding="utf-8")))
            extraction = await extract_and_store(session, grid, table)
            stored = await load_result(session, extraction.id, for_display=True)
            for cell in stored.cells:
                value = "-" if cell.value is None else f"{cell.value:,f}"
                print(f"  {cell.row_id}/{cell.column_id}: {cell.state} {value} {cell.unit}")
        await session.commit()
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("ticker")
    parser.add_argument("accession")
    parser.add_argument("--statement")
    parser.add_argument("--definition", type=Path)
    args = parser.parse_args()
    sys.exit(asyncio.run(run(args.ticker, args.accession, args.statement, args.definition)))


if __name__ == "__main__":
    main()
