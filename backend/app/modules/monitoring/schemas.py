import datetime as dt
from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, EmailStr


class AlertOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    rule_id: UUID
    rule_version_id: UUID
    evaluation_id: UUID
    alert_type: str
    subject_id: UUID
    metric_id: str
    observed_value: Decimal
    threshold_value: Decimal
    knowledge_time: dt.datetime
    evidence_bundle_id: UUID | None
    status: str
    created_at: dt.datetime
    #: V24: None when no email applies; DELIVERED, RETRYING or DEAD_LETTER.
    #: `status` is the in-app state, which an email outage never changes.
    email_delivery: str | None = None
    email_attempts: int = 0
    #: V23: set when the value this alert was based on was later materially
    #: corrected. The alert itself is never rewritten - observed_value stays
    #: what was known when it fired; these say what it was corrected to.
    reassessment_correction_id: UUID | None = None
    corrected_value: Decimal | None = None
    correction_explanation: str | None = None


class RuleIn(BaseModel):
    metric_id: str
    predicate: str
    threshold_value: Decimal
    #: Required for instrument-scoped metrics (e.g. MODEL_IMPLIED_CLEAN_PRICE).
    instrument_isin: str | None = None
    #: Optional ticker for instrument metrics (e.g. NSE:TATAMOTORS, INFY)
    instrument_ticker: str | None = None
    #: Required for curve-point metrics (e.g. UK_GILT_NOMINAL_SPOT_CURVE).
    tenor_years: Decimal | None = None
    #: MON-001 §8 hysteresis. Unset means no hysteresis - every raw crossing fires.
    rearm_threshold: Decimal | None = None
    #: MON-001 §8 debounce. 0 means no debounce.
    debounce_seconds: int = 0
    #: MON-001 §14 EMAIL transport, opt-in. None/omitted means IN_APP only.
    notify_email: EmailStr | None = None


class RuleOut(BaseModel):
    """`id` is the stable rule id (MonitoringRule.id), not the current
    version's own id - a rule is addressed the same way across every
    version it's ever had, mirroring calculation_specification's own
    versioning discipline.
    """

    id: UUID
    status: str
    subject_type: str
    subject_id: UUID
    metric_id: str
    predicate: str
    threshold_value: Decimal
    rearm_threshold: Decimal | None
    debounce_seconds: int
    notify_email: str | None
    effective_from: dt.datetime
    created_at: dt.datetime
    #: V22: HEALTHY, AT_RISK, LAPSED or SUSPENDED; None until first evaluated.
    coverage_state: str | None = None
    last_evaluated_at: dt.datetime | None = None


class MonitoringHealthOut(BaseModel):
    """V22: whether the evaluator process is alive, read from its heartbeat.
    `evaluator` is RUNNING, STOPPED (heartbeat too old) or NEVER_RAN.
    While it isn't RUNNING no rule is being evaluated, whatever each rule's
    own coverage_state last said.
    """

    evaluator: str
    last_heartbeat_at: dt.datetime | None
