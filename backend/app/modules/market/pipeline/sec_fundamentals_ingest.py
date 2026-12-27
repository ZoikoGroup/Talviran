"""Orchestrates SEC company facts (connectors/sec_company_facts) through
the stages this module owns: rights check -> identity resolve ->
observation write -> reconcile/publish (plan item 5.1, G18).

Identity: the covered share is found by its exact TICKER alias, and only
through COVERED_COMPANIES, whose CIK the connector has already confirmed
against SEC's own ticker list - never by company name, never created.

What is a fact: one company's figure for one period, in one unit. A filing
re-reports earlier years as comparatives, so collapse_filings keeps, per
figure and period, only the filings that changed the number - the first to
state a value is its source, an unchanged re-report adds nothing, and a
later different value is a restatement that supersedes it through the
normal revision path (ingest_tail's revision key, reconcile). Each fact's
value names the filing (accession, form, filed date) that stated it.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import uuid
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass

from sqlalchemy.dialects.postgresql import Range
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.market.connectors.sec_company_facts.mapping import (
    BASIS_ISSUER_REPORTED,
    FundamentalCandidate,
)
from app.modules.market.pipeline.equity_ingest import (
    ALIAS_TYPE_TICKER,
    SUBJECT_TYPE_INSTRUMENT,
)
from app.modules.market.pipeline.identity_resolution import (
    ResolvedIdentity,
    resolve_instrument_by_alias,
)
from app.modules.market.pipeline.ingest_tail import IngestOutcome, ingest_and_reconcile
from app.modules.market.pipeline.reconciliation_policy import DEFAULT_POLICIES
from app.modules.rights.engine import RightsDecision, evaluate_action

SOURCE_CODE = "sec-edgar"
RIGHTS_PROFILE_CODE = "sec.edgar"


@dataclass(frozen=True)
class CoveredCompany:
    #: The covered share's TICKER alias in reference (EXCHANGE:SYMBOL).
    ticker_alias: str
    cik: int
    #: The symbol SEC lists for the CIK (the connector's identity check).
    sec_ticker: str


#: Talvrin's covered shares that file with the SEC (scripts/seed_dev.py
#: PILOT_EQUITIES). Each CIK was checked live on 2026-12-27 against SEC's
#: own record (data.sec.gov/submissions), which lists the ticker.
COVERED_COMPANIES: tuple[CoveredCompany, ...] = (
    CoveredCompany("NASDAQ:AAPL", 320193, "AAPL"),
    CoveredCompany("NASDAQ:MSFT", 789019, "MSFT"),
    CoveredCompany("NASDAQ:VOD", 839923, "VOD"),
    CoveredCompany("NYSE:BP", 313807, "BP"),
    CoveredCompany("NASDAQ:AZN", 901832, "AZN"),
)


@dataclass(frozen=True)
class SecIngestSkipped:
    reason: str


def collapse_filings(candidates: Iterable[FundamentalCandidate]) -> list[FundamentalCandidate]:
    """Per (metric, period), in filing order: one unit (the one the newest
    filing uses), and only the filings whose value differs from the one
    before. Pure; the order returned is the order to ingest in."""
    groups: dict[tuple[str, dt.date | None, dt.date], list[FundamentalCandidate]] = (
        defaultdict(list)
    )
    for c in candidates:
        groups[(c.metric_id, c.period_start, c.period_end)].append(c)
    out: list[FundamentalCandidate] = []
    for rows in groups.values():
        rows.sort(key=lambda c: (c.filed, c.accession))
        unit = rows[-1].unit
        previous = None
        for c in rows:
            if c.unit != unit or c.value == previous:
                continue
            out.append(c)
            previous = c.value
    out.sort(key=lambda c: (c.filed, c.accession, c.metric_id, c.period_end))
    return out


def fundamental_value(candidate: FundamentalCandidate) -> dict[str, str]:
    return {
        "cik": str(candidate.cik),
        "entity_name": candidate.entity_name,
        "taxonomy": candidate.taxonomy,
        "concept": candidate.concept,
        "unit": candidate.unit,
        "period_start": candidate.period_start.isoformat() if candidate.period_start else "",
        "period_end": candidate.period_end.isoformat(),
        "fiscal_year": str(candidate.fiscal_year or ""),
        "value": str(candidate.value),
        "accession": candidate.accession,
        "form": candidate.form,
        "filed": candidate.filed.isoformat(),
        "accepted_at": candidate.accepted_at.isoformat() if candidate.accepted_at else "",
        "source_url": candidate.filing_url,
        "basis": BASIS_ISSUER_REPORTED,
    }


def _semantic_key(candidate: FundamentalCandidate) -> str:
    start = candidate.period_start.isoformat() if candidate.period_start else "instant"
    raw = (
        f"{SOURCE_CODE}:{candidate.cik}:{candidate.metric_id}:{start}:"
        f"{candidate.period_end.isoformat()}"
    )
    return hashlib.sha256(raw.encode()).hexdigest()


def _valid_range(candidate: FundamentalCandidate) -> Range[dt.datetime]:
    first = candidate.period_start or candidate.period_end
    lower = dt.datetime.combine(first, dt.time.min, tzinfo=dt.UTC)
    upper = dt.datetime.combine(
        candidate.period_end + dt.timedelta(days=1), dt.time.min, tzinfo=dt.UTC
    )
    return Range(lower=lower, upper=upper, bounds="[)")


async def ingest_sec_fundamental(
    session: AsyncSession,
    *,
    candidate: FundamentalCandidate,
    company: CoveredCompany,
    source_artifact_id: uuid.UUID,
    rights_profile_id: uuid.UUID,
    fetched_at: dt.datetime,
) -> IngestOutcome | SecIngestSkipped:
    if candidate.cik != company.cik:
        return SecIngestSkipped(reason="figure is for a different CIK")
    if await evaluate_action(session, "store", rights_profile_id) != RightsDecision.ALLOW:
        return SecIngestSkipped(
            reason=f"rights check denied 'store' for profile {rights_profile_id}"
        )
    identity = await resolve_instrument_by_alias(
        session, alias_type=ALIAS_TYPE_TICKER, alias_value=company.ticker_alias
    )
    if not isinstance(identity, ResolvedIdentity):
        return SecIngestSkipped(reason=identity.reason)
    return await ingest_and_reconcile(
        session,
        source_artifact_id=source_artifact_id,
        source_code=SOURCE_CODE,
        rights_profile_id=rights_profile_id,
        subject_type=SUBJECT_TYPE_INSTRUMENT,
        subject_id=identity.instrument_id,
        metric_id=candidate.metric_id,
        semantic_observation_key=_semantic_key(candidate),
        value=fundamental_value(candidate),
        valid_from=candidate.period_start or candidate.period_end,
        valid_range=_valid_range(candidate),
        fetched_at=fetched_at,
        policy=DEFAULT_POLICIES[candidate.metric_id],
    )
