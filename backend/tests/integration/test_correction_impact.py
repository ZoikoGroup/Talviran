"""Plan item 2.3 step 1 (TAL-GAP-003 V19, TAL-GAP-002 IX-09): a corrected
fact's exact impact set, through the whole dependency graph.

Fact F (a curve point) feeds model price P; P feeds risk metrics C; C
feeds scenario S (calculation.calculation_dependency). Saved answers: A
(cites C) in project 1, B (cites S) in project 2, E (cites P) in a chat
outside any project, and D (cites unrelated fact G) in project 2. Correct
F: the impact set is exactly P, C, S; A, B, E; their three conversations;
both projects - and not G's calculation U, not D, not D's conversation.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any, cast

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.api.v1 import chats
from app.modules.calculation.lineage import descendant_results, record_dependency
from app.modules.calculation.models import (
    BASIS_MODEL_IMPLIED,
    DEPENDENCY_BASELINE,
    DEPENDENCY_MODEL_PRICE,
    STATUS_APPROVED,
    CalculationInput,
    CalculationResult,
    CalculationSpecification,
)
from app.modules.evidence.models import EvidenceBundle, EvidenceMember
from app.modules.identity import service as identity_service
from app.modules.market.models import (
    IMPACT_CALCULATION,
    IMPACT_CONVERSATION,
    IMPACT_MESSAGE,
    IMPACT_PROJECT,
    CorrectionImpact,
)
from app.modules.market.pipeline.correction_propagation import record_correction_and_propagate
from app.modules.research import service as research_service
from tests.integration.test_correction_propagation import (
    _METRIC_WITH_RULE,
    _WRAPPER,
    _register,
    _seed_fact_pair,
)


async def _result(
    session: AsyncSession, spec: CalculationSpecification, metric: str, subject: uuid.UUID
) -> CalculationResult:
    result = CalculationResult(
        calculation_specification_id=spec.id, subject_type="TEST_SUBJECT", subject_id=subject,
        metric_id=metric, as_of_date=dt.date(2026, 9, 10), basis=BASIS_MODEL_IMPLIED,
        value={"metric": metric},
    )
    session.add(result)
    await session.flush()
    return result


async def _cite(
    session: AsyncSession,
    message_id: uuid.UUID,
    *,
    fact_id: uuid.UUID | None = None,
    result_id: uuid.UUID | None = None,
) -> None:
    bundle = EvidenceBundle(
        purpose_type="RESEARCH_ANSWER", knowledge_time=dt.datetime.now(dt.UTC),
        research_message_id=message_id,
    )
    session.add(bundle)
    await session.flush()
    session.add(
        EvidenceMember(evidence_bundle_id=bundle.id, kind="FACT", accepted_fact_id=fact_id)
        if fact_id is not None
        else EvidenceMember(
            evidence_bundle_id=bundle.id, kind="CALCULATION", calculation_result_id=result_id
        )
    )
    await session.flush()
    bundle.status = "READY"  # members first, then sealed (migration 0056)
    await session.flush()


async def test_a_correction_reaches_exactly_what_depends_on_it(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient
) -> None:
    account_id, principal_id = await _register(db_session, supabase_http)
    dek = await research_service.account_dek(db_session, account_id=account_id, wrapper=_WRAPPER)
    p1 = await research_service.create_project(
        db_session, account_id=account_id, principal_id=principal_id, name="Gilts", dek=dek
    )
    p2 = await research_service.create_project(
        db_session, account_id=account_id, principal_id=principal_id, name="Scenarios", dek=dek
    )

    async def chat(project_id: uuid.UUID | None) -> tuple[uuid.UUID, uuid.UUID]:
        conversation = await research_service.create_conversation(
            db_session, account_id=account_id, principal_id=principal_id, model="talvrin-go",
            project_id=project_id, dek=dek,
        )
        message = await research_service.append_message(
            db_session, account_id=account_id, conversation_id=conversation.id,
            role=research_service.ROLE_ASSISTANT, content="answer", dek=dek,
        )
        return conversation.id, message.id

    conv_a, msg_a = await chat(p1.id)
    conv_b, msg_b = await chat(p2.id)
    conv_d, msg_d = await chat(p2.id)
    conv_e, msg_e = await chat(None)
    await db_session.commit()
    await identity_service.apply_rls_context(
        db_session, account_id=account_id, principal_id=principal_id
    )

    subject = uuid.uuid4()
    f_old, f_new = await _seed_fact_pair(
        db_session, subject_id=subject, metric_id=_METRIC_WITH_RULE,
        old_value="5.000000", new_value="5.400000",
    )
    g_old, _ = await _seed_fact_pair(
        db_session, subject_id=uuid.uuid4(), metric_id=_METRIC_WITH_RULE,
        old_value="4.000000", new_value="4.400000",
    )
    spec = CalculationSpecification(
        code=f"test_{uuid.uuid4().hex[:8]}", version="1", status=STATUS_APPROVED,
        description="t",
    )
    db_session.add(spec)
    await db_session.flush()
    price = await _result(db_session, spec, "MODEL_IMPLIED_CLEAN_PRICE", subject)
    risk = await _result(db_session, spec, "GILT_MODEL_RISK_METRICS", subject)
    scenario = await _result(db_session, spec, "GILT_YIELD_SHOCK_SCENARIO", subject)
    unrelated = await _result(db_session, spec, "MODEL_IMPLIED_CLEAN_PRICE", uuid.uuid4())
    db_session.add_all([
        CalculationInput(
            calculation_result_id=price.id, accepted_fact_id=f_old.id, role="CURVE_POINT"
        ),
        CalculationInput(
            calculation_result_id=unrelated.id, accepted_fact_id=g_old.id, role="CURVE_POINT"
        ),
    ])
    record_dependency(
        db_session, calculation_result_id=risk.id, input_calculation_result_id=price.id,
        role=DEPENDENCY_MODEL_PRICE,
    )
    record_dependency(
        db_session, calculation_result_id=scenario.id, input_calculation_result_id=risk.id,
        role=DEPENDENCY_BASELINE,
    )
    await db_session.flush()
    await _cite(db_session, msg_a, result_id=risk.id)
    await _cite(db_session, msg_b, result_id=scenario.id)
    await _cite(db_session, msg_d, fact_id=g_old.id)
    await _cite(db_session, msg_e, result_id=price.id)

    assert await descendant_results(db_session, fact_ids=[f_old.id]) == {
        price.id: 1, risk.id: 2, scenario.id: 3
    }

    event = await record_correction_and_propagate(db_session, old_fact=f_old, new_fact=f_new)
    await db_session.commit()
    await identity_service.apply_rls_context(
        db_session, account_id=account_id, principal_id=principal_id
    )

    impact = {
        (row.target_kind, row.target_id): row.depth
        for row in (
            await db_session.execute(
                select(CorrectionImpact).where(CorrectionImpact.correction_event_id == event.id)
            )
        ).scalars()
    }
    assert impact == {
        (IMPACT_CALCULATION, price.id): 1,
        (IMPACT_CALCULATION, risk.id): 2,
        (IMPACT_CALCULATION, scenario.id): 3,
        (IMPACT_MESSAGE, msg_e): 2,
        (IMPACT_MESSAGE, msg_a): 3,
        (IMPACT_MESSAGE, msg_b): 4,
        (IMPACT_CONVERSATION, conv_e): 2,
        (IMPACT_CONVERSATION, conv_a): 3,
        (IMPACT_CONVERSATION, conv_b): 4,
        (IMPACT_PROJECT, p1.id): 3,
        (IMPACT_PROJECT, p2.id): 4,
    }
    assert (IMPACT_MESSAGE, msg_d) not in impact
    assert (IMPACT_CONVERSATION, conv_d) not in impact

    flagged = {}
    for conversation_id in (conv_a, conv_b, conv_d, conv_e):
        for m in await research_service.list_messages(
            db_session, conversation_id=conversation_id, dek=dek
        ):
            flagged[m.id] = m.reassessment_correction_id
    assert flagged == {msg_a: event.id, msg_b: event.id, msg_d: None, msg_e: event.id}

    # Step 3: these test calculations have no source observation, so a
    # reopened answer citing them is withheld (V26), and a withheld answer
    # gets no correction notice either: denied content stays protected.
    # The notice itself is tested in test_correction_notice.py.
    detail = await chats.get_chat(conv_a, db_session, cast(Any, None), dek)
    [shown] = detail.messages
    assert shown.reassessment_correction_id == event.id
    assert shown.content != "answer"
    assert shown.correction is None

    # The sidebar's per-chat count: each corrected chat, and nothing else.
    await identity_service.apply_rls_context(
        db_session, account_id=account_id, principal_id=principal_id
    )
    listed = {
        c.id: (c.project_id, c.corrected_answers)
        for c in await chats.list_chats(db_session, cast(Any, None), dek)
    }
    assert listed == {
        conv_a: (p1.id, 1), conv_b: (p2.id, 1), conv_d: (p2.id, 0), conv_e: (None, 1)
    }


async def test_an_immaterial_correction_records_no_impact(db_session: AsyncSession) -> None:
    f_old, f_new = await _seed_fact_pair(
        db_session, subject_id=uuid.uuid4(), metric_id=_METRIC_WITH_RULE,
        old_value="5.000000", new_value="5.020000",
    )
    event = await record_correction_and_propagate(db_session, old_fact=f_old, new_fact=f_new)
    assert event.is_material is False
    rows = (
        await db_session.execute(
            select(CorrectionImpact).where(CorrectionImpact.correction_event_id == event.id)
        )
    ).scalars().all()
    assert rows == []
