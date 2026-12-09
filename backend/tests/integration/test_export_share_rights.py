"""Item 1.8 (G13): an answer may be exported or shared only while every
source behind its evidence allows it, rechecked at the moment of use.

messages_permitting is keyed on research_message_id, which is not a
foreign key, so these tests link bundles to fresh ids without needing a
real (RLS-protected, encrypted) research.message row.
"""

import datetime as dt
import uuid
from collections.abc import Sequence

from sqlalchemy import update
from sqlalchemy.dialects.postgresql import Range
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.calculation.models import (
    CalculationInput,
    CalculationResult,
    CalculationSpecification,
)
from app.modules.evidence.models import EvidenceBundle, EvidenceMember
from app.modules.evidence.service import _fact_provenance, messages_permitting
from app.modules.market.models import AcceptedFact
from app.modules.rights.models import RightsGrant
from tests.integration.test_evidence_traceability import (
    _KNOWLEDGE_TIME,
    _VALID_RANGE,
    _seed_fact_with_observation,
)

_SHAREABLE = {"display": "ALLOW", "export": "ALLOW", "redistribute": "ALLOW"}


async def _bundle_for(
    session: AsyncSession,
    message_id: uuid.UUID,
    *,
    facts: Sequence[AcceptedFact] = (),
    results: Sequence[CalculationResult] = (),
) -> None:
    bundle = EvidenceBundle(
        purpose_type="FACTUAL_EXPLANATION",
        knowledge_time=dt.datetime.now(dt.UTC),
        status="ASSEMBLING",
        research_message_id=message_id,
    )
    session.add(bundle)
    await session.flush()
    for fact in facts:
        session.add(
            EvidenceMember(evidence_bundle_id=bundle.id, kind="FACT", accepted_fact_id=fact.id)
        )
    for result in results:
        session.add(
            EvidenceMember(
                evidence_bundle_id=bundle.id, kind="CALCULATION", calculation_result_id=result.id
            )
        )
    await session.commit()


async def test_an_answer_from_shareable_sources_may_be_exported_and_shared(
    db_session: AsyncSession,
) -> None:
    fact = await _seed_fact_with_observation(
        db_session, source_name="Bank of England", rights_actions=_SHAREABLE
    )
    message_id = uuid.uuid4()
    await _bundle_for(db_session, message_id, facts=[fact])

    for action in ("export", "redistribute"):
        permitted = await messages_permitting(db_session, message_ids=[message_id], action=action)
        assert permitted == {message_id: True}, action


async def test_one_restricted_source_blocks_the_whole_answer(
    db_session: AsyncSession,
) -> None:
    open_fact = await _seed_fact_with_observation(
        db_session, source_name="Bank of England", rights_actions=_SHAREABLE
    )
    # A display-only licence, like Twelve Data's: no export or redistribute grant.
    restricted = await _seed_fact_with_observation(
        db_session, source_name="Twelve Data", rights_actions={"display": "ALLOW"}
    )
    message_id = uuid.uuid4()
    await _bundle_for(db_session, message_id, facts=[open_fact, restricted])

    assert await messages_permitting(db_session, message_ids=[message_id], action="export") == {
        message_id: False
    }
    assert await messages_permitting(
        db_session, message_ids=[message_id], action="redistribute"
    ) == {message_id: False}


async def test_export_and_redistribute_are_decided_separately(
    db_session: AsyncSession,
) -> None:
    fact = await _seed_fact_with_observation(
        db_session,
        source_name="Some publisher",
        rights_actions={"display": "ALLOW", "export": "ALLOW", "redistribute": "DENY"},
    )
    message_id = uuid.uuid4()
    await _bundle_for(db_session, message_id, facts=[fact])

    assert (await messages_permitting(db_session, message_ids=[message_id], action="export"))[
        message_id
    ]
    assert not (
        await messages_permitting(db_session, message_ids=[message_id], action="redistribute")
    )[message_id]


async def test_a_withdrawn_grant_takes_effect_on_the_next_check(
    db_session: AsyncSession,
) -> None:
    fact = await _seed_fact_with_observation(
        db_session, source_name="Bank of England", rights_actions=_SHAREABLE
    )
    message_id = uuid.uuid4()
    await _bundle_for(db_session, message_id, facts=[fact])
    assert (await messages_permitting(db_session, message_ids=[message_id], action="redistribute"))[
        message_id
    ]

    profile_ids, _ = await _fact_provenance(db_session, fact.id)
    await db_session.execute(
        update(RightsGrant)
        .where(RightsGrant.action == "redistribute")
        .where(RightsGrant.rights_profile_id.in_(profile_ids))
        .values(permission_state="DENY")
    )
    await db_session.commit()

    assert not (
        await messages_permitting(db_session, message_ids=[message_id], action="redistribute")
    )[message_id]


async def test_a_calculation_inherits_its_input_sources_rights(
    db_session: AsyncSession,
) -> None:
    restricted_input = await _seed_fact_with_observation(
        db_session, source_name="Tradeweb", rights_actions={"display": "ALLOW"}
    )
    spec = CalculationSpecification(
        code=f"test_rights_{uuid.uuid4().hex[:6]}",
        version="1",
        status="APPROVED",
        description="test spec",
    )
    db_session.add(spec)
    await db_session.flush()
    result = CalculationResult(
        calculation_specification_id=spec.id,
        subject_type="INSTRUMENT",
        subject_id=uuid.uuid4(),
        metric_id="TEST_RESULT",
        as_of_date=dt.date(2026, 9, 24),
        basis="DERIVED",
        value={"r": "1"},
        status="ACTIVE",
    )
    db_session.add(result)
    await db_session.flush()
    db_session.add(
        CalculationInput(
            calculation_result_id=result.id, accepted_fact_id=restricted_input.id, role="INPUT"
        )
    )
    await db_session.flush()
    message_id = uuid.uuid4()
    await _bundle_for(db_session, message_id, results=[result])

    assert await messages_permitting(db_session, message_ids=[message_id], action="export") == {
        message_id: False
    }


async def test_a_fact_with_no_known_source_is_denied(db_session: AsyncSession) -> None:
    orphan = AcceptedFact(
        subject_type="TEST_SUBJECT",
        subject_id=uuid.uuid4(),
        metric_id="TEST_METRIC",
        valid_range=_VALID_RANGE,
        knowledge_range=Range(lower=_KNOWLEDGE_TIME, upper=None, bounds="[)"),
        value={"v": "1"},
        status="ACTIVE",
    )
    db_session.add(orphan)
    await db_session.flush()
    message_id = uuid.uuid4()
    await _bundle_for(db_session, message_id, facts=[orphan])

    assert await messages_permitting(db_session, message_ids=[message_id], action="export") == {
        message_id: False
    }


async def test_a_message_with_no_evidence_carries_no_source_data(
    db_session: AsyncSession,
) -> None:
    question_id = uuid.uuid4()
    assert await messages_permitting(
        db_session, message_ids=[question_id], action="redistribute"
    ) == {question_id: True}
