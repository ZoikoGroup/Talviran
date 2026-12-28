"""Plan item 2.5 step 4 (TAL-GAP-002 IX-08, TAL-GAP-001 AT06): a document
published after the cutoff never enters a past replay - not its evidence,
not its text - whatever period it reports on.

The document is the DMO's real "Formulae for calculating gilt prices from
yields" worked examples (tests/fixtures/dmo_yldconv.pdf, live-acquired
bytes), parsed by the real parser. Only its publication, last-change and
fetch times are set by each test, since those are what replay decides on.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import uuid
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.evidence.models import Document, DocumentVersion
from app.modules.evidence.pipeline.parse import ParseResult, parse_document_version
from app.modules.evidence.service import ResearchAnswer, assemble_research_answer
from app.modules.market import artifact_storage
from app.modules.market.models import Dataset, Source, SourceArtifact
from app.modules.rights.models import RightsGrant, RightsProfile
from tests.integration.test_evidence_research_answer import _seed_capability_and_jurisdiction

_FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "dmo_yldconv.pdf"
#: Words on the PDF's first page.
_TOPIC = "nominal redemption yields"


def _at(day: int, month: int = 1, hour: int = 12) -> dt.datetime:
    return dt.datetime(2026, month, day, hour, tzinfo=dt.UTC)


async def _seed_document(
    session: AsyncSession,
    *,
    published: dt.datetime | None,
    fetched: dt.datetime,
    changed: dt.datetime | None = None,
) -> str:
    """The real PDF as one parsed document version; returns its title."""
    content = _FIXTURE.read_bytes()
    sha256 = hashlib.sha256(content).hexdigest()
    source = Source(code=f"dmo-test-{uuid.uuid4().hex[:8]}", name="UK DMO (test)")
    session.add(source)
    await session.flush()
    dataset = Dataset(source_id=source.id, code="methodology-docs", name="Methodology Docs")
    session.add(dataset)
    await session.flush()
    artifact = SourceArtifact(
        dataset_id=dataset.id, sha256=sha256, storage_ref=artifact_storage.save(sha256, content),
        media_type="application/pdf", byte_length=len(content), retrieved_at=fetched,
        published_at=published, source_modified_at=changed,
    )
    session.add(artifact)
    profile = RightsProfile(code=f"dmo-docs-test-{uuid.uuid4().hex[:8]}", status="ACTIVE")
    session.add(profile)
    await session.flush()
    for action in ("store", "display"):
        session.add(
            RightsGrant(rights_profile_id=profile.id, action=action, permission_state="ALLOW")
        )
    title = f"DMO gilt price formulae (replay test {uuid.uuid4().hex[:6]})"
    document = Document(title=title, media_type="application/pdf")
    session.add(document)
    await session.flush()
    version = DocumentVersion(
        document_id=document.id, source_artifact_id=artifact.id, rights_profile_id=profile.id,
        retrieved_at=fetched, published_at=published,
    )
    session.add(version)
    await session.flush()
    assert isinstance(
        await parse_document_version(session, document_version_id=version.id), ParseResult
    )
    return title


async def _ask(session: AsyncSession, question: str) -> ResearchAnswer:
    return await assemble_research_answer(
        session, query_text=question, principal_id=None, account_id=None
    )


async def test_ix08_a_later_document_is_left_out_of_evidence_and_text(
    db_session: AsyncSession,
) -> None:
    """Published 1 Feb, cutoff 15 Jan: nothing from it is shown, only that
    a later document was left out. After 1 Feb it is in."""
    await _seed_capability_and_jurisdiction(db_session)
    title = await _seed_document(db_session, published=_at(1, 2), fetched=_at(2, 2))

    before = await _ask(db_session, f"What was public by 15 January 2026 about {_TOPIC}?")
    assert before.evidence_bundle_id is None and before.citations == []
    assert title not in before.text and "Calculating" not in before.text
    assert "No document Talvrin holds on this was public by the end of 2026-01-15" in before.text
    assert "came later is left out" in before.text

    after = await _ask(db_session, f"What was public by 10 February 2026 about {_TOPIC}?")
    assert after.evidence_bundle_id is not None
    assert [c.label for c in after.citations] == [title]
    assert "published 2026-02-01 12:00 UTC, as the source states" in after.text
    assert "cut on when each document became public" in after.text
    assert _TOPIC in after.text.lower()


async def test_system_replay_cuts_on_when_talvrin_fetched_it(db_session: AsyncSession) -> None:
    """Published 10 Jan, fetched 20 Jan: public by 15 Jan, but Talvrin did
    not hold it yet."""
    await _seed_capability_and_jurisdiction(db_session)
    title = await _seed_document(db_session, published=_at(10), fetched=_at(20))

    market = await _ask(db_session, f"What was public by 15 January 2026 about {_TOPIC}?")
    assert [c.label for c in market.citations] == [title]

    system = await _ask(db_session, f"What did Talvrin know on 15 January 2026 about {_TOPIC}?")
    assert system.evidence_bundle_id is None and title not in system.text
    assert "recorded by Talvrin by the end of 2026-01-15" in system.text

    later = await _ask(db_session, f"What did Talvrin know on 21 January 2026 about {_TOPIC}?")
    assert [c.label for c in later.citations] == [title]
    assert "fetched by Talvrin 2026-01-20 12:00 UTC" in later.text


async def test_with_no_stated_time_only_a_last_change_or_fetch_proves_it(
    db_session: AsyncSession,
) -> None:
    """No publication time stated; the file last changed 5 Jan and was
    fetched 20 Jan: public by 15 Jan on the last change. Without the last
    change it would be an unknown vintage, left out."""
    await _seed_capability_and_jurisdiction(db_session)
    title = await _seed_document(db_session, published=None, fetched=_at(20), changed=_at(5))

    answer = await _ask(db_session, f"What was public by 15 January 2026 about {_TOPIC}?")
    assert [c.label for c in answer.citations] == [title]
    assert "public no later than 2026-01-05 12:00 UTC (the source file's last change" in (
        answer.text
    )

    earlier = await _ask(db_session, f"What was public by 4 January 2026 about {_TOPIC}?")
    assert earlier.evidence_bundle_id is None and title not in earlier.text


async def test_a_document_topic_that_names_gilts_is_not_sent_to_the_gilt_curve(
    db_session: AsyncSession,
) -> None:
    """2026-12-25 E2E (D4): the document's own title, which names gilts,
    was answered from the gilt curve replay with the curve's name quoted
    back as if the user had typed it."""
    await _seed_capability_and_jurisdiction(db_session)
    title = await _seed_document(db_session, published=_at(1, 2), fetched=_at(2, 2))
    topic = "calculating prices for conventional gilts"  # the PDF's own heading

    before = await _ask(db_session, f"What was public by 15 January 2026 about {topic}?")
    assert "came later is left out" in before.text, before.text
    assert "spot curve" not in before.text and f"about {topic}?\"" in before.text

    after = await _ask(db_session, f"What was public by 10 February 2026 about {topic}?")
    assert [c.label for c in after.citations] == [title]
