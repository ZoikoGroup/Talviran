"""Loads Talvrin's document corpus end to end: acquires, parses and embeds
the UK DMO PDFs that chat's document answers search.

- Price/Yield and Accrued Interest Calculation Examples (yldconv.pdf)
- GEMM Guidebook: roles of the DMO and Primary Dealers (guidebook200921.pdf)
- Formulae for Calculating Gilt Prices from Yields, 4th edition (yldeqns_v4.pdf),
  added 2026-12-10: yldconv.pdf is worked-example tables only, so without
  it a "how is the yield calculated" question had no prose to answer from.

Runs automatically as the "DMO documents" step of every production refresh
(scripts/run_ingestion_worker.py, four times a day), so a server loads them
on its first refresh after deploy with no manual step, and a new edition the
DMO publishes is picked up the same way. Before this, nothing loaded them in
production and every document question got the "no data" reply (found live
2026-12-09).

Also runnable by hand, e.g. right after a deploy instead of waiting for the
next refresh:
    uv run python -m scripts.load_documents

Needs GEMINI_API_KEY in .env (embeddings) and outbound HTTPS to dmo.gov.uk
and the Gemini API. Safe to re-run: identical bytes reuse the stored
version, an unchanged parser reuses the parsed chunks, and a chunk that
already has an embedding is left alone.
"""

import asyncio
from collections.abc import Awaitable, Callable

import httpx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.db import get_session_factory
from app.modules.evidence.models import (
    Document,
    DocumentChunk,
    DocumentVersion,
    ParsedDocumentVersion,
)
from app.modules.evidence.pipeline.embed import EmbedRejected, embed_chunk
from app.modules.evidence.pipeline.parse import ParseRejected, parse_document_version
from scripts import ingest_gemm_guidebook, ingest_methodology_doc, ingest_yield_formulae
from scripts._connector_registry import SourceRunReport

SOURCE_NAME = "DMO documents"

_DOCUMENTS: tuple[tuple[Callable[[], Awaitable[None]], str], ...] = (
    (ingest_methodology_doc.main, ingest_methodology_doc._DOCUMENT_TITLE),
    (ingest_gemm_guidebook.main, ingest_gemm_guidebook.DOCUMENT_TITLE),
    (ingest_yield_formulae.main, ingest_yield_formulae.DOCUMENT_TITLE),
)


async def _parse_and_embed(title: str, api_key: str) -> str | None:
    """Parses the newest stored version of one document and embeds its
    chunks. Returns a problem, or None when every chunk is embedded."""
    factory = get_session_factory()
    async with factory() as session:
        version_id = (
            await session.execute(
                select(DocumentVersion.id)
                .join(Document, Document.id == DocumentVersion.document_id)
                .where(Document.title == title)
                .order_by(DocumentVersion.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if version_id is None:
            return "no stored version"

        parsed = await parse_document_version(session, document_version_id=version_id)
        await session.commit()
        if isinstance(parsed, ParseRejected):
            return f"parse rejected: {parsed.reason}"

        chunk_ids = (
            (
                await session.execute(
                    select(DocumentChunk.id).where(
                        DocumentChunk.parsed_document_version_id
                        == parsed.parsed_document_version_id
                    )
                )
            )
            .scalars()
            .all()
        )
        async with httpx.AsyncClient() as http:
            for chunk_id in chunk_ids:
                result = await embed_chunk(session, chunk_id=chunk_id, http=http, api_key=api_key)
                await session.commit()
                if isinstance(result, EmbedRejected):
                    print(f"  chunk {chunk_id}: embed rejected: {result.reason}")

        embedded = (
            await session.execute(
                select(func.count(DocumentChunk.id)).where(
                    DocumentChunk.parsed_document_version_id == parsed.parsed_document_version_id,
                    DocumentChunk.embedding.is_not(None),
                )
            )
        ).scalar_one()
        print(f"  {parsed.chunk_count} chunks, {embedded} embedded")
        if embedded != len(chunk_ids):
            return f"only {embedded} of {len(chunk_ids)} chunks embedded"
        return None


async def load_all() -> list[str]:
    """Acquires, parses and embeds every document. Returns the problems;
    empty when every document is fully loaded."""
    settings = get_settings()
    if not settings.gemini_api_key:
        return ["GEMINI_API_KEY is not set in .env"]
    api_key = settings.gemini_api_key.get_secret_value()

    problems: list[str] = []
    for acquire, title in _DOCUMENTS:
        print(f"== {title}")
        try:
            await acquire()
            problem = await _parse_and_embed(title, api_key)
        except (Exception, SystemExit) as exc:  # noqa: BLE001 - one document must not stop the rest
            problem = f"{type(exc).__name__}: {exc}"
        if problem:
            print(f"  FAILED: {problem}")
            problems.append(f"{title}: {problem}")
    return problems


async def corpus_complete(session: AsyncSession) -> bool:
    """True when every document has a parsed version whose chunks are all
    embedded - what chat's document search needs."""
    for _, title in _DOCUMENTS:
        counts = (
            await session.execute(
                select(func.count(DocumentChunk.id), func.count(DocumentChunk.embedding))
                .join(
                    ParsedDocumentVersion,
                    ParsedDocumentVersion.id == DocumentChunk.parsed_document_version_id,
                )
                .join(
                    DocumentVersion, DocumentVersion.id == ParsedDocumentVersion.document_version_id
                )
                .join(Document, Document.id == DocumentVersion.document_id)
                .where(Document.title == title)
            )
        ).one()
        if counts[0] == 0 or counts[0] != counts[1]:
            return False
    return True


async def refresh_step(session: AsyncSession) -> SourceRunReport:
    """The ingestion worker's "DMO documents" step. Pages only when chat
    would be left without documents: a failed fetch while every document
    is already loaded (dmo.gov.uk briefly down, say) is logged, not
    paged, since nothing a user sees has changed."""
    problems = await load_all()
    report = SourceRunReport(source=SOURCE_NAME, ingested=len(_DOCUMENTS) - len(problems))
    if problems and not await corpus_complete(session):
        report.problems.extend(problems)
    elif problems:
        print(
            f"NOTE: {SOURCE_NAME}: refresh failed but the stored documents are complete: {problems}"
        )
    return report


async def main() -> int:
    problems = await load_all()
    print("DONE: all documents loaded" if not problems else f"FAILED: {problems}")
    return 0 if not problems else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
