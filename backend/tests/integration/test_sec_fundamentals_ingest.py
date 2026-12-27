"""End-to-end: SEC company facts (captured AAPL response) -> collapse ->
identity resolve -> accepted_fact (plan item 5.1, G18; TAL-DATA-REG-003).

Proves: each figure becomes one fact naming the filing that stated it, as
issuer-reported; reading the same filings again adds nothing; a later
filing with a different value supersedes the original (a restatement,
both kept); a share Talvrin does not hold under the exact ticker alias is
skipped, never created; and no store right means nothing is written.
"""

import dataclasses
import datetime as dt
import uuid
from decimal import Decimal
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.market.connectors.sec_company_facts.mapping import (
    BASIS_ISSUER_REPORTED,
    METRIC_REVENUE,
    FundamentalCandidate,
    parse_company_facts,
)
from app.modules.market.models import AcceptedFact, Dataset, Source, SourceArtifact
from app.modules.market.pipeline.ingest_tail import IngestOutcome
from app.modules.market.pipeline.sec_fundamentals_ingest import (
    CoveredCompany,
    SecIngestSkipped,
    collapse_filings,
    ingest_sec_fundamental,
)
from app.modules.reference.models import Instrument, InstrumentAlias, Issuer
from app.modules.rights.models import RightsGrant, RightsProfile

_FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "sec_companyfacts_CIK0000320193.json"


async def _seed(session: AsyncSession, *, store: bool = True) -> tuple[CoveredCompany, uuid.UUID]:
    issuer = Issuer(name="Apple Inc. (test)", country_code="US", status="ACTIVE")
    session.add(issuer)
    await session.flush()
    instrument = Instrument(
        issuer_id=issuer.id, instrument_type="EQUITY_COMMON", name="Apple Inc. (test)",
        currency_code="USD", status="ACTIVE",
    )
    session.add(instrument)
    await session.flush()
    alias = f"TEST{uuid.uuid4().hex[:6].upper()}:AAPL"
    session.add(
        InstrumentAlias(instrument_id=instrument.id, alias_type="TICKER", alias_value=alias)
    )
    profile = RightsProfile(code=f"sec.edgar.test.{uuid.uuid4().hex[:8]}", status="ACTIVE")
    session.add(profile)
    await session.flush()
    if store:
        session.add(
            RightsGrant(rights_profile_id=profile.id, action="store", permission_state="ALLOW")
        )
    await session.flush()
    return CoveredCompany(alias, 320193, "AAPL"), profile.id


async def _artifact(session: AsyncSession) -> SourceArtifact:
    source = Source(code=f"sec-edgar-test-{uuid.uuid4().hex[:8]}", name="SEC EDGAR (test)")
    session.add(source)
    await session.flush()
    dataset = Dataset(source_id=source.id, code="companyfacts", name="XBRL company facts")
    session.add(dataset)
    await session.flush()
    artifact = SourceArtifact(
        dataset_id=dataset.id, sha256="e" * 64, storage_ref="test://sec-fixture",
        media_type="application/json", byte_length=1, retrieved_at=dt.datetime.now(dt.UTC),
    )
    session.add(artifact)
    await session.flush()
    return artifact


def _revenue(fy_end: dt.date) -> list[FundamentalCandidate]:
    rows = parse_company_facts(_FIXTURE.read_bytes())
    return [
        c for c in collapse_filings(r for r in rows if isinstance(r, FundamentalCandidate))
        if c.metric_id == METRIC_REVENUE and c.period_end == fy_end
    ]


async def _ingest(
    session: AsyncSession, candidate: FundamentalCandidate, company: CoveredCompany,
    profile_id: uuid.UUID, artifact_id: uuid.UUID,
) -> IngestOutcome | SecIngestSkipped:
    return await ingest_sec_fundamental(
        session, candidate=candidate, company=company, source_artifact_id=artifact_id,
        rights_profile_id=profile_id, fetched_at=dt.datetime.now(dt.UTC),
    )


async def _facts(session: AsyncSession, subject_id: uuid.UUID) -> list[AcceptedFact]:
    return list(
        (
            await session.execute(
                select(AcceptedFact)
                .where(AcceptedFact.subject_id == subject_id)
            )
        ).scalars()
    )


async def test_a_filed_figure_becomes_one_issuer_reported_fact_naming_its_filing(
    db_session: AsyncSession,
) -> None:
    company, profile_id = await _seed(db_session)
    artifact = await _artifact(db_session)
    [fy2025] = _revenue(dt.date(2025, 9, 27))

    first = await _ingest(db_session, fy2025, company, profile_id, artifact.id)
    assert isinstance(first, IngestOutcome)
    assert first.reconciliation.decision == "ACCEPTED"
    fact = await db_session.get(AcceptedFact, first.reconciliation.accepted_fact_id)
    assert fact is not None
    assert fact.value["value"] == "416161000000"
    assert fact.value["unit"] == "USD"
    assert fact.value["accession"] == "0000320193-25-000079"
    assert fact.value["form"] == "10-K"
    assert fact.value["basis"] == BASIS_ISSUER_REPORTED
    assert fact.value["source_url"].startswith(
        "https://www.sec.gov/Archives/edgar/data/320193/000032019325000079/"
    )
    assert fact.valid_range.lower == dt.datetime(2024, 9, 29, tzinfo=dt.UTC)
    assert fact.valid_range.upper == dt.datetime(2025, 9, 28, tzinfo=dt.UTC)

    # The same filing read again (the next run, or a re-run) adds nothing.
    again = await _ingest(db_session, fy2025, company, profile_id, artifact.id)
    assert isinstance(again, IngestOutcome)
    assert again.reconciliation.decision == "NO_CHANGE"
    assert len(await _facts(db_session, fact.subject_id)) == 1


async def test_a_restatement_supersedes_the_original_and_both_are_kept(
    db_session: AsyncSession,
) -> None:
    company, profile_id = await _seed(db_session)
    artifact = await _artifact(db_session)
    [original] = _revenue(dt.date(2025, 9, 27))
    restated = dataclasses.replace(
        original, accession="0000320193-27-000001", filed=dt.date(2027, 1, 30),
        value=Decimal("416000000000"), accepted_at=None, primary_document=None,
    )

    first = await _ingest(db_session, original, company, profile_id, artifact.id)
    second = await _ingest(db_session, restated, company, profile_id, artifact.id)
    assert isinstance(first, IngestOutcome) and isinstance(second, IngestOutcome)
    assert second.reconciliation.decision == "ACCEPTED"
    assert second.reconciliation.accepted_fact_id != first.reconciliation.accepted_fact_id

    old = await db_session.get(AcceptedFact, first.reconciliation.accepted_fact_id)
    new = await db_session.get(AcceptedFact, second.reconciliation.accepted_fact_id)
    assert old is not None and new is not None
    await db_session.refresh(old)
    assert old.status == "SUPERSEDED"
    assert old.value["value"] == "416161000000"
    assert new.status == "ACTIVE"
    assert new.value["value"] == "416000000000"
    assert new.value["accession"] == "0000320193-27-000001"
    # No acceptance record for the filing: stated as unknown, never guessed.
    assert new.value["accepted_at"] == ""


async def test_a_share_not_held_under_its_exact_ticker_is_skipped_never_created(
    db_session: AsyncSession,
) -> None:
    _, profile_id = await _seed(db_session)
    artifact = await _artifact(db_session)
    [fy2025] = _revenue(dt.date(2025, 9, 27))
    unknown = CoveredCompany(f"NOWHERE{uuid.uuid4().hex[:6]}:AAPL", 320193, "AAPL")
    before = (await db_session.execute(select(func.count()).select_from(Instrument))).scalar_one()

    outcome = await _ingest(db_session, fy2025, unknown, profile_id, artifact.id)

    assert isinstance(outcome, SecIngestSkipped)
    after = (await db_session.execute(select(func.count()).select_from(Instrument))).scalar_one()
    assert after == before


async def test_a_figure_for_another_company_or_without_a_store_right_is_not_written(
    db_session: AsyncSession,
) -> None:
    company, _ = await _seed(db_session)
    _, no_store = await _seed(db_session, store=False)
    artifact = await _artifact(db_session)
    [fy2025] = _revenue(dt.date(2025, 9, 27))

    denied = await _ingest(db_session, fy2025, company, no_store, artifact.id)
    assert isinstance(denied, SecIngestSkipped)
    assert "store" in denied.reason

    other = dataclasses.replace(company, cik=789019)
    wrong = await _ingest(db_session, fy2025, other, no_store, artifact.id)
    assert wrong == SecIngestSkipped(reason="figure is for a different CIK")
