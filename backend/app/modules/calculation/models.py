"""calculation schema — everything Talvrin computes, as distinct from
everything it observes/reconciles (market.accepted_fact). This distinction
is load-bearing, not cosmetic: `calculation_result` is what backs the
`CALCULATION_RESULT` AllowedOutputType, `accepted_fact` backs
`FACTUAL_EVIDENCE` — a computed estimate must never be written into
`accepted_fact`, and a real observed value must never masquerade as a
calculation. See app/modules/calculation/specs/gilt_price_from_curve_v1's
docstring for why this matters concretely (a curve-implied gilt price is
not the same claim as an observed market price).

Unlike accepted_fact, calculation_result has no bitemporal exclusion
constraint: multiple calculation_specification versions — or entirely
different specs — legitimately coexist for the same subject/metric/date
(that's the whole point of calculation_specification_id being part of a
result's identity), so "one canonical value" isn't the invariant here the
way it is for accepted_fact.
"""

import datetime as dt
import uuid
from typing import Any

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, String, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base, CreatedAtMixin, UUIDPrimaryKeyMixin

# calculation_input.accepted_fact_id below declares an FK to
# market.accepted_fact by string — same cross-module import-resolution
# lesson as policy/models.py (week 3) and market/models.py (week 9): the
# module declaring a cross-schema FK must guarantee its target is imported.
from app.modules.market import models as _market_models  # noqa: F401

STATUS_DRAFT = "DRAFT"
STATUS_APPROVED = "APPROVED"
STATUS_DEPRECATED = "DEPRECATED"

BASIS_MODEL_IMPLIED = "MODEL_IMPLIED"
BASIS_OBSERVED_YIELD_DERIVED = "OBSERVED_YIELD_DERIVED"
#: A conditional experiment (gilt_yield_shock_v1): "if the yield were Y, the
#: price would be P". Never an observation and never the current value of
#: anything; always stored under its own scenario metric_id.
BASIS_SCENARIO = "SCENARIO"
#: A tested proposition (hypothesis_test_v1): supported, contradicted or
#: inconclusive for its stated conditions. Never a fact, never a rating.
BASIS_HYPOTHESIS_OUTCOME = "HYPOTHESIS_OUTCOME"


class CalculationSpecification(UUIDPrimaryKeyMixin, CreatedAtMixin, Base):
    """One row per (code, version) — FIN-001's dual-implementation +
    golden-test gate is what moves a spec from DRAFT to APPROVED; nothing
    in this schema enforces that gate itself (it's a CI/release-process
    gate, not a DB constraint), so `status` here is a record of that
    decision, not something the app can set unilaterally at compute time.
    """

    __tablename__ = "calculation_specification"
    __table_args__ = {"schema": "calculation"}

    code: Mapped[str] = mapped_column(String(64), unique=True)  # e.g. gilt_price_yield_v1
    version: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(16), default=STATUS_DRAFT)
    description: Mapped[str] = mapped_column(String(500))


class CalculationResult(UUIDPrimaryKeyMixin, CreatedAtMixin, Base):
    """`basis` records whether this value is derived from a real observed
    input (OBSERVED_YIELD_DERIVED) or is an estimate Talvrin computed with
    no real market quote behind it (MODEL_IMPLIED) — surfaced to the
    evidence/citation layer so a model-implied value is never displayed
    with market-price wording.
    """

    __tablename__ = "calculation_result"
    __table_args__ = {"schema": "calculation"}

    calculation_specification_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("calculation.calculation_specification.id"), index=True
    )
    subject_type: Mapped[str] = mapped_column(String(32))
    subject_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), index=True)
    metric_id: Mapped[str] = mapped_column(String(64), index=True)
    as_of_date: Mapped[dt.date]
    basis: Mapped[str] = mapped_column(String(32))
    value: Mapped[dict[str, Any]] = mapped_column(JSONB)
    status: Mapped[str] = mapped_column(String(32), default="ACTIVE")
    superseded_by_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), default=None)


class CalculationInput(UUIDPrimaryKeyMixin, Base):
    """Which accepted_fact row(s) fed a given calculation_result — NEVER a
    direct FK to source_observation (DATA-002: a calculation must be
    traceable to reconciled truth, not to an unreconciled raw candidate).
    """

    __tablename__ = "calculation_input"
    __table_args__ = {"schema": "calculation"}

    calculation_result_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("calculation.calculation_result.id"), index=True
    )
    accepted_fact_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("market.accepted_fact.id"), index=True
    )
    role: Mapped[str] = mapped_column(String(32))  # e.g. CURVE_POINT, REFERENCE_TERMS


#: CalculationDependency roles.
DEPENDENCY_MODEL_PRICE = "MODEL_PRICE"
DEPENDENCY_BASELINE = "BASELINE"


class CalculationDependency(UUIDPrimaryKeyMixin, CreatedAtMixin, Base):
    """A calculation_result computed from another calculation_result (plan
    item 2.3, TAL-GAP-001 G12 DependencyEdge): a gilt's model risk metrics
    from its model price, a scenario from its baseline. With
    CalculationInput (result <- accepted fact) this is the whole
    dependency graph a correction walks (calculation/lineage.py). Written
    by the pipeline that reads the input result, in the same transaction
    as the result itself; never edited (migration 0049).
    """

    __tablename__ = "calculation_dependency"
    __table_args__ = (
        UniqueConstraint(
            "calculation_result_id", "input_calculation_result_id",
            name="uq_calculation_dependency_edge",
        ),
        CheckConstraint(
            "calculation_result_id <> input_calculation_result_id",
            name="ck_calculation_dependency_not_self",
        ),
        {"schema": "calculation"},
    )

    calculation_result_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("calculation.calculation_result.id")
    )
    input_calculation_result_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("calculation.calculation_result.id"), index=True
    )
    role: Mapped[str] = mapped_column(String(32))


RECOMPUTE_RECOMPUTED = "RECOMPUTED"
RECOMPUTE_UNCHANGED = "UNCHANGED"
RECOMPUTE_ALREADY_SUPERSEDED = "ALREADY_SUPERSEDED"
RECOMPUTE_STOPPED = "STOPPED"
RECOMPUTE_BLOCKED = "BLOCKED"
RECOMPUTE_REVIEWED = "REVIEWED"
#: Retried by each ingestion run until recomputed or REVIEWED.
RECOMPUTE_RETRYABLE = (RECOMPUTE_STOPPED, RECOMPUTE_BLOCKED)


class CorrectionRecompute(UUIDPrimaryKeyMixin, CreatedAtMixin, Base):
    """What one material correction's recompute did to one calculation in
    its impact set (plan item 2.3, migration 0050; outcomes there).
    Written once by calculation/correction_recompute.py."""

    __tablename__ = "correction_recompute"
    __table_args__ = (
        UniqueConstraint(
            "correction_event_id", "calculation_result_id", name="uq_correction_recompute_result"
        ),
        {"schema": "calculation"},
    )

    correction_event_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("market.correction_event.id")
    )
    calculation_result_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("calculation.calculation_result.id")
    )
    outcome: Mapped[str] = mapped_column(String(20))
    new_calculation_result_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("calculation.calculation_result.id"), default=None
    )
    reason: Mapped[str | None] = mapped_column(String(500), default=None)
    attempts: Mapped[int] = mapped_column(default=1)
    review_note: Mapped[str | None] = mapped_column(String(500), default=None)
    updated_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


STATUS_JOB_PENDING = "PENDING"
STATUS_JOB_CLAIMED = "CLAIMED"
STATUS_JOB_DONE = "DONE"
STATUS_JOB_FAILED = "FAILED"


class CalculationJob(UUIDPrimaryKeyMixin, CreatedAtMixin, Base):
    """The out-of-process handoff P2's plan calls for: a request/ingest path
    enqueues a row here instead of calling
    curve_pricing.compute_and_persist_model_implied_price synchronously in
    its own transaction — see pipeline/job_queue.py for the claim/run
    worker loop this feeds. Plain Postgres queue (`FOR UPDATE SKIP LOCKED`),
    not a broker: nowhere near the volume that would justify one.
    """

    __tablename__ = "calculation_job"
    __table_args__ = {"schema": "calculation"}

    calculation_specification_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("calculation.calculation_specification.id"), index=True
    )
    subject_type: Mapped[str] = mapped_column(String(32))
    subject_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), index=True)
    as_of_date: Mapped[dt.date]
    status: Mapped[str] = mapped_column(String(16), default=STATUS_JOB_PENDING, index=True)
    attempts: Mapped[int] = mapped_column(default=0)
    last_error: Mapped[str | None] = mapped_column(String(1000), default=None)
    claimed_at: Mapped[dt.datetime | None] = mapped_column(default=None)
    completed_at: Mapped[dt.datetime | None] = mapped_column(default=None)


class CalculationSupersession(UUIDPrimaryKeyMixin, CreatedAtMixin, Base):
    """One row per recalculation that replaces a prior result — the
    calculation-side analogue of market.reconciliation_decision: why a new
    result exists, not just that it does (e.g. "curve updated" vs
    "methodology version bumped").
    """

    __tablename__ = "calculation_supersession"
    __table_args__ = {"schema": "calculation"}

    old_calculation_result_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("calculation.calculation_result.id"), index=True
    )
    new_calculation_result_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("calculation.calculation_result.id"), index=True
    )
    reason: Mapped[str] = mapped_column(String(500))
