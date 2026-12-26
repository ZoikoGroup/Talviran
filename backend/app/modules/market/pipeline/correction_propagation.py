"""UAT gap-analysis G12: "Corrections create a new version and a
material-change link; affected saved research and monitors are marked
for reassessment." reconcile.py already does the first half - a
correction has always created a new accepted_fact row and linked the old
one to it via superseded_by_id. This module is the second half: record
the correction as a durable, queryable event, and - only when the value
change is material - find every saved research message and delivered
alert whose evidence bundle cited the now-superseded fact (directly as a
FACT member, or indirectly as a CALCULATION member whose result was
computed from that fact - G07's "complete impact list", 2026-12-03),
and flag each one.

Plan item 2.3 (2026-12-24) widened "derived" to any depth of the
dependency graph (calculation/lineage.py: a model DV01 built on a model
price built on the corrected curve point; a scenario built on that DV01)
and records the exact impact set - calculations, messages, conversations,
projects, alerts - as market.correction_impact rows.

Called once, synchronously, from reconcile.py's own correction branch,
in the same transaction as the correction itself - a correction is never
"complete" without this running, same discipline as the outbox event
reconcile.py already writes alongside every accepted_fact.

This module only READS across evidence/research/monitoring (which
accepted_fact ingestion already does throughout the pipeline, e.g.
pipeline/identity_resolution.py reads reference.instrument_alias) - it
never writes those modules' own tables directly. The two actual writes
go through each owning module's own service function
(research.service.mark_messages_for_reassessment,
monitoring.alerts.mark_alerts_for_reassessment), matching this
codebase's no-cross-module-direct-writes discipline.
"""

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.uuid7 import new_uuid7
from app.modules.calculation.lineage import descendant_results
from app.modules.evidence.models import EvidenceBundle, EvidenceMember
from app.modules.market.materiality import DEFAULT_MATERIALITY_RULES, classify_materiality
from app.modules.market.models import (
    IMPACT_ALERT,
    IMPACT_CALCULATION,
    IMPACT_CONVERSATION,
    IMPACT_MESSAGE,
    IMPACT_PROJECT,
    AcceptedFact,
    CorrectionEvent,
    CorrectionImpact,
)

# Deferred to call time, not module level: monitoring.alerts transitively
# imports rule_engine -> calculation.pipeline.curve_pricing ->
# market.pipeline.curve_ingest -> ingest_tail -> reconcile, which itself
# imports this module - a real circular import, not an ordering accident
# to paper over. reconcile.py (this module's only caller) is always fully
# loaded by the time record_correction_and_propagate actually runs, so
# the import is safe here even though it can't be at the top of the file.


async def _affected_bundles(
    session: AsyncSession, *, old_fact_id: uuid.UUID, result_depths: dict[uuid.UUID, int]
) -> dict[uuid.UUID, int]:
    """Every evidence bundle that cited `old_fact_id` directly (depth 1) or
    any calculation derived from it (that calculation's depth + 1), with
    its smallest depth. A bundle with no message and no alert behind it
    (e.g. one built for a since-deleted conversation) reaches no one."""
    depths: dict[uuid.UUID, int] = {}
    for bundle_id in (
        await session.execute(
            select(EvidenceMember.evidence_bundle_id).where(
                EvidenceMember.kind == "FACT", EvidenceMember.accepted_fact_id == old_fact_id
            )
        )
    ).scalars():
        depths[bundle_id] = 1
    if result_depths:
        for bundle_id, result_id in (
            await session.execute(
                select(
                    EvidenceMember.evidence_bundle_id, EvidenceMember.calculation_result_id
                ).where(
                    EvidenceMember.kind == "CALCULATION",
                    EvidenceMember.calculation_result_id.in_(list(result_depths)),
                )
            )
        ).all():
            assert result_id is not None
            depth = result_depths[result_id] + 1
            depths[bundle_id] = min(depth, depths.get(bundle_id, depth))
    return depths


async def record_correction_and_propagate(
    session: AsyncSession, *, old_fact: AcceptedFact, new_fact: AcceptedFact
) -> CorrectionEvent:
    """Called from reconcile.py immediately after `old_fact.superseded_by_id
    = new_fact.id` is set, only on the genuine-value-change path (never for
    an agreeing-source republish of the same value - see reconcile.py's own
    call site for that gate). Always records the event; only propagates
    the reassessment flag when classify_materiality says the change is
    material, so an immaterial correction (e.g. a sub-threshold yield
    wobble) doesn't flag every saved answer that ever cited the metric.
    """
    from app.modules.monitoring.alerts import (
        alert_ids_for_bundles,
        mark_alerts_for_reassessment,
    )
    from app.modules.research.service import mark_messages_for_reassessment, message_scopes

    rule = DEFAULT_MATERIALITY_RULES.get(new_fact.metric_id)
    is_material, explanation = classify_materiality(old_fact.value, new_fact.value, rule)

    event = CorrectionEvent(
        id=new_uuid7(),
        subject_type=new_fact.subject_type,
        subject_id=new_fact.subject_id,
        metric_id=new_fact.metric_id,
        old_fact_id=old_fact.id,
        new_fact_id=new_fact.id,
        is_material=is_material,
        explanation=explanation,
    )
    session.add(event)
    await session.flush()

    if not is_material:
        return event

    # The impact set (plan item 2.3, TAL-GAP-002 INT-04.1): every
    # calculation derived from the old fact at any depth, every bundle
    # citing the fact or one of those calculations, and the messages,
    # conversations, projects and alerts behind those bundles.
    result_depths = await descendant_results(session, fact_ids=[old_fact.id])
    bundle_depths = await _affected_bundles(
        session, old_fact_id=old_fact.id, result_depths=result_depths
    )
    impact: dict[tuple[str, uuid.UUID], int] = {}

    def reach(kind: str, target: uuid.UUID, depth: int) -> None:
        impact[(kind, target)] = min(depth, impact.get((kind, target), depth))

    for result_id, depth in result_depths.items():
        reach(IMPACT_CALCULATION, result_id, depth)

    message_depths: dict[uuid.UUID, int] = {}
    if bundle_depths:
        for bundle in (
            await session.execute(
                select(EvidenceBundle).where(EvidenceBundle.id.in_(list(bundle_depths)))
            )
        ).scalars():
            if bundle.research_message_id is not None:
                depth = bundle_depths[bundle.id]
                message_depths[bundle.research_message_id] = min(
                    depth, message_depths.get(bundle.research_message_id, depth)
                )
        for scope in await message_scopes(session, message_ids=list(message_depths)):
            depth = message_depths[scope.message_id]
            reach(IMPACT_MESSAGE, scope.message_id, depth)
            reach(IMPACT_CONVERSATION, scope.conversation_id, depth)
            if scope.project_id is not None:
                reach(IMPACT_PROJECT, scope.project_id, depth)
        bundle_ids = list(bundle_depths)
        for alert_id in await alert_ids_for_bundles(session, evidence_bundle_ids=bundle_ids):
            reach(IMPACT_ALERT, alert_id, 1)

        await mark_messages_for_reassessment(
            session, message_ids=list(message_depths), correction_event_id=event.id
        )
        await mark_alerts_for_reassessment(
            session, evidence_bundle_ids=bundle_ids, correction_event_id=event.id
        )

    session.add_all(
        CorrectionImpact(
            correction_event_id=event.id, target_kind=kind, target_id=target, depth=depth
        )
        for (kind, target), depth in impact.items()
    )
    await session.flush()
    return event
