"""Versioned per-metric reconciliation policy (DATA-002) — deliberately NOT
a universal source-authority ranking. A source can be primary for one
metric and secondary for another; authority lives here, scoped per metric,
never on the source's identity itself.

Only one source (uk-dmo) exists as of P1 week 9, so CONFLICT can't yet
happen in production — but the policy and reconcile() logic are built and
tested for the real multi-source case now (tests/unit exercises a
synthetic two-source disagreement), so this isn't retrofitted later under
pressure once a second source actually lands.
"""

from dataclasses import dataclass
from decimal import Decimal

CONFLICT_ACTION_FLAG = "FLAG_CONFLICT"
CONFLICT_ACTION_PREFER_ORDER = "PREFER_ORDER"


@dataclass(frozen=True)
class ReconciliationPolicy:
    metric_id: str
    # Precedence order for this metric specifically — not a global ranking.
    ordered_source_codes: tuple[str, ...]
    # Max acceptable numeric divergence between agreeing sources before
    # they count as disagreeing; None means values must match exactly
    # (appropriate for reference terms like coupon/maturity, not prices).
    tolerance: Decimal | None
    # FLAG_CONFLICT: disagreement always surfaces as CONFLICT, never
    # auto-resolved. PREFER_ORDER: disagreement is resolved by
    # ordered_source_codes precedence, but still recorded as a conflict
    # decision for audit — never a silent, unexplained pick.
    conflict_action: str
    # Which key in the metric's value dict `tolerance` applies to (e.g.
    # "rate" for FX). Every other key in the value dict still requires an
    # exact match regardless. Required when tolerance is set, ignored
    # (values must match exactly) when tolerance is None.
    tolerance_field: str | None = None


GILT_REFERENCE_TERMS_POLICY = ReconciliationPolicy(
    metric_id="GILT_REFERENCE_TERMS",
    ordered_source_codes=("uk-dmo",),
    tolerance=None,
    conflict_action=CONFLICT_ACTION_FLAG,
)

UK_GILT_NOMINAL_SPOT_CURVE_POLICY = ReconciliationPolicy(
    metric_id="UK_GILT_NOMINAL_SPOT_CURVE",
    ordered_source_codes=("boe",),
    tolerance=None,
    conflict_action=CONFLICT_ACTION_FLAG,
)

FX_SPOT_RATE_POLICY = ReconciliationPolicy(
    metric_id="FX_SPOT_RATE",
    # Two genuinely independent real sources for the same pair (GBP/USD)
    # for the first time in this codebase - boe_fx added specifically to
    # give this policy something real to reconcile (previously every
    # metric had exactly one source, so CONFLICT could only ever be
    # exercised synthetically in tests).
    ordered_source_codes=("frankfurter", "boe"),
    # 0.01 on a ~1.33 GBP/USD rate is ~0.75% - generous enough to absorb
    # normal cross-source snapshot-timing noise between two legitimate
    # sources (BoE's daily fix vs Frankfurter's ECB-blended rate), tight
    # enough to still flag a genuine disagreement. Not measured against
    # real same-day data the way _MAX_SEMANTIC_MATCH_DISTANCE was - BoE's
    # feed lags Frankfurter's by 1-2 business days, so a true same-day
    # pair wasn't available to compare at build time - a documented
    # judgment call, worth re-checking once real daily reconciliation
    # decisions accumulate.
    tolerance=Decimal("0.01"),
    tolerance_field="rate",
    conflict_action=CONFLICT_ACTION_FLAG,
)

MACRO_GDP_POLICY = ReconciliationPolicy(
    metric_id="MACRO_GDP",
    ordered_source_codes=("dbnomics",),
    tolerance=None,
    conflict_action=CONFLICT_ACTION_FLAG,
)

MACRO_CPI_POLICY = ReconciliationPolicy(
    metric_id="MACRO_CPI",
    ordered_source_codes=("dbnomics",),
    tolerance=None,
    conflict_action=CONFLICT_ACTION_FLAG,
)

EQUITY_EOD_PRICE_POLICY = ReconciliationPolicy(
    metric_id="EQUITY_EOD_PRICE",
    ordered_source_codes=("twelve-data",),
    tolerance=None,
    conflict_action=CONFLICT_ACTION_FLAG,
)

# A real market quote, not a model estimate - see
# market/connectors/tradeweb_gilts/client.py. Only one source today, same
# as every other metric here, but this is the metric MODEL_IMPLIED_
# CLEAN_PRICE (calculation.calculation_result) should eventually be
# reconciled/compared against once a second real price source exists -
# the two truth classes (accepted_fact here, calculation_result there)
# are never merged even then, this policy just governs THIS metric's own
# accepted_fact if/when a second source is added.
GILT_MARKET_CLOSE_PRICE_POLICY = ReconciliationPolicy(
    metric_id="GILT_MARKET_CLOSE_PRICE",
    ordered_source_codes=("tradeweb",),
    tolerance=None,
    conflict_action=CONFLICT_ACTION_FLAG,
)

US_TREASURY_PAR_YIELD_CURVE_POLICY = ReconciliationPolicy(
    metric_id="US_TREASURY_PAR_YIELD_CURVE",
    ordered_source_codes=("treasury",),
    tolerance=None,
    conflict_action=CONFLICT_ACTION_FLAG,
)

TREASURY_SECURITY_REFERENCE_TERMS_POLICY = ReconciliationPolicy(
    metric_id="TREASURY_SECURITY_REFERENCE_TERMS",
    ordered_source_codes=("treasurydirect",),
    tolerance=None,
    conflict_action=CONFLICT_ACTION_FLAG,
)

TREASURY_EOD_PRICE_POLICY = ReconciliationPolicy(
    metric_id="TREASURY_EOD_PRICE",
    ordered_source_codes=("fedinvest",),
    tolerance=None,
    conflict_action=CONFLICT_ACTION_FLAG,
)

# SEC filings: one source, a company's own filing; a later filing's
# different figure for the same period is a restatement (a revision).
SEC_FUNDAMENTALS_POLICIES = tuple(
    ReconciliationPolicy(
        metric_id=metric_id,
        ordered_source_codes=("sec-edgar",),
        tolerance=None,
        conflict_action=CONFLICT_ACTION_FLAG,
    )
    for metric_id in (
        "SEC_ANNUAL_REVENUE",
        "SEC_ANNUAL_NET_INCOME_TO_PARENT",
        "SEC_ANNUAL_DILUTED_EPS",
        "SEC_ANNUAL_BASIC_EPS",
        "SEC_YEAR_END_TOTAL_ASSETS",
    )
)

DEFAULT_POLICIES: dict[str, ReconciliationPolicy] = {
    GILT_REFERENCE_TERMS_POLICY.metric_id: GILT_REFERENCE_TERMS_POLICY,
    UK_GILT_NOMINAL_SPOT_CURVE_POLICY.metric_id: UK_GILT_NOMINAL_SPOT_CURVE_POLICY,
    FX_SPOT_RATE_POLICY.metric_id: FX_SPOT_RATE_POLICY,
    MACRO_GDP_POLICY.metric_id: MACRO_GDP_POLICY,
    MACRO_CPI_POLICY.metric_id: MACRO_CPI_POLICY,
    EQUITY_EOD_PRICE_POLICY.metric_id: EQUITY_EOD_PRICE_POLICY,
    GILT_MARKET_CLOSE_PRICE_POLICY.metric_id: GILT_MARKET_CLOSE_PRICE_POLICY,
    US_TREASURY_PAR_YIELD_CURVE_POLICY.metric_id: US_TREASURY_PAR_YIELD_CURVE_POLICY,
    TREASURY_SECURITY_REFERENCE_TERMS_POLICY.metric_id: TREASURY_SECURITY_REFERENCE_TERMS_POLICY,
    TREASURY_EOD_PRICE_POLICY.metric_id: TREASURY_EOD_PRICE_POLICY,
    **{policy.metric_id: policy for policy in SEC_FUNDAMENTALS_POLICIES},
}
