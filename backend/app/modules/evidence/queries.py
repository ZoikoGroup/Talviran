"""Read-only evidence retrieval queries (EVID-001 §12) - mirrors market/
queries.py and calculation/queries.py's own separation of concerns: pure
reads here, rights/policy checks are the caller's job (evidence/service.py,
or whatever assembles an EvidenceBundle later), not baked into the query
layer itself.
"""

import datetime as dt
from typing import Any

from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.evidence.models import (
    QUALITY_FAILED,
    QUALITY_QUARANTINED,
    STATUS_DOCUMENT_VERSION_WITHDRAWN,
    DocumentChunk,
    DocumentVersion,
    ParsedDocumentVersion,
)
from app.modules.market.models import SourceArtifact


def _cut(
    stmt: Select[Any], *, public_by: dt.datetime | None, recorded_by: dt.datetime | None
) -> Select[Any]:
    """Past replay (plan item 2.5, IX-08): keep only document versions in
    the replay at the cutoff. public_by - market replay: the version was
    provably public by then, by the publication time it states or, when it
    states none, the source's last change or Talvrin's fetch, whichever is
    earlier (the same "no later than" rule as market/replay.py); a version
    with no such proof is left out, never assumed in. recorded_by - system
    replay: Talvrin had fetched it by then. Expects DocumentVersion joined.
    """
    if public_by is not None:
        public_time = func.coalesce(
            DocumentVersion.published_at,
            func.least(SourceArtifact.source_modified_at, DocumentVersion.retrieved_at),
        )
        stmt = stmt.join(
            SourceArtifact, SourceArtifact.id == DocumentVersion.source_artifact_id
        ).where(public_time <= public_by)
    if recorded_by is not None:
        stmt = stmt.where(DocumentVersion.retrieved_at <= recorded_by)
    return stmt


async def search_chunks_by_text(
    session: AsyncSession,
    *,
    query_text: str,
    limit: int = 10,
    min_rank: float | None = None,
    public_by: dt.datetime | None = None,
    recorded_by: dt.datetime | None = None,
) -> list[DocumentChunk]:
    """Lexical retrieval - EVID-001 §12.1's launch full-text-search
    implementation, ranked by ts_rank against the stored search_vector
    (migration 0024).

    Excludes withdrawn document versions and failed/quarantined parses -
    "withdrawn/quarantined docs excluded from normal retrieval" (§12.2).
    Superseded versions are NOT excluded here: they remain valid
    historical evidence, unlike withdrawn/quarantined content the
    platform has already marked unusable.

    min_rank filters out weak matches - a real gap found live (2026-09-25):
    "AND-matching is its own relevance filter" was the original assumption
    here, but plainto_tsquery ANDs on whatever's LEFT after English
    stopword removal, and a short query can reduce to a single common
    word ("what's your name" -> just "name", "inflation rate" -> "rate"),
    which then matches ANY chunk containing that word, however unrelated.
    Measured against the real corpus: genuine on-topic matches land at
    ts_rank 0.19-0.82; the two real false positives found live land at
    0.002 and 0.087 - the same "measure the real gap, pick a value in the
    middle" approach _MAX_SEMANTIC_MATCH_DISTANCE used for semantic
    search. None (the default) means no filtering, matching
    search_chunks_by_vector's own max_distance convention.
    """
    tsquery = func.plainto_tsquery("english", query_text)
    rank = func.ts_rank(DocumentChunk.search_vector, tsquery)
    stmt = (
        select(DocumentChunk)
        .join(
            ParsedDocumentVersion,
            ParsedDocumentVersion.id == DocumentChunk.parsed_document_version_id,
        )
        .join(DocumentVersion, DocumentVersion.id == ParsedDocumentVersion.document_version_id)
        .where(
            DocumentChunk.search_vector.op("@@")(tsquery),
            DocumentVersion.status != STATUS_DOCUMENT_VERSION_WITHDRAWN,
            ParsedDocumentVersion.extraction_quality.not_in([QUALITY_FAILED, QUALITY_QUARANTINED]),
        )
        .order_by(rank.desc())
        .limit(limit)
    )
    if min_rank is not None:
        stmt = stmt.where(rank >= min_rank)
    stmt = _cut(stmt, public_by=public_by, recorded_by=recorded_by)
    return list((await session.execute(stmt)).scalars().all())


async def search_chunks_by_vector(
    session: AsyncSession,
    *,
    query_embedding: list[float],
    limit: int = 10,
    max_distance: float | None = None,
) -> list[DocumentChunk]:
    """Semantic retrieval - EVID-001 §12.1's pgvector half, ranked by
    cosine distance (migration 59e91ab651d2). Takes an already-computed
    query embedding, not raw text - embedding a query is an external API
    call, which doesn't belong in a pure-read query function (see
    evidence/pipeline/embed.py's search_chunks_by_semantic_query for the
    orchestrating wrapper that does both).

    Only chunks with a non-null embedding can ever match - a chunk that
    hasn't been through the embedding pipeline yet is absent from semantic
    results, not an error. Same withdrawn/quarantined exclusion as
    search_chunks_by_text (§12.2).

    max_distance filters out weak nearest-neighbour matches - vector
    search always returns *a* closest chunk, even for a query with no
    real relationship to anything in the corpus (confirmed live: "hi"
    against the accrued-interest corpus lands at cosine distance ~0.52,
    while genuinely relevant queries land at ~0.23-0.33 - a real,
    measured gap, not a guessed number). None (the default) means no
    filtering, for callers that want raw nearest-neighbour results (e.g.
    a UI that shows a confidence score itself).
    """
    scored = await search_scored_chunks_by_vector(
        session, query_embedding=query_embedding, limit=limit, max_distance=max_distance
    )
    return [chunk for chunk, _ in scored]


async def search_scored_chunks_by_vector(
    session: AsyncSession,
    *,
    query_embedding: list[float],
    limit: int = 10,
    max_distance: float | None = None,
    public_by: dt.datetime | None = None,
    recorded_by: dt.datetime | None = None,
) -> list[tuple[DocumentChunk, float]]:
    """search_chunks_by_vector with each chunk's cosine distance, closest
    first - for a caller that weighs one candidate against another."""
    distance = DocumentChunk.embedding.cosine_distance(query_embedding)
    stmt = (
        select(DocumentChunk, distance.label("distance"))
        .join(
            ParsedDocumentVersion,
            ParsedDocumentVersion.id == DocumentChunk.parsed_document_version_id,
        )
        .join(DocumentVersion, DocumentVersion.id == ParsedDocumentVersion.document_version_id)
        .where(
            DocumentChunk.embedding.is_not(None),
            DocumentVersion.status != STATUS_DOCUMENT_VERSION_WITHDRAWN,
            ParsedDocumentVersion.extraction_quality.not_in([QUALITY_FAILED, QUALITY_QUARANTINED]),
        )
        .order_by(distance)
        .limit(limit)
    )
    if max_distance is not None:
        stmt = stmt.where(distance <= max_distance)
    stmt = _cut(stmt, public_by=public_by, recorded_by=recorded_by)
    return [(row[0], float(row[1])) for row in (await session.execute(stmt)).all()]
