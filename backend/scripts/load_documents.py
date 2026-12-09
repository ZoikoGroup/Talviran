"""Loads Talvrin's document corpus end to end: acquires, parses and embeds
both UK DMO PDFs that chat's document answers search.

- Price/Yield and Accrued Interest Calculation Examples (yldconv.pdf)
- GEMM Guidebook: roles of the DMO and Primary Dealers (guidebook200921.pdf)

Nothing else loads them. The deploy and the ingestion worker never do, and
the older per-step scripts parse and embed only the first PDF, so until this
runs a server has no documents and every document question gets the
"no data" reply (found live 2026-12-09).

Run once per server, after `uv run python -m scripts.seed_dev`:
    uv run python -m scripts.load_documents

Needs GEMINI_API_KEY in .env (embeddings) and outbound HTTPS to dmo.gov.uk
and the Gemini API. Safe to re-run: identical bytes reuse the stored
version, an unchanged parser reuses the parsed chunks, and a chunk that
already has an embedding is left alone. Exits 1 if any step fails.
"""

import asyncio

import httpx
from sqlalchemy import func, select

from app.core.config import get_settings
from app.core.db import get_session_factory
from app.modules.evidence.models import (
    Document,
    DocumentChunk,
    DocumentVersion,
)
from app.modules.evidence.pipeline.embed import EmbedRejected, embed_chunk
from app.modules.evidence.pipeline.parse import ParseRejected, parse_document_version
from scripts import ingest_gemm_guidebook, ingest_methodology_doc

_DOCUMENTS = (
    (ingest_methodology_doc.main, ingest_methodology_doc._DOCUMENT_TITLE),
    (ingest_gemm_guidebook.main, ingest_gemm_guidebook.DOCUMENT_TITLE),
)


async def _parse_and_embed(title: str, api_key: str) -> bool:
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
            print(f"  FAILED: no stored version of {title!r}")
            return False

        parsed = await parse_document_version(session, document_version_id=version_id)
        await session.commit()
        if isinstance(parsed, ParseRejected):
            print(f"  FAILED: parse rejected: {parsed.reason}")
            return False
        print(f"  parsed: {parsed.chunk_count} chunks, quality {parsed.extraction_quality}")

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
        rejected = 0
        async with httpx.AsyncClient() as http:
            for chunk_id in chunk_ids:
                result = await embed_chunk(session, chunk_id=chunk_id, http=http, api_key=api_key)
                await session.commit()
                if isinstance(result, EmbedRejected):
                    rejected += 1
                    print(f"  chunk {chunk_id}: embed rejected: {result.reason}")

        embedded = (
            await session.execute(
                select(func.count(DocumentChunk.id)).where(
                    DocumentChunk.parsed_document_version_id == parsed.parsed_document_version_id,
                    DocumentChunk.embedding.is_not(None),
                )
            )
        ).scalar_one()
        print(f"  embedded: {embedded} of {len(chunk_ids)} chunks")
        return rejected == 0 and embedded == len(chunk_ids)


async def main() -> int:
    settings = get_settings()
    if not settings.gemini_api_key:
        print("FAILED: GEMINI_API_KEY is not set in .env")
        return 1
    api_key = settings.gemini_api_key.get_secret_value()

    ok = True
    for acquire, title in _DOCUMENTS:
        print(f"== {title}")
        try:
            await acquire()
        except SystemExit as exc:
            print(f"  FAILED: {exc}")
            ok = False
            continue
        ok = await _parse_and_embed(title, api_key) and ok

    print("DONE: both documents loaded" if ok else "FAILED: see the lines above")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
