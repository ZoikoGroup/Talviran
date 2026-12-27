"""Plan item 1.9 / gap G07 / verification test V06: "Ingest two conflicting
units and a later correction. Preserve observations and conflict state;
publish a new accepted version only through reconciliation. Old version
remains traceable."

Everything here goes through the real ingest functions (ingest_fx_rate_
candidate, ingest_macro_observation_candidate -> ingest_and_reconcile ->
reconcile_and_publish), not reconcile_and_publish called directly - the
point is to prove what a real refresh does with a conflict and a revision.

Writing these found a real bug: a source's revision of a period it had
already sent was silently dropped. The observation key names the period,
not the value, so ingest_and_reconcile reused the stored observation and
kept publishing the old value (see ingest_tail.ingest_and_reconcile).
"""

import datetime as dt
import uuid
from decimal import Decimal

import httpx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.api.v1.research import _with_source_conflicts
from app.modules.evidence import service as evidence_service
from app.modules.evidence.models import EvidenceBundle, EvidenceMember
from app.modules.identity import service as identity_service
from app.modules.market.conflicts import open_conflicts
from app.modules.market.connectors.dbnomics_macro.mapping import MacroObservationCandidate
from app.modules.market.connectors.frankfurter_fx.mapping import FxRateCandidate
from app.modules.market.models import (
    AcceptedFact,
    CorrectionEvent,
    Dataset,
    FactObservationLink,
    ReconciliationDecision,
    Source,
    SourceArtifact,
    SourceObservation,
)
from app.modules.market.pipeline.fx_ingest import fx_pair_subject_id, ingest_fx_rate_candidate
from app.modules.market.pipeline.ingest_tail import IngestOutcome
from app.modules.market.pipeline.macro_ingest import (
    ingest_macro_observation_candidate,
    macro_series_subject_id,
)
from app.modules.market.pipeline.reconciliation_policy import MACRO_CPI_POLICY
from app.modules.market.queries import accepted_fact_as_of
from app.modules.monitoring.models import (
    PREDICATE_CROSSES_ABOVE,
    STATUS_ALERT_CREATED,
    STATUS_ARMED,
    SUBJECT_TYPE_INSTRUMENT,
    Alert,
    MonitoringRule,
    MonitoringRuleVersion,
    RuleEvaluation,
)
from app.modules.policy.allowed_output_type import AllowedOutputType
from app.modules.research import service as research_service
from app.modules.research.crypto import DEK_BYTES, LocalKeyWrapper
from app.modules.rights.models import RightsGrant, RightsProfile

_DAY = dt.date(2026, 9, 22)
_WRAPPER = LocalKeyWrapper(b"\x33" * DEK_BYTES, key_name="test/local-conflicts-corrections")


async def _rights(session: AsyncSession, code: str) -> uuid.UUID:
    profile = RightsProfile(code=f"{code}.test.{uuid.uuid4().hex[:8]}", status="ACTIVE")
    session.add(profile)
    await session.flush()
    session.add(RightsGrant(rights_profile_id=profile.id, action="store", permission_state="ALLOW"))
    await session.flush()
    return profile.id


async def _artifact(session: AsyncSession, *, source_code: str, dataset_code: str) -> uuid.UUID:
    source = (
        await session.execute(select(Source).where(Source.code == source_code))
    ).scalar_one_or_none()
    if source is None:
        source = Source(code=source_code, name=source_code)
        session.add(source)
        await session.flush()
    dataset = Dataset(source_id=source.id, code=f"{dataset_code}-{uuid.uuid4().hex[:6]}",
                      name=dataset_code)
    session.add(dataset)
    await session.flush()
    artifact = SourceArtifact(
        dataset_id=dataset.id, sha256=uuid.uuid4().hex + uuid.uuid4().hex,
        storage_ref=f"test://{source_code}", media_type="text/csv", byte_length=1,
        retrieved_at=dt.datetime.now(dt.UTC),
    )
    session.add(artifact)
    await session.flush()
    return artifact.id


async def _observations(session: AsyncSession, subject_id: uuid.UUID) -> list[SourceObservation]:
    return list(
        (
            await session.execute(
                select(SourceObservation)
                .where(SourceObservation.subject_id == subject_id)
                .order_by(SourceObservation.observed_at)
            )
        ).scalars()
    )


async def _versions(session: AsyncSession, subject_id: uuid.UUID) -> list[AcceptedFact]:
    return list(
        (
            await session.execute(
                select(AcceptedFact)
                .where(AcceptedFact.subject_id == subject_id)
                .order_by(AcceptedFact.knowledge_range)
            )
        ).scalars()
    )


async def _linked_observations(session: AsyncSession, fact_id: uuid.UUID) -> set[uuid.UUID]:
    return set(
        (
            await session.execute(
                select(FactObservationLink.source_observation_id).where(
                    FactObservationLink.accepted_fact_id == fact_id
                )
            )
        ).scalars()
    )


# ---------------------------------------------------------------------------
# Conflicting units across two sources, then a correction
# ---------------------------------------------------------------------------


async def _fx(
    session: AsyncSession, *, source: str, rate: str, rights: uuid.UUID, artifact: uuid.UUID,
    at: dt.datetime,
) -> IngestOutcome:
    outcome = await ingest_fx_rate_candidate(
        session,
        candidate=FxRateCandidate(
            base_currency="GBP", quote_currency="USD", rate=Decimal(rate), as_of=_DAY
        ),
        source_artifact_id=artifact, source_code=source, dataset_code="fx",
        rights_profile_id=rights, fetched_at=at,
    )
    await session.commit()
    assert isinstance(outcome, IngestOutcome)
    return outcome


async def test_a_unit_mismatch_is_a_conflict_that_keeps_both_observations_and_the_old_fact(
    db_session: AsyncSession,
) -> None:
    """Frankfurter states GBP/USD as USD per GBP (1.3350). A mis-mapped BoE
    series states the same day the other way round, GBP per USD (0.7491) -
    the same rate in a different unit. That must be a CONFLICT: nothing
    published, nothing overwritten, both observations kept."""
    subject_id = fx_pair_subject_id("GBP", "USD")
    frankfurter = await _rights(db_session, "frankfurter.fx")
    boe = await _rights(db_session, "boe.fx-rates")
    t0 = dt.datetime(2026, 9, 22, 17, 0, tzinfo=dt.UTC)

    first = await _fx(db_session, source="frankfurter", rate="1.3350", rights=frankfurter,
                      artifact=await _artifact(db_session, source_code="frankfurter",
                                               dataset_code="rates"), at=t0)
    assert first.reconciliation.decision == "ACCEPTED"
    published = first.reconciliation.accepted_fact_id

    second = await _fx(db_session, source="boe", rate="0.7491", rights=boe,
                       artifact=await _artifact(db_session, source_code="boe",
                                                dataset_code="fx-daily-spot-rates"),
                       at=t0 + dt.timedelta(hours=1))

    assert second.reconciliation.decision == "CONFLICT"
    assert second.reconciliation.accepted_fact_id is None
    assert "1.3350" in second.reconciliation.reason and "0.7491" in second.reconciliation.reason

    versions = await _versions(db_session, subject_id)
    assert [(v.id, v.status, v.value["rate"]) for v in versions] == [
        (published, "ACTIVE", "1.3350")
    ], "a conflict must neither publish the other unit's value nor touch the existing fact"

    observations = await _observations(db_session, subject_id)
    assert sorted(o.raw_value["rate"] for o in observations) == ["0.7491", "1.3350"]

    conflicts = (
        await db_session.execute(
            select(ReconciliationDecision).where(
                ReconciliationDecision.subject_id == subject_id,
                ReconciliationDecision.decision == "CONFLICT",
            )
        )
    ).scalars().all()
    assert len(conflicts) == 1


async def test_a_correction_after_a_conflict_publishes_only_through_reconciliation(
    db_session: AsyncSession,
) -> None:
    """The BoE series is fixed and re-sent in the right unit (1.3349, within
    the 0.01 FX tolerance of Frankfurter's 1.3350). The two sources now
    agree, so reconciliation publishes a new version linking both - while
    the conflict, the wrong-unit observation and the earlier version all
    stay on record."""
    subject_id = fx_pair_subject_id("GBP", "USD")
    frankfurter = await _rights(db_session, "frankfurter.fx")
    boe = await _rights(db_session, "boe.fx-rates")
    boe_artifact = await _artifact(db_session, source_code="boe",
                                   dataset_code="fx-daily-spot-rates")
    t0 = dt.datetime(2026, 9, 22, 17, 0, tzinfo=dt.UTC)

    first = await _fx(db_session, source="frankfurter", rate="1.3350", rights=frankfurter,
                      artifact=await _artifact(db_session, source_code="frankfurter",
                                               dataset_code="rates"), at=t0)
    wrong = await _fx(db_session, source="boe", rate="0.7491", rights=boe,
                      artifact=boe_artifact, at=t0 + dt.timedelta(hours=1))
    assert wrong.reconciliation.decision == "CONFLICT"

    corrected_at = t0 + dt.timedelta(hours=2)
    fixed = await _fx(db_session, source="boe", rate="1.3349", rights=boe,
                      artifact=boe_artifact, at=corrected_at)

    assert fixed.reconciliation.decision == "ACCEPTED"
    assert fixed.observation_id != wrong.observation_id, (
        "the corrected value must be its own observation, not the wrong one reused"
    )

    old, new = await _versions(db_session, subject_id)
    assert old.id == first.reconciliation.accepted_fact_id
    assert old.status == "SUPERSEDED" and old.superseded_by_id == new.id
    assert old.knowledge_range.upper == corrected_at
    assert new.status == "ACTIVE" and new.value["rate"] == "1.3350"  # Frankfurter has precedence
    assert await _linked_observations(db_session, new.id) == {
        first.observation_id, fixed.observation_id
    }, "the new version is backed by both agreeing sources, never by the wrong-unit value"

    assert sorted(o.raw_value["rate"] for o in await _observations(db_session, subject_id)) == [
        "0.7491", "1.3349", "1.3350"
    ]
    decisions = (
        await db_session.execute(
            select(ReconciliationDecision.decision)
            .where(ReconciliationDecision.subject_id == subject_id)
            .order_by(ReconciliationDecision.created_at)
        )
    ).scalars().all()
    assert list(decisions) == ["ACCEPTED", "CONFLICT", "ACCEPTED"]


async def test_an_open_conflict_is_shown_with_the_fact_until_a_correction_closes_it(
    db_session: AsyncSession,
) -> None:
    """G07 "show conflict": while the BoE value disagrees, the Evidence
    panel's item for the published fact and the chat answer citing it both
    say so. Frankfurter's licence allows display, so its rate is quoted;
    BoE's test profile grants no display, so its value is not. Once BoE's
    corrected value agrees, nothing is shown on the new version or the old."""
    frankfurter = await _rights(db_session, "frankfurter.fx")
    db_session.add(RightsGrant(rights_profile_id=frankfurter, action="display",
                               permission_state="ALLOW"))
    boe = await _rights(db_session, "boe.fx-rates")
    boe_artifact = await _artifact(db_session, source_code="boe",
                                   dataset_code="fx-daily-spot-rates")
    t0 = dt.datetime(2026, 9, 22, 17, 0, tzinfo=dt.UTC)

    first = await _fx(db_session, source="frankfurter", rate="1.3350", rights=frankfurter,
                      artifact=await _artifact(db_session, source_code="frankfurter",
                                               dataset_code="rates"), at=t0)
    fact_id = first.reconciliation.accepted_fact_id
    assert fact_id is not None
    assert await open_conflicts(db_session, [fact_id]) == {}

    await _fx(db_session, source="boe", rate="0.7491", rights=boe, artifact=boe_artifact,
              at=t0 + dt.timedelta(hours=1))

    conflict = (await open_conflicts(db_session, [fact_id]))[fact_id]
    assert conflict.differing_fields == ("rate",)
    assert {(s.source_name, s.value is not None) for s in conflict.statements} == {
        ("frankfurter", True), ("boe", False)
    }

    bundle = EvidenceBundle(purpose_type="RESEARCH_ANSWER", knowledge_time=t0)
    db_session.add(bundle)
    await db_session.flush()
    db_session.add(EvidenceMember(evidence_bundle_id=bundle.id, kind="FACT",
                                  accepted_fact_id=fact_id))
    await db_session.flush()
    bundle.status = "READY"  # members first, then sealed (migration 0056)
    await db_session.flush()

    items = await evidence_service.get_evidence_bundle_items(db_session, bundle_id=bundle.id)
    assert items is not None
    notice = items[0].source_conflict
    assert notice is not None
    assert notice.startswith("Sources disagree on the exchange rate for 22 Sep 2026:")
    assert "frankfurter gives rate 1.3350" in notice
    assert "boe gives a different value (not shown" in notice
    assert "0.7491" not in notice

    answer = await _with_source_conflicts(
        db_session,
        evidence_service.ResearchAnswer(
            text="GBP/USD was 1.3350 on 22 September 2026 [1].", facts=None, citations=[],
            note=None, allowed_output_type=AllowedOutputType.FACTUAL_EVIDENCE,
            evidence_bundle_id=bundle.id,
        ),
    )
    assert answer.text.startswith("GBP/USD was 1.3350")
    assert answer.text.endswith(f"**Sources disagree:** {notice}")

    fixed = await _fx(db_session, source="boe", rate="1.3349", rights=boe,
                      artifact=boe_artifact, at=t0 + dt.timedelta(hours=2))
    new_fact_id = fixed.reconciliation.accepted_fact_id
    assert new_fact_id is not None
    assert await open_conflicts(db_session, [fact_id, new_fact_id]) == {}


# ---------------------------------------------------------------------------
# A source revises a figure it already published (a restated statistic)
# ---------------------------------------------------------------------------


def _cpi(value: str) -> MacroObservationCandidate:
    return MacroObservationCandidate(
        provider_code="ONS", dataset_code="MM23", series_code=f"D7G7-{uuid.uuid4().hex[:6]}",
        period="2026-08", period_start_day=dt.date(2026, 8, 1),
        period_end_day=dt.date(2026, 9, 1), value=Decimal(value),
    )


async def _ingest_cpi(
    session: AsyncSession, candidate: MacroObservationCandidate, *, rights: uuid.UUID,
    artifact: uuid.UUID, at: dt.datetime,
) -> IngestOutcome:
    outcome = await ingest_macro_observation_candidate(
        session, candidate=candidate, metric_id="MACRO_CPI", policy=MACRO_CPI_POLICY,
        source_artifact_id=artifact, source_code="dbnomics", dataset_code="ONS-MM23",
        rights_profile_id=rights, fetched_at=at,
    )
    await session.commit()
    assert isinstance(outcome, IngestOutcome)
    return outcome


async def test_re_serving_the_same_value_stores_nothing_new(db_session: AsyncSession) -> None:
    rights = await _rights(db_session, "dbnomics.macro")
    artifact = await _artifact(db_session, source_code="dbnomics", dataset_code="ONS-MM23")
    candidate = _cpi("2.6")
    t0 = dt.datetime(2026, 9, 17, 7, 0, tzinfo=dt.UTC)

    first = await _ingest_cpi(db_session, candidate, rights=rights, artifact=artifact, at=t0)
    again = await _ingest_cpi(db_session, candidate, rights=rights, artifact=artifact,
                              at=t0 + dt.timedelta(hours=6))

    assert again.observation_id == first.observation_id
    assert again.reconciliation.decision == "NO_CHANGE"
    subject_id = macro_series_subject_id("ONS", "MM23", candidate.series_code)
    assert len(await _observations(db_session, subject_id)) == 1
    assert len(await _versions(db_session, subject_id)) == 1


async def test_a_revised_figure_becomes_a_new_version_and_lists_everything_it_affects(
    db_session: AsyncSession, supabase_http: httpx.AsyncClient
) -> None:
    """ONS restates August CPI from 2.6% to 2.8% and DBnomics re-serves the
    period. Before the fix, the revision reused the stored 2.6 observation
    and nothing changed. Now: a new observation, a new accepted version, the
    old version kept and still what Talvrin believed before the revision,
    and a material correction event that flags the saved answer and the
    alert which cited the old figure - the impact list."""
    login = await identity_service.register(
        db_session, email=f"g07-{uuid.uuid4().hex[:12]}@example.com",
        password="correct-horse-9", http=supabase_http,
    )
    await db_session.commit()
    account_id, principal_id = login.identity.account_id, login.identity.principal_id
    await identity_service.apply_rls_context(
        db_session, account_id=account_id, principal_id=principal_id
    )

    rights = await _rights(db_session, "dbnomics.macro")
    artifact = await _artifact(db_session, source_code="dbnomics", dataset_code="ONS-MM23")
    candidate = _cpi("2.6")
    subject_id = macro_series_subject_id("ONS", "MM23", candidate.series_code)
    t0 = dt.datetime(2026, 9, 17, 7, 0, tzinfo=dt.UTC)

    original = await _ingest_cpi(db_session, candidate, rights=rights, artifact=artifact, at=t0)
    assert original.reconciliation.decision == "ACCEPTED"
    old_fact_id = original.reconciliation.accepted_fact_id
    assert old_fact_id is not None

    # A saved answer and an alert that both cite the 2.6% figure. The
    # ingest commit above ended the transaction its RLS context lived in.
    await identity_service.apply_rls_context(
        db_session, account_id=account_id, principal_id=principal_id
    )
    dek = await research_service.account_dek(db_session, account_id=account_id, wrapper=_WRAPPER)
    conversation = await research_service.create_conversation(
        db_session, account_id=account_id, principal_id=principal_id, model="talvrin-go", dek=dek
    )
    message = await research_service.append_message(
        db_session, account_id=account_id, conversation_id=conversation.id,
        role=research_service.ROLE_ASSISTANT, content="UK CPI for August 2026 was 2.6%.", dek=dek,
    )
    answer_bundle = EvidenceBundle(
        purpose_type="RESEARCH_ANSWER", knowledge_time=t0,
        research_message_id=message.id,
    )
    alert_bundle = EvidenceBundle(purpose_type="MONITORING_ALERT", knowledge_time=t0)
    db_session.add_all([answer_bundle, alert_bundle])
    await db_session.flush()
    db_session.add_all([
        EvidenceMember(evidence_bundle_id=answer_bundle.id, kind="FACT",
                       accepted_fact_id=old_fact_id),
        EvidenceMember(evidence_bundle_id=alert_bundle.id, kind="FACT",
                       accepted_fact_id=old_fact_id),
    ])
    await db_session.flush()
    # members first, then sealed (migration 0056)
    answer_bundle.status = alert_bundle.status = "READY"
    rule = MonitoringRule(account_id=account_id)
    db_session.add(rule)
    await db_session.flush()
    rule_version = MonitoringRuleVersion(
        account_id=account_id, rule_id=rule.id, version=1, status=STATUS_ARMED,
        subject_type=SUBJECT_TYPE_INSTRUMENT, subject_id=subject_id, metric_id="MACRO_CPI",
        predicate=PREDICATE_CROSSES_ABOVE, threshold_value=Decimal("2.5"), effective_from=t0,
        created_by_principal_id=principal_id,
    )
    db_session.add(rule_version)
    await db_session.flush()
    evaluation = RuleEvaluation(
        account_id=account_id, rule_version_id=rule_version.id,
        evaluation_key=f"g07-{uuid.uuid4().hex}", outcome="MATCH",
        trigger_type="SCHEDULED_SWEEP", knowledge_time=t0, evaluator_version="crossing_v1",
    )
    db_session.add(evaluation)
    await db_session.flush()
    alert = Alert(
        account_id=account_id, rule_id=rule.id, rule_version_id=rule_version.id,
        evaluation_id=evaluation.id, alert_type="CROSSING", subject_id=subject_id,
        metric_id="MACRO_CPI", observed_value=Decimal("2.6"), threshold_value=Decimal("2.5"),
        knowledge_time=t0, evidence_bundle_id=alert_bundle.id, status=STATUS_ALERT_CREATED,
    )
    db_session.add(alert)
    await db_session.commit()
    await identity_service.apply_rls_context(
        db_session, account_id=account_id, principal_id=principal_id
    )

    revised_at = t0 + dt.timedelta(days=28)
    revised = await _ingest_cpi(
        db_session,
        MacroObservationCandidate(
            provider_code=candidate.provider_code, dataset_code=candidate.dataset_code,
            series_code=candidate.series_code, period=candidate.period,
            period_start_day=candidate.period_start_day,
            period_end_day=candidate.period_end_day, value=Decimal("2.8"),
        ),
        rights=rights, artifact=artifact, at=revised_at,
    )
    await identity_service.apply_rls_context(
        db_session, account_id=account_id, principal_id=principal_id
    )

    # A new observation and a new version, through reconciliation.
    assert revised.reconciliation.decision == "ACCEPTED"
    assert revised.observation_id != original.observation_id
    observations = await _observations(db_session, subject_id)
    assert [o.raw_value["value"] for o in observations] == ["2.6", "2.8"], (
        "the original observation must be kept exactly as received"
    )
    old, new = await _versions(db_session, subject_id)
    assert (old.id, old.status, old.value["value"]) == (old_fact_id, "SUPERSEDED", "2.6")
    assert (new.status, new.value["value"]) == ("ACTIVE", "2.8")
    assert old.superseded_by_id == new.id
    assert await _linked_observations(db_session, new.id) == {revised.observation_id}

    # The old version stays traceable: before the revision, Talvrin believed 2.6.
    before = await accepted_fact_as_of(
        db_session, subject_id=subject_id, metric_id="MACRO_CPI",
        as_of_date=(revised_at - dt.timedelta(days=1)).date(),
    )
    assert before is not None and before.value["value"] == "2.6"

    # The impact list: one material correction event, and every saved
    # answer and alert that cited the old figure points at it.
    event = (
        await db_session.execute(
            select(CorrectionEvent).where(CorrectionEvent.old_fact_id == old_fact_id)
        )
    ).scalar_one()
    assert event.new_fact_id == new.id
    assert event.is_material is True

    messages = await research_service.list_messages(
        db_session, conversation_id=conversation.id, dek=dek
    )
    assert next(m for m in messages if m.id == message.id).reassessment_correction_id == event.id
    flagged_alert = (
        await db_session.execute(select(Alert).where(Alert.id == alert.id))
    ).scalar_one()
    assert flagged_alert.reassessment_correction_id == event.id

    events = (
        await db_session.execute(
            select(func.count(CorrectionEvent.id)).where(CorrectionEvent.subject_id == subject_id)
        )
    ).scalar_one()
    assert events == 1
