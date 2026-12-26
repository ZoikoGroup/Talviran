"""Plan item 2.4: a hypothesis is saved only when the user asks, and the
factual monitor flags it when its evidence changes
(research/saved_hypotheses.py, migration 0051).

Real data: ONS's monthly UK CPI 12-month rate (Aug 2026 3.1, Sep 3.5,
Oct 3.6) from the captured DBnomics fixture. At first only August and
September are held, so "rose every month from August to October" is
inconclusive; October's value then arrives, and the next ingestion run's
re-test finds it supported - the saved result is kept beside the new one.
"""

from __future__ import annotations

import uuid

import httpx
import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.calculation.models import CalculationResult
from app.modules.calculation.pipeline import hypothesis_test as ht
from app.modules.calculation.specs.hypothesis_test_v1 import implementation as spec
from app.modules.evidence import service as evidence_service
from app.modules.research import saved_hypotheses
from app.modules.research import service as research_service
from app.modules.rights.models import RightsGrant
from tests.integration import test_research_api as api_tests
from tests.integration.test_hypothesis_test import _seed_uk_cpi
from tests.integration.test_research_api import ClientFactory, _signed_in
from tests.integration.test_research_runs import Ctx, _setup

_QUESTION = "Did UK inflation rise every month from August to October 2026?"


async def _answer_and_store(ctx: Ctx, question: str) -> uuid.UUID:
    """Asks in the chat and stores the answer as its message, linked to its
    evidence bundle, as the chat endpoint does."""
    answer = await evidence_service.assemble_research_answer(
        ctx.session, query_text=question, principal_id=ctx.principal_id,
        account_id=ctx.account_id,
    )
    message = await research_service.append_message(
        ctx.session, account_id=ctx.account_id, conversation_id=ctx.conversation_id,
        role=research_service.ROLE_ASSISTANT, content=answer.text, dek=ctx.dek,
    )
    if answer.evidence_bundle_id is not None:
        await evidence_service.link_bundle_to_message(
            ctx.session, bundle_id=answer.evidence_bundle_id, message_id=message.id
        )
    await ctx.session.commit()
    await ctx.rls()
    return message.id


async def _recheck(ctx: Ctx) -> saved_hypotheses.RecheckSummary:
    """The ingestion worker's step, with no account context."""
    await ctx.session.commit()
    summary = await saved_hypotheses.recheck_saved_hypotheses(ctx.session)
    await ctx.session.commit()
    await ctx.rls()
    return summary


async def test_a_saved_hypothesis_is_flagged_when_its_evidence_changes(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient
) -> None:
    ctx = await _setup(db_session, supabase_http)
    profile_id = await _seed_uk_cpi(db_session, periods={"2026-08", "2026-09"})
    await db_session.commit()
    await ctx.rls()
    message_id = await _answer_and_store(ctx, _QUESTION)

    # Nothing is saved until the user asks.
    assert await saved_hypotheses.list_saved_hypotheses(
        db_session, account_id=ctx.account_id
    ) == []
    saved = await saved_hypotheses.save_hypothesis(
        db_session, account_id=ctx.account_id, principal_id=ctx.principal_id,
        message_id=message_id,
    )
    await db_session.commit()
    await ctx.rls()
    assert saved.proposition == (
        "The UK CPI inflation, 12-month rate (ONS) rose every month from Aug 2026 to Oct 2026."
    )
    assert (saved.saved_outcome, saved.current_outcome) == (spec.INCONCLUSIVE, spec.INCONCLUSIVE)
    assert saved.evidence_changed_at is None
    # Saving again returns the same one.
    again = await saved_hypotheses.save_hypothesis(
        db_session, account_id=ctx.account_id, principal_id=ctx.principal_id,
        message_id=message_id,
    )
    assert again.id == saved.id

    # Nothing new held: re-tested, unchanged.
    summary = await _recheck(ctx)
    assert (summary.checked, summary.changed, summary.refused) == (1, 0, [])
    [view] = await saved_hypotheses.list_saved_hypotheses(db_session, account_id=ctx.account_id)
    assert view.last_checked_at is not None and view.evidence_changed_at is None

    # October's value arrives; the next run's re-test finds it supported.
    await _seed_uk_cpi(db_session, periods={"2026-10"}, with_spec=False, profile_id=profile_id)
    summary = await _recheck(ctx)
    assert (summary.checked, summary.changed) == (1, 1)
    [view] = await saved_hypotheses.list_saved_hypotheses(db_session, account_id=ctx.account_id)
    assert (view.saved_outcome, view.current_outcome) == (spec.INCONCLUSIVE, spec.SUPPORTED)
    assert view.evidence_changed_at is not None
    # The old result is replaced, never rewritten.
    saved_row = await db_session.get(saved_hypotheses.SavedHypothesis, view.id)
    assert saved_row is not None
    old = await db_session.get(CalculationResult, saved_row.saved_calculation_result_id)
    new = await db_session.get(CalculationResult, saved_row.current_calculation_result_id)
    assert old is not None and new is not None
    assert (old.status, old.superseded_by_id) == ("SUPERSEDED", new.id)
    assert old.value["outcome"] == spec.INCONCLUSIVE and new.value["outcome"] == spec.SUPPORTED
    assert new.metric_id == ht.METRIC_HYPOTHESIS_TEST

    # Stable again: the change stays flagged with its first time.
    flagged_at = view.evidence_changed_at
    assert (await _recheck(ctx)).changed == 0
    [view] = await saved_hypotheses.list_saved_hypotheses(db_session, account_id=ctx.account_id)
    assert view.evidence_changed_at == flagged_at

    # Without display, only the user's own proposition is shown.
    await db_session.execute(
        update(RightsGrant)
        .where(RightsGrant.rights_profile_id == profile_id, RightsGrant.action == "display")
        .values(permission_state="DENY")
    )
    [view] = await saved_hypotheses.list_saved_hypotheses(db_session, account_id=ctx.account_id)
    assert (view.saved_outcome, view.current_outcome, view.series_label) == (
        saved_hypotheses.NOT_DISPLAYABLE, saved_hypotheses.NOT_DISPLAYABLE, None
    )
    assert view.proposition.startswith("The UK CPI inflation")

    # Removing it.
    assert await saved_hypotheses.delete_saved_hypothesis(
        db_session, account_id=ctx.account_id, saved_hypothesis_id=view.id
    )
    assert await saved_hypotheses.list_saved_hypotheses(
        db_session, account_id=ctx.account_id
    ) == []


async def test_only_your_own_hypothesis_answer_can_be_saved(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient
) -> None:
    ctx = await _setup(db_session, supabase_http)
    await _seed_uk_cpi(db_session)
    await db_session.commit()
    await ctx.rls()
    message_id = await _answer_and_store(ctx, _QUESTION)
    plain_id = await _answer_and_store(ctx, "hello")

    with pytest.raises(saved_hypotheses.NotAHypothesis):
        await saved_hypotheses.save_hypothesis(
            db_session, account_id=ctx.account_id, principal_id=ctx.principal_id,
            message_id=plain_id,
        )

    # Another account can neither save this answer nor see a saved one.
    saved = await saved_hypotheses.save_hypothesis(
        db_session, account_id=ctx.account_id, principal_id=ctx.principal_id,
        message_id=message_id,
    )
    await db_session.commit()
    other = await _setup(db_session, supabase_http)
    with pytest.raises(saved_hypotheses.NotAHypothesis):
        await saved_hypotheses.save_hypothesis(
            db_session, account_id=other.account_id, principal_id=other.principal_id,
            message_id=message_id,
        )
    assert await saved_hypotheses.list_saved_hypotheses(
        db_session, account_id=other.account_id
    ) == []
    assert not await saved_hypotheses.delete_saved_hypothesis(
        db_session, account_id=other.account_id, saved_hypothesis_id=saved.id
    )


#: The HTTP client fixture, shared with the research API suite.
make_client = api_tests.make_client


async def test_the_endpoints_need_a_signed_in_user_and_a_hypothesis_answer(
    make_client: ClientFactory,
) -> None:
    async with make_client() as anonymous:
        assert (await anonymous.get("/api/v1/hypotheses")).status_code == 401
    async with make_client() as client:
        await _signed_in(client)
        assert (await client.get("/api/v1/hypotheses")).json() == []
        missing = await client.post("/api/v1/hypotheses", json={"message_id": str(uuid.uuid4())})
        assert missing.status_code == 404
        gone = await client.delete(f"/api/v1/hypotheses/{uuid.uuid4()}")
        assert gone.status_code == 404
