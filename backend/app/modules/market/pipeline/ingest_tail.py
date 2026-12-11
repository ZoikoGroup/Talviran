"""Shared tail of every metric-specific ingest function: get-or-create the
SourceObservation row, then reconcile and publish.

Everything before this point (the rights check, and identity resolution or
its equivalent deterministic subject_id derivation) differs per metric and
stays in that metric's own ingest_*_candidate function — only the part that
was already byte-for-byte identical between stages.py and curve_ingest.py
lives here, so a third, fourth, fifth metric doesn't copy-paste it again.
"""

import datetime as dt
import hashlib
import json
import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import Range
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.market.models import Dataset, Source, SourceArtifact, SourceObservation
from app.modules.market.pipeline.reconcile import (
    CandidateObservation,
    ReconciliationOutcome,
    reconcile_and_publish,
)
from app.modules.market.pipeline.reconciliation_policy import ReconciliationPolicy


@dataclass(frozen=True)
class IngestOutcome:
    observation_id: uuid.UUID
    reconciliation: ReconciliationOutcome


async def _gather_candidates(
    session: AsyncSession,
    *,
    subject_id: uuid.UUID,
    metric_id: str,
    valid_from: dt.date | None,
    this_observation_id: uuid.UUID,
    this_source_code: str,
    this_value: dict[str, Any],
) -> list[CandidateObservation]:
    """Every source's observation for the same real-world subject/metric/day
    - not just the one just ingested. Found via a real gap: every caller
    used to hand reconcile_and_publish a single-element candidate list, so
    its cross-source grouping/CONFLICT/tolerance logic (fully built and
    unit-tested) was structurally unreachable from real ingestion - a
    second source's slightly different value silently "superseded" the
    first's as an ordinary value change, never compared against it at all.

    valid_from=None skips gathering and returns just this observation,
    matching every caller's behavior before this existed - no real caller
    passes None today (every metric sets it to a real date), but there's
    no reliable "same real-world period" signal to gather siblings by if
    one ever does.
    """
    this_candidate = CandidateObservation(
        observation_id=this_observation_id, source_code=this_source_code, value=this_value
    )
    if valid_from is None:
        return [this_candidate]

    rows = (
        await session.execute(
            select(SourceObservation.id, SourceObservation.raw_value, Source.code)
            .join(SourceArtifact, SourceObservation.source_artifact_id == SourceArtifact.id)
            .join(Dataset, SourceArtifact.dataset_id == Dataset.id)
            .join(Source, Dataset.source_id == Source.id)
            .where(
                SourceObservation.subject_id == subject_id,
                SourceObservation.metric_id == metric_id,
                SourceObservation.valid_from == valid_from,
                Source.code != this_source_code,
            )
            .order_by(SourceObservation.observed_at.desc(), SourceObservation.id.desc())
        )
    ).all()

    # One candidate per source: each source's latest statement for the
    # period. A source that revised its own value (see ingest_and_reconcile)
    # keeps the earlier observation stored, but that earlier value is no
    # longer what the source says - counting it would make a source disagree
    # with itself. The source being ingested is represented by this very
    # observation, which is its current statement even when it re-serves an
    # older value.
    candidates = [this_candidate]
    seen_sources = {this_source_code}
    for obs_id, raw_value, code in rows:
        if code in seen_sources:
            continue
        seen_sources.add(code)
        candidates.append(
            CandidateObservation(observation_id=obs_id, source_code=code, value=raw_value)
        )
    return candidates


def _revision_key(semantic_observation_key: str, value: dict[str, Any]) -> str:
    """The key a source's revised value for an already-observed period is
    stored under: the period's own key plus the value, so each distinct
    value a source states for the period is kept once and re-serving any of
    them stays idempotent."""
    raw = f"{semantic_observation_key}:{json.dumps(value, sort_keys=True, default=str)}"
    return hashlib.sha256(raw.encode()).hexdigest()


async def ingest_and_reconcile(
    session: AsyncSession,
    *,
    source_artifact_id: uuid.UUID,
    source_code: str,
    rights_profile_id: uuid.UUID,
    subject_type: str,
    subject_id: uuid.UUID,
    metric_id: str,
    semantic_observation_key: str,
    value: dict[str, Any],
    valid_from: dt.date | None,
    valid_range: Range[dt.datetime],
    fetched_at: dt.datetime,
    policy: ReconciliationPolicy,
) -> IngestOutcome:
    existing = (
        await session.execute(
            select(SourceObservation).where(
                SourceObservation.semantic_observation_key == semantic_observation_key
            )
        )
    ).scalar_one_or_none()

    if existing is not None and existing.raw_value != value:
        # The source now states a different value for a period it already
        # gave us: a revision (a restated statistic, a corrected price). The
        # key names the period, not the value, so reusing the stored row
        # here silently dropped every revision and kept the old value
        # published (found 2026-12-10, plan item 1.9 / V06). The original
        # observation stays as it was; the revision is a new one.
        semantic_observation_key = _revision_key(semantic_observation_key, value)
        existing = (
            await session.execute(
                select(SourceObservation).where(
                    SourceObservation.semantic_observation_key == semantic_observation_key
                )
            )
        ).scalar_one_or_none()

    if existing is not None:
        observation_id = existing.id
    else:
        observation = SourceObservation(
            source_artifact_id=source_artifact_id,
            rights_profile_id=rights_profile_id,
            subject_type=subject_type,
            subject_id=subject_id,
            metric_id=metric_id,
            semantic_observation_key=semantic_observation_key,
            raw_value=value,
            valid_from=valid_from,
            observed_at=fetched_at,
        )
        session.add(observation)
        await session.flush()
        observation_id = observation.id

    candidates = await _gather_candidates(
        session,
        subject_id=subject_id,
        metric_id=metric_id,
        valid_from=valid_from,
        this_observation_id=observation_id,
        this_source_code=source_code,
        this_value=value,
    )

    reconciliation = await reconcile_and_publish(
        session,
        subject_type=subject_type,
        subject_id=subject_id,
        metric_id=metric_id,
        candidates=candidates,
        policy=policy,
        valid_range=valid_range,
        knowledge_time=fetched_at,
    )

    return IngestOutcome(observation_id=observation_id, reconciliation=reconciliation)
