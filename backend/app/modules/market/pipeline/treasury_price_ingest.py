"""One TreasuryPriceCandidate (treasury_fedinvest connector output) through
rights check -> identity resolve (CUSIP, exact) -> observation write ->
reconcile/publish. Same shape as tradeweb_price_ingest.py.

An end-of-day price is true for its own day only, so valid_range is that
day: tomorrow's price is a different fact, not a correction.

A CUSIP that isn't an onboarded instrument is skipped, never created
(DATA-002): FedInvest lists every marketable Treasury, Talvrin onboards
the ones scripts/onboard_all_treasury_securities.py brought in.
"""

import datetime as dt
import hashlib
import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy.dialects.postgresql import Range
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.market.connectors.treasury_fedinvest.mapping import TreasuryPriceCandidate
from app.modules.market.pipeline.identity_resolution import (
    ResolvedIdentity,
    resolve_instrument_by_alias,
)
from app.modules.market.pipeline.ingest_tail import ingest_and_reconcile
from app.modules.market.pipeline.reconcile import ReconciliationOutcome
from app.modules.market.pipeline.reconciliation_policy import TREASURY_EOD_PRICE_POLICY
from app.modules.rights.engine import RightsDecision, evaluate_action

METRIC_TREASURY_EOD_PRICE = "TREASURY_EOD_PRICE"


@dataclass(frozen=True)
class TreasuryPriceIngestSkipped:
    reason: str


@dataclass(frozen=True)
class TreasuryPriceIngestResult:
    observation_id: uuid.UUID
    reconciliation: ReconciliationOutcome


def candidate_value(candidate: TreasuryPriceCandidate) -> dict[str, Any]:
    return {
        "cusip": candidate.cusip,
        "security_type": candidate.security_type,
        "coupon_rate_pct": str(candidate.coupon_rate_pct),
        "maturity_date": candidate.maturity_date.isoformat(),
        "price_date": candidate.price_date.isoformat(),
        "clean_price": str(candidate.end_of_day_price),
        "buy_price": str(candidate.buy_price) if candidate.buy_price is not None else None,
        "sell_price": str(candidate.sell_price) if candidate.sell_price is not None else None,
    }


def semantic_observation_key(
    *, source_code: str, dataset_code: str, cusip: str, price_date: dt.date
) -> str:
    raw = (
        f"{source_code}:{dataset_code}:{cusip}:{METRIC_TREASURY_EOD_PRICE}:{price_date.isoformat()}"
    )
    return hashlib.sha256(raw.encode()).hexdigest()


async def ingest_treasury_price_candidate(
    session: AsyncSession,
    *,
    candidate: TreasuryPriceCandidate,
    source_artifact_id: uuid.UUID,
    source_code: str,
    dataset_code: str,
    rights_profile_id: uuid.UUID,
    fetched_at: dt.datetime,
) -> TreasuryPriceIngestResult | TreasuryPriceIngestSkipped:
    if await evaluate_action(session, "store", rights_profile_id) != RightsDecision.ALLOW:
        return TreasuryPriceIngestSkipped(
            reason=f"rights check denied 'store' for profile {rights_profile_id}"
        )

    identity = await resolve_instrument_by_alias(
        session, alias_type="CUSIP", alias_value=candidate.cusip
    )
    if not isinstance(identity, ResolvedIdentity):
        return TreasuryPriceIngestSkipped(reason=identity.reason)

    day_start = dt.datetime.combine(candidate.price_date, dt.time.min, tzinfo=dt.UTC)
    valid_range: Range[dt.datetime] = Range(
        lower=day_start, upper=day_start + dt.timedelta(days=1), bounds="[)"
    )
    outcome = await ingest_and_reconcile(
        session,
        source_artifact_id=source_artifact_id,
        source_code=source_code,
        rights_profile_id=rights_profile_id,
        subject_type="INSTRUMENT",
        subject_id=identity.instrument_id,
        metric_id=METRIC_TREASURY_EOD_PRICE,
        semantic_observation_key=semantic_observation_key(
            source_code=source_code,
            dataset_code=dataset_code,
            cusip=candidate.cusip,
            price_date=candidate.price_date,
        ),
        value=candidate_value(candidate),
        valid_from=candidate.price_date,
        valid_range=valid_range,
        fetched_at=fetched_at,
        policy=TREASURY_EOD_PRICE_POLICY,
    )
    return TreasuryPriceIngestResult(
        observation_id=outcome.observation_id, reconciliation=outcome.reconciliation
    )
