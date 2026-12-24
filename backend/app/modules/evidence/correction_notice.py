"""Plan item 2.3, step 3 (TAL-GAP-002 INT-04.1, gap G12): what a saved
answer's reader is told after a material correction reached it.

The saved answer itself is never rewritten. It stays exactly as it was
said, with the evidence it was said on ("prior answer remains
intelligible"). Beside it the chat shows a notice: which figure was
corrected, from what to what, and what happened to each calculation the
answer cited that was built on the corrected figure. That last part is
read from calculation.correction_recompute
(calculation/correction_recompute.py): recalculated, unchanged, still
waiting for the ingestion worker, or stopped for review. A reader who
wants the current answer asks again, which produces a new answer on the
corrected facts.

"Correction changes current view; ... denied content stays protected":
the old and new values (read from the two facts, not the explanation:
a metric with no materiality rule, such as a FedInvest price, has an
explanation with no numbers in it) and the explanation are shown only
while every source behind both facts allows display. Otherwise the
notice says a figure was corrected, without the figure.

Reads market, calculation and evidence tables, none of which has
row-level security. Visibility of the messages themselves is the
caller's job (the chat endpoint has already read them under RLS).
"""

import datetime as dt
import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.calculation.models import (
    RECOMPUTE_ALREADY_SUPERSEDED,
    RECOMPUTE_BLOCKED,
    RECOMPUTE_RECOMPUTED,
    RECOMPUTE_REVIEWED,
    RECOMPUTE_STOPPED,
    RECOMPUTE_UNCHANGED,
    CalculationResult,
    CorrectionRecompute,
)
from app.modules.evidence.models import EvidenceBundle, EvidenceMember
from app.modules.market.models import (
    IMPACT_CALCULATION,
    AcceptedFact,
    CorrectionEvent,
    CorrectionImpact,
    FactObservationLink,
    SourceObservation,
)
from app.modules.rights.engine import RightsDecision, evaluate_action

#: What the reader is told about one cited calculation.
STATUS_RECALCULATED = "RECALCULATED"
STATUS_UNCHANGED = "UNCHANGED"
STATUS_PENDING = "PENDING"
STATUS_NEEDS_REVIEW = "NEEDS_REVIEW"
#: A person reviewed it and kept the original calculation.
STATUS_REVIEWED = "REVIEWED"

_STATUS_BY_OUTCOME = {
    RECOMPUTE_RECOMPUTED: STATUS_RECALCULATED,
    # A newer result already replaced it: the current view is up to date.
    RECOMPUTE_ALREADY_SUPERSEDED: STATUS_RECALCULATED,
    RECOMPUTE_UNCHANGED: STATUS_UNCHANGED,
    RECOMPUTE_STOPPED: STATUS_NEEDS_REVIEW,
    RECOMPUTE_BLOCKED: STATUS_NEEDS_REVIEW,
    RECOMPUTE_REVIEWED: STATUS_REVIEWED,
}

_FACT_LABELS = {
    "EQUITY_EOD_PRICE": "closing price",
    "FX_SPOT_RATE": "exchange rate",
    "GILT_MARKET_CLOSE_PRICE": "gilt closing price",
    "GILT_REFERENCE_TERMS": "gilt terms",
    "TREASURY_EOD_PRICE": "Treasury end-of-day price",
    "TREASURY_SECURITY_REFERENCE_TERMS": "Treasury security terms",
    "UK_GILT_NOMINAL_SPOT_CURVE": "UK gilt spot curve point",
    "US_TREASURY_PAR_YIELD_CURVE": "US Treasury par yield",
    "MACRO_CPI": "CPI figure",
    "MACRO_GDP": "GDP figure",
}

#: The one number a reader compares, per metric. A metric not listed (the
#: reference terms, many fields) gets the explanation alone.
_VALUE_KEYS = {
    "EQUITY_EOD_PRICE": "close_price",
    "FX_SPOT_RATE": "rate",
    "GILT_MARKET_CLOSE_PRICE": "clean_price",
    "TREASURY_EOD_PRICE": "clean_price",
    "UK_GILT_NOMINAL_SPOT_CURVE": "spot_rate_pct",
    "US_TREASURY_PAR_YIELD_CURVE": "par_yield_pct",
    "MACRO_CPI": "value",
    "MACRO_GDP": "value",
}

_CALCULATION_LABELS = {
    "MODEL_IMPLIED_CLEAN_PRICE": "model price",
    "TREASURY_MODEL_IMPLIED_CLEAN_PRICE": "model price",
    "GILT_MODEL_RISK_METRICS": "model duration and DV01",
    "GILT_RISK_METRICS": "duration and DV01",
    "TREASURY_RISK_METRICS": "duration and DV01",
    "GILT_HOLDING_PERIOD_RETURN": "holding-period return",
    "GILT_TREASURY_SPREAD": "gilt-Treasury spread",
    "GILT_YIELD_SHOCK_SCENARIO": "yield scenario",
    "TREASURY_YIELD_SHOCK_SCENARIO": "yield scenario",
    "HYPOTHESIS_TEST": "hypothesis test",
}


@dataclass(frozen=True)
class Recalculation:
    label: str
    status: str


@dataclass(frozen=True)
class CorrectionNotice:
    correction_id: uuid.UUID
    corrected_at: dt.datetime
    #: What was corrected, e.g. "UK gilt spot curve point".
    label: str
    #: The values before and after, and the correction's own sentence;
    #: all None when a source behind either fact does not allow display.
    old_value: str | None
    new_value: str | None
    explanation: str | None
    #: The calculations this answer cited that were built on the corrected
    #: figure, in a stable order.
    recalculations: tuple[Recalculation, ...]


async def _fact_displayable(session: AsyncSession, fact_id: uuid.UUID) -> bool:
    """Every source behind the fact allows display; a fact with no source
    observation denies (fail closed, like evaluate_action itself)."""
    profile_ids = set(
        (
            await session.execute(
                select(SourceObservation.rights_profile_id)
                .join(
                    FactObservationLink,
                    FactObservationLink.source_observation_id == SourceObservation.id,
                )
                .where(FactObservationLink.accepted_fact_id == fact_id)
            )
        ).scalars()
    )
    if not profile_ids or None in profile_ids:
        return False
    for profile_id in profile_ids:
        if await evaluate_action(session, "display", profile_id) != RightsDecision.ALLOW:
            return False
    return True


async def correction_notices(
    session: AsyncSession, *, corrections: dict[uuid.UUID, uuid.UUID]
) -> dict[uuid.UUID, CorrectionNotice]:
    """`corrections` maps a message id to the correction event recorded on
    it. Returns a notice per message whose event still exists."""
    if not corrections:
        return {}
    events = {
        e.id: e
        for e in (
            await session.execute(
                select(CorrectionEvent).where(
                    CorrectionEvent.id.in_(set(corrections.values()))
                )
            )
        ).scalars()
    }
    facts = {
        f.id: f
        for f in (
            await session.execute(
                select(AcceptedFact).where(
                    AcceptedFact.id.in_(
                        {e.old_fact_id for e in events.values()}
                        | {e.new_fact_id for e in events.values()}
                    )
                )
            )
        ).scalars()
    }
    displayable = {
        event_id: await _fact_displayable(session, event.new_fact_id)
        and await _fact_displayable(session, event.old_fact_id)
        for event_id, event in events.items()
    }

    # The calculations each message cited.
    cited: dict[uuid.UUID, set[uuid.UUID]] = {}
    for message_id, result_id in (
        await session.execute(
            select(EvidenceBundle.research_message_id, EvidenceMember.calculation_result_id)
            .join(EvidenceMember, EvidenceMember.evidence_bundle_id == EvidenceBundle.id)
            .where(
                EvidenceBundle.research_message_id.in_(list(corrections)),
                EvidenceMember.kind == "CALCULATION",
            )
        )
    ).all():
        if message_id is not None and result_id is not None:
            cited.setdefault(message_id, set()).add(result_id)

    # Of those, the ones in each correction's impact set, and what the
    # recompute did to them.
    all_cited = set().union(*cited.values()) if cited else set()
    impacted: set[tuple[uuid.UUID, uuid.UUID]] = set()
    outcomes: dict[tuple[uuid.UUID, uuid.UUID], str] = {}
    metrics: dict[uuid.UUID, str] = {}
    if all_cited:
        impacted = {
            (row[0], row[1])
            for row in (
                await session.execute(
                    select(CorrectionImpact.correction_event_id, CorrectionImpact.target_id).where(
                        CorrectionImpact.correction_event_id.in_(list(events)),
                        CorrectionImpact.target_kind == IMPACT_CALCULATION,
                        CorrectionImpact.target_id.in_(list(all_cited)),
                    )
                )
            ).all()
        }
        outcomes = {
            (row[0], row[1]): row[2]
            for row in (
                await session.execute(
                    select(
                        CorrectionRecompute.correction_event_id,
                        CorrectionRecompute.calculation_result_id,
                        CorrectionRecompute.outcome,
                    ).where(
                        CorrectionRecompute.correction_event_id.in_(list(events)),
                        CorrectionRecompute.calculation_result_id.in_(list(all_cited)),
                    )
                )
            ).all()
        }
        metrics = {
            row[0]: row[1]
            for row in (
                await session.execute(
                    select(CalculationResult.id, CalculationResult.metric_id).where(
                        CalculationResult.id.in_(list(all_cited))
                    )
                )
            ).all()
        }

    notices: dict[uuid.UUID, CorrectionNotice] = {}
    for message_id, event_id in corrections.items():
        event = events.get(event_id)
        if event is None:
            continue
        recalculations = sorted(
            {
                Recalculation(
                    label=_CALCULATION_LABELS.get(metrics[result_id], "calculation"),
                    status=_STATUS_BY_OUTCOME.get(
                        outcomes.get((event_id, result_id), ""), STATUS_PENDING
                    ),
                )
                for result_id in cited.get(message_id, set())
                if (event_id, result_id) in impacted and result_id in metrics
            },
            key=lambda r: (r.label, r.status),
        )
        shown = displayable[event_id]
        key = _VALUE_KEYS.get(event.metric_id)

        def value_of(fact_id: uuid.UUID, shown: bool = shown, key: str | None = key) -> str | None:
            fact = facts.get(fact_id)
            if not shown or key is None or fact is None or fact.value.get(key) is None:
                return None
            return str(fact.value[key])

        notices[message_id] = CorrectionNotice(
            correction_id=event.id,
            corrected_at=event.created_at,
            label=_FACT_LABELS.get(event.metric_id, "figure"),
            old_value=value_of(event.old_fact_id),
            new_value=value_of(event.new_fact_id),
            explanation=event.explanation if shown else None,
            recalculations=tuple(recalculations),
        )
    return notices
