"""Reads SEC EDGAR annual figures for Talvrin's covered shares into
accepted_fact (plan item 5.1, G18). Manual for now:

    uv run python -m scripts.ingest_sec_fundamentals

Not on the ingestion timer: TAL-DATA-REG-003 approves setup and controlled
testing only, not production activation. Requests name Zoiko Markets Inc.
and its regulatory-data mailbox (settings.sec_user_agent). Ten requests a run (two per
company) under the client's shared throttle (5 a second, half SEC's limit),
with backoff on 429/5xx; a 403 stops every further SEC request at once
(TAL-DATA-REG-003 §4.1). A response identical to one already stored (same
sha256 - SEC sends no ETag or Last-Modified) is not read again.

Backfill: each companyfacts response already holds every year the company
has filed in XBRL (2009 on), so for the five covered shares a full history
is these same ten requests - no per-filing walk. SEC's nightly bulk files
(companyfacts.zip, submissions.zip, over 1 GB) are the directive's route
for backfilling many companies at once (TAL-DATA-REG-003 §4.1); they are
not used while coverage is five shares, and must be before it grows past a
few dozen.

Unlike the other connectors' dev runs, the raw response is kept
(market.artifact_storage, local-fs://): the figures are public records the
sec.edgar rights profile allows storing, so the filing data behind every
fact can be reopened and is restorable (V35).
"""

import asyncio
import datetime as dt
import hashlib
import sys

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_session_factory
from app.modules.market import artifact_storage
from app.modules.market.connectors.base import Quarantined, validate_and_parse
from app.modules.market.connectors.sec_company_facts.client import SecAccessStopped
from app.modules.market.connectors.sec_company_facts.mapping import FundamentalCandidate
from app.modules.market.connectors.sec_company_facts.reference_connector import (
    DATASET_CODE,
    SecCompanyFactsConnector,
)
from app.modules.market.models import Dataset, Source, SourceArtifact
from app.modules.market.pipeline.sec_fundamentals_ingest import (
    COVERED_COMPANIES,
    RIGHTS_PROFILE_CODE,
    SOURCE_CODE,
    SecIngestSkipped,
    collapse_filings,
    ingest_sec_fundamental,
)
from app.modules.rights.models import RightsProfile


async def _artifact(
    session: AsyncSession, raw: bytes, modified: dt.datetime | None
) -> SourceArtifact:
    source = (
        await session.execute(select(Source).where(Source.code == SOURCE_CODE))
    ).scalar_one_or_none()
    if source is None:
        source = Source(code=SOURCE_CODE, name="SEC EDGAR")
        session.add(source)
        await session.flush()
    dataset = (
        await session.execute(
            select(Dataset).where(Dataset.source_id == source.id, Dataset.code == DATASET_CODE)
        )
    ).scalar_one_or_none()
    if dataset is None:
        dataset = Dataset(source_id=source.id, code=DATASET_CODE, name="XBRL company facts")
        session.add(dataset)
        await session.flush()
    sha256 = hashlib.sha256(raw).hexdigest()
    artifact = SourceArtifact(
        dataset_id=dataset.id, sha256=sha256, storage_ref=artifact_storage.save(sha256, raw),
        media_type="application/json", byte_length=len(raw),
        retrieved_at=dt.datetime.now(dt.UTC), source_modified_at=modified,
    )
    session.add(artifact)
    await session.flush()
    return artifact


async def _already_read(session: AsyncSession, raw: bytes) -> bool:
    sha256 = hashlib.sha256(raw).hexdigest()
    return (
        await session.execute(
            select(SourceArtifact.id)
            .join(Dataset, Dataset.id == SourceArtifact.dataset_id)
            .join(Source, Source.id == Dataset.source_id)
            .where(Source.code == SOURCE_CODE, SourceArtifact.sha256 == sha256)
            .limit(1)
        )
    ).first() is not None


async def run() -> int:
    problems: list[str] = []
    factory = get_session_factory()
    async with factory() as session, httpx.AsyncClient() as client:
        profile = (
            await session.execute(
                select(RightsProfile).where(RightsProfile.code == RIGHTS_PROFILE_CODE)
            )
        ).scalar_one_or_none()
        if profile is None:
            print(
                f"PAGE: rights profile {RIGHTS_PROFILE_CODE} missing - run seed_dev",
                file=sys.stderr,
            )
            return 1
        for company in COVERED_COMPANIES:
            connector = SecCompanyFactsConnector(client, cik=company.cik, ticker=company.sec_ticker)
            try:
                payload = await connector.acquire()
            except SecAccessStopped as exc:
                problems.append(str(exc))
                break
            except httpx.HTTPError as exc:
                problems.append(f"{company.sec_ticker}: fetch failed ({type(exc).__name__})")
                continue
            parsed = validate_and_parse(connector, payload)
            if isinstance(parsed, Quarantined):
                problems.append(f"{company.sec_ticker}: quarantined {parsed.reasons}")
                continue
            if await _already_read(session, payload.raw_bytes):
                print(f"SEC {company.sec_ticker}: unchanged since the last read.")
                continue
            issues = [r for r in parsed if not isinstance(r, FundamentalCandidate)]
            facts = collapse_filings(r for r in parsed if isinstance(r, FundamentalCandidate))
            artifact = await _artifact(session, payload.raw_bytes, payload.source_modified_at)
            stored = skipped = 0
            for candidate in facts:
                outcome = await ingest_sec_fundamental(
                    session, candidate=candidate, company=company,
                    source_artifact_id=artifact.id, rights_profile_id=profile.id,
                    fetched_at=payload.fetched_at,
                )
                if isinstance(outcome, SecIngestSkipped):
                    skipped += 1
                    problems.append(f"{company.sec_ticker}: skipped ({outcome.reason})")
                    break
                stored += 1
            await session.commit()
            print(
                f"SEC {company.sec_ticker}: {stored} figure(s) read, {skipped} skipped, "
                f"{len(issues)} unreadable row(s)."
            )
    for problem in problems:
        print(f"PAGE: SEC fundamentals: {problem}", file=sys.stderr)
    return 1 if problems else 0


def main() -> None:
    sys.exit(asyncio.run(run()))


if __name__ == "__main__":
    main()
