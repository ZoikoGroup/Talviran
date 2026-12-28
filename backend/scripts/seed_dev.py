"""Seeds the minimum governance + reference rows needed for the reference
endpoints and the P1 week 9 ingest pipeline to actually run instead of
failing closed by (correct) default. Run with:

    uv run python -m scripts.seed_dev

Idempotent: safe to run repeatedly against the same dev database — every
insert is guarded by a "does this already exist" check first.

Seeds the reference registry (issuer/instrument/alias/terms) for exactly
one gilt — the corrected seed instrument, ISIN GB0032452392 (4 1/4%
Treasury Stock 2036; see memory: the ISIN originally assumed,
GB00BDX8CX86, is a real but unrelated index-linked 2068 gilt). Reference
data is onboarded here deliberately, not auto-created by the connector —
see app.modules.market.pipeline.identity_resolution's docstring for why.
"""

import asyncio
import datetime as dt
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_session_factory
from app.modules.calculation.models import CalculationSpecification
from app.modules.calculation.service import CALCULATION_RIGHTS_PROFILE_CODE
from app.modules.market.pipeline.equity_ingest import equity_alias_value
from app.modules.policy.models import ActivationRecord, CapabilityStatus
from app.modules.reference.models import FiSovereignTerms, Instrument, InstrumentAlias, Issuer
from app.modules.reference.service import REFERENCE_RIGHTS_PROFILE_CODE
from app.modules.rights.models import RightsGrant, RightsProfile

_JURISDICTION = "GB"
_CAPABILITIES = [
    "reference.issuers.read",
    "reference.instruments.read",
    "research.answer",
    "calculation.results.read",
    "monitoring.alerts.create",
    "monitoring.alerts.read",
    "monitoring.rules.create",
    "monitoring.rules.read",
    "market.quotes.read",
]

UK_DMO_GILTS_RIGHTS_PROFILE_CODE = "uk-dmo.gilts"
BOE_YIELD_CURVE_RIGHTS_PROFILE_CODE = "boe.yield-curve"
UK_DMO_METHODOLOGY_RIGHTS_PROFILE_CODE = "uk-dmo.methodology"
FRANKFURTER_FX_RIGHTS_PROFILE_CODE = "frankfurter.fx"
DBNOMICS_MACRO_RIGHTS_PROFILE_CODE = "dbnomics.macro"
TWELVE_DATA_EQUITY_RIGHTS_PROFILE_CODE = "twelve-data.equity"
SEC_EDGAR_RIGHTS_PROFILE_CODE = "sec.edgar"
US_TREASURY_YIELD_CURVE_RIGHTS_PROFILE_CODE = "treasury.yield-curve"
TREASURY_DIRECT_SECURITIES_RIGHTS_PROFILE_CODE = "treasurydirect.securities"
#: FedInvest end-of-day security prices, also on treasurydirect.gov (see
#: connectors/treasury_fedinvest/client.py). Same open US government
#: publication as the securities feed above. Its terms page returned a
#: server error (505) when checked on 2026-12-08: re-read it before
#: relying on this in production.
TREASURY_FEDINVEST_PRICES_RIGHTS_PROFILE_CODE = "treasurydirect.fedinvest-prices"
#: A genuinely different license than UK_DMO_GILTS_RIGHTS_PROFILE_CODE
#: (its own source, its own terms) - "non-professional and
#: non-commercial use" only, confirmed live from the export flow's own
#: terms-of-use dialog, with no redistribution right granted. Deliberately
#: NOT given "export"/"redistribute" actions - RIGHTS-001's per-action
#: doctrine means this restriction is enforced structurally, not by
#: policy convention alone.
TRADEWEB_GILT_PRICES_RIGHTS_PROFILE_CODE = "tradeweb.gilt-prices"
#: A second, real, independent source for FX_SPOT_RATE (alongside
#: frankfurter.fx) - same publisher/licence as BOE_YIELD_CURVE_RIGHTS_
#: PROFILE_CODE (OGL v3.0), but its own profile code/dataset, per RIGHTS-
#: 001's per-source (not per-publisher) doctrine.
BOE_FX_RIGHTS_PROFILE_CODE = "boe.fx-rates"
#: Talvrin's own display right for its OWN computed output (duration/
#: DV01/convexity), distinct from TRADEWEB_GILT_PRICES_RIGHTS_PROFILE_CODE
#: which gates the underlying raw price Talvrin reads to compute this -
#: TAL-FI-GILT-001 Table 6/7's "Derived display/export" row is a separate
#: right from the source price's own retrieve/store/display rights, per
#: RIGHTS-001's per-action (not per-source) doctrine.
GILT_RISK_METRICS_RIGHTS_PROFILE_CODE = "talvrin.gilt-risk-metrics"
SEED_GILT_ISIN = "GB0032452392"

#: (issuer name, trading symbol, exchange, issuer country_code,
#: instrument currency_code) — the pilot equity list for the Twelve Data
#: connector. Talvrin's scope is UK and USA only (see memory: an earlier
#: version of this list was 5 Indian NSE stocks - a real, flagged scope
#: inconsistency, replaced here). Twelve Data's own symbol/exchange format
#: (separate params, not a dotted suffix, e.g. symbol="AAPL",
#: exchange="NASDAQ") was re-confirmed live via its key-free /symbol_search
#: endpoint (2026-09-24) for every symbol below, same convention originally
#: confirmed for NSE on 2026-09-18.
#:
#: The three UK names are their NASDAQ/NYSE-listed US ADRs, not their LSE
#: primary listings - a real constraint found via a real live ingest run
#: (2026-09-25): Twelve Data's free tier serves US-exchange symbols only,
#: LSE symbols 404 with "available starting with the Grow or Venture
#: plan". Still genuinely UK companies (Issuer.country_code stays "GB"),
#: just accessed through their USD-quoted US listing, which also sidesteps
#: LSE's pence-vs-pound quoting quirk entirely (no GBp normalisation
#: question to worry about).
#:
#: The exchange here is Twelve Data's exchange code, used both for the API
#: request and as the TICKER alias - not necessarily today's listing venue.
#: AstraZeneca's US line is now NYSE-listed ordinary shares (the Nasdaq ADR
#: is gone; TradingView charts it as NYSE:AZN). Twelve Data still serves
#: that series only as exchange=NASDAQ, and exchange=NYSE returns 404 -
#: both verified live 2026-12-05, same 189.13 USD close on both sides. So
#: AZN stays "NASDAQ" here until Twelve Data moves it. Changing it first
#: would break AZN ingestion.
PILOT_EQUITIES: tuple[tuple[str, str, str, str, str], ...] = (
    ("Apple Inc.", "AAPL", "NASDAQ", "US", "USD"),
    ("Microsoft Corporation", "MSFT", "NASDAQ", "US", "USD"),
    ("Vodafone Group Public Limited Company", "VOD", "NASDAQ", "GB", "USD"),
    ("BP p.l.c.", "BP", "NYSE", "GB", "USD"),
    ("AstraZeneca PLC", "AZN", "NASDAQ", "GB", "USD"),
)


async def _seed_capability_statuses(session: AsyncSession) -> None:
    for code in _CAPABILITIES:
        existing = (
            await session.execute(
                select(CapabilityStatus).where(
                    CapabilityStatus.capability_code == code,
                    CapabilityStatus.jurisdiction_code.is_(None),
                )
            )
        ).scalar_one_or_none()
        if existing is None:
            session.add(
                CapabilityStatus(capability_code=code, jurisdiction_code=None, status="AVAILABLE")
            )
            print(f"  + capability_status {code} -> AVAILABLE")


async def _seed_activation_record(session: AsyncSession) -> None:
    existing = (
        await session.execute(
            select(ActivationRecord).where(
                ActivationRecord.jurisdiction_code == _JURISDICTION,
                ActivationRecord.status == "ACTIVE",
            )
        )
    ).scalar_one_or_none()
    if existing is None:
        session.add(
            ActivationRecord(
                jurisdiction_code=_JURISDICTION,
                operating_entity="Talvrin Dev",
                status="ACTIVE",
                effective_from=dt.datetime.now(dt.UTC) - dt.timedelta(days=1),
                effective_to=None,
            )
        )
        print(f"  + activation_record {_JURISDICTION} -> ACTIVE")


#: Export (a dossier) and redistribute (a public share link) for the
#: sources whose terms allow reuse with attribution: Bank of England and UK
#: DMO (Open Government Licence v3.0), US Treasury and TreasuryDirect (US
#: government works), Frankfurter (ECB reference rates), DBnomics, and
#: Talvrin's own calculations. Decided by the product owner 2026-12-09 (item
#: 1.8). Twelve Data and Tradeweb are left out: their terms do not grant
#: redistribution, so an answer citing them cannot be exported or shared.
_SHAREABLE_ACTIONS = ["export", "redistribute"]


async def _seed_rights_profile(session: AsyncSession, code: str, actions: list[str]) -> None:
    profile = (
        await session.execute(select(RightsProfile).where(RightsProfile.code == code))
    ).scalar_one_or_none()
    if profile is None:
        profile = RightsProfile(code=code, status="ACTIVE")
        session.add(profile)
        await session.flush()
        print(f"  + rights_profile {code} -> ACTIVE")

    for action in actions:
        grant = (
            await session.execute(
                select(RightsGrant).where(
                    RightsGrant.rights_profile_id == profile.id,
                    RightsGrant.action == action,
                )
            )
        ).scalar_one_or_none()
        if grant is None:
            session.add(
                RightsGrant(rights_profile_id=profile.id, action=action, permission_state="ALLOW")
            )
            print(f"  + rights_grant {code}.{action} -> ALLOW")


async def _seed_gilt_reference_data(session: AsyncSession) -> None:
    existing_alias = (
        await session.execute(
            select(InstrumentAlias).where(
                InstrumentAlias.alias_type == "ISIN", InstrumentAlias.alias_value == SEED_GILT_ISIN
            )
        )
    ).scalar_one_or_none()
    if existing_alias is not None:
        return

    issuer = (
        await session.execute(select(Issuer).where(Issuer.name == "HM Treasury"))
    ).scalar_one_or_none()
    if issuer is None:
        issuer = Issuer(name="HM Treasury", country_code="GB", status="ACTIVE")
        session.add(issuer)
        await session.flush()
        print("  + issuer HM Treasury (GB)")

    instrument = Instrument(
        issuer_id=issuer.id,
        instrument_type="FI_SOVEREIGN",
        name="4 1/4% Treasury Stock 2036",
        currency_code="GBP",
        status="ACTIVE",
    )
    session.add(instrument)
    await session.flush()
    print(f"  + instrument {instrument.name} ({instrument.id})")

    session.add(
        InstrumentAlias(instrument_id=instrument.id, alias_type="ISIN", alias_value=SEED_GILT_ISIN)
    )
    print(f"  + instrument_alias ISIN {SEED_GILT_ISIN}")

    session.add(
        FiSovereignTerms(
            instrument_id=instrument.id,
            coupon_rate=Decimal("4.25"),
            coupon_frequency="SEMI_ANNUAL",
            day_count_convention="ACT_ACT_ICMA",
            first_issue_date=dt.date(2003, 2, 27),
            maturity_date=dt.date(2036, 3, 7),
            ex_dividend_days=7,
        )
    )
    print(f"  + fi_sovereign_terms for {instrument.name}")


async def _seed_equity_reference_data(session: AsyncSession) -> None:
    """One Instrument/Issuer/InstrumentAlias per pilot stock — no adapter
    table (unlike FiSovereignTerms), since only the price fact is needed
    right now; static attributes (sector, etc.) are a later addition if
    the similarity/recommendation work ever needs them.
    """
    for issuer_name, symbol, exchange_code, country_code, currency_code in PILOT_EQUITIES:
        alias_value = equity_alias_value(exchange_code, symbol)
        existing_alias = (
            await session.execute(
                select(InstrumentAlias).where(
                    InstrumentAlias.alias_type == "TICKER",
                    InstrumentAlias.alias_value == alias_value,
                )
            )
        ).scalar_one_or_none()
        if existing_alias is not None:
            continue

        issuer = (
            await session.execute(select(Issuer).where(Issuer.name == issuer_name))
        ).scalar_one_or_none()
        if issuer is None:
            issuer = Issuer(name=issuer_name, country_code=country_code, status="ACTIVE")
            session.add(issuer)
            await session.flush()
            print(f"  + issuer {issuer_name} ({country_code})")

        instrument = Instrument(
            issuer_id=issuer.id,
            instrument_type="EQUITY_COMMON",
            name=issuer_name,
            currency_code=currency_code,
            status="ACTIVE",
        )
        session.add(instrument)
        await session.flush()
        print(f"  + instrument {instrument.name} ({instrument.id})")

        session.add(
            InstrumentAlias(
                instrument_id=instrument.id, alias_type="TICKER", alias_value=alias_value
            )
        )
        print(f"  + instrument_alias TICKER {alias_value}")


async def _seed_calculation_specification(
    session: AsyncSession, *, code: str, version: str, description: str
) -> None:
    # DRAFT, not APPROVED: moving to APPROVED is FIN-001's dual-implementation
    # + golden-test governance sign-off, never something seed/app code decides.
    existing = (
        await session.execute(
            select(CalculationSpecification).where(CalculationSpecification.code == code)
        )
    ).scalar_one_or_none()
    if existing is None:
        session.add(
            CalculationSpecification(
                code=code, version=version, status="DRAFT", description=description
            )
        )
        print(f"  + calculation_specification {code} v{version} -> DRAFT")


async def seed() -> None:
    factory = get_session_factory()
    async with factory() as session:
        await _seed_capability_statuses(session)
        await _seed_activation_record(session)
        await _seed_rights_profile(session, REFERENCE_RIGHTS_PROFILE_CODE, ["retrieve"])
        await _seed_rights_profile(session, CALCULATION_RIGHTS_PROFILE_CODE, ["retrieve"])
        await _seed_rights_profile(
            session,
            UK_DMO_GILTS_RIGHTS_PROFILE_CODE,
            ["retrieve", "store", "display", *_SHAREABLE_ACTIONS],
        )
        await _seed_rights_profile(
            session,
            BOE_YIELD_CURVE_RIGHTS_PROFILE_CODE,
            ["retrieve", "store", "display", *_SHAREABLE_ACTIONS],
        )
        # A real, public, free US government feed (home.treasury.gov) - no
        # license terms restricting reuse, same openness as the BoE curve.
        await _seed_rights_profile(
            session,
            US_TREASURY_YIELD_CURVE_RIGHTS_PROFILE_CODE,
            ["retrieve", "store", "display", *_SHAREABLE_ACTIONS],
        )
        # treasurydirect.gov's own auctioned-securities feed - same open,
        # free, public US government data as the yield curve above.
        await _seed_rights_profile(
            session,
            TREASURY_DIRECT_SECURITIES_RIGHTS_PROFILE_CODE,
            ["retrieve", "store", "display", *_SHAREABLE_ACTIONS],
        )
        await _seed_rights_profile(
            session,
            TREASURY_FEDINVEST_PRICES_RIGHTS_PROFILE_CODE,
            ["retrieve", "store", "display", *_SHAREABLE_ACTIONS],
        )
        # Document rights are evaluated independently of whatever profile
        # governs price data from the same publisher (EVID-001 doctrine) -
        # a freely-published UK government methodology PDF, so index/embed/
        # ai are granted now even though nothing consumes them until P4b.
        await _seed_rights_profile(
            session,
            UK_DMO_METHODOLOGY_RIGHTS_PROFILE_CODE,
            ["retrieve", "store", "index", "embed", "ai", "display", *_SHAREABLE_ACTIONS],
        )
        await _seed_rights_profile(
            session,
            FRANKFURTER_FX_RIGHTS_PROFILE_CODE,
            ["retrieve", "store", "display", *_SHAREABLE_ACTIONS],
        )
        await _seed_rights_profile(
            session,
            DBNOMICS_MACRO_RIGHTS_PROFILE_CODE,
            ["retrieve", "store", "display", *_SHAREABLE_ACTIONS],
        )
        # SEC EDGAR filings (plan item 5.1). Display only, no export or
        # redistribution, until Legal approves the source-rights register:
        # TAL-DATA-REG-003 §6, "public access does not make every downstream
        # use unrestricted".
        await _seed_rights_profile(
            session, SEC_EDGAR_RIGHTS_PROFILE_CODE, ["retrieve", "store", "display"]
        )
        await _seed_rights_profile(
            session, TWELVE_DATA_EQUITY_RIGHTS_PROFILE_CODE, ["retrieve", "store", "display"]
        )
        await _seed_rights_profile(
            session, TRADEWEB_GILT_PRICES_RIGHTS_PROFILE_CODE, ["retrieve", "store", "display"]
        )
        await _seed_rights_profile(
            session,
            BOE_FX_RIGHTS_PROFILE_CODE,
            ["retrieve", "store", "display", *_SHAREABLE_ACTIONS],
        )
        await _seed_rights_profile(
            session, GILT_RISK_METRICS_RIGHTS_PROFILE_CODE, ["display", *_SHAREABLE_ACTIONS]
        )
        await _seed_gilt_reference_data(session)
        await _seed_equity_reference_data(session)
        await _seed_calculation_specification(
            session,
            code="gilt_price_yield_v1",
            version="1",
            description="UK DMO conventional-gilt price/yield formula (Section One).",
        )
        await _seed_calculation_specification(
            session,
            code="gilt_price_from_curve_v1",
            version="1",
            description=(
                "Model-implied gilt price from the BoE nominal spot curve — "
                "MODEL_IMPLIED basis, never a market quote."
            ),
        )
        await _seed_calculation_specification(
            session,
            code="gilt_risk_metrics_v1",
            version="1",
            description=(
                "Conventional-gilt Macaulay duration, modified duration, DV01, "
                "and convexity (FIN-001 §11). No external published source for "
                "these metrics exists; FIN-001 §26 FIN-O3 (Product+Methodology "
                "sign-off on the customer-facing definition) is not yet resolved "
                "- stays DRAFT until it is."
            ),
        )
        await _seed_calculation_specification(
            session,
            code="gilt_treasury_spread_v1",
            version="1",
            description=(
                "UK gilt vs US Treasury cross-market yield spread at matching "
                "benchmark tenors. Talvrin's own comparison methodology - "
                "neither market publishes a combined cross-market series."
            ),
        )
        await _seed_calculation_specification(
            session,
            code="gilt_holding_period_return_v1",
            version="1",
            description=(
                "Conventional-gilt holding-period return between two dates "
                "(price return + coupon income received, over starting dirty "
                "price). Standard textbook definition; no DMO-published source "
                "exists for returns."
            ),
        )
        await _seed_calculation_specification(
            session,
            code="treasury_price_from_curve_v1",
            version="1",
            description=(
                "Model-implied US Treasury Note/Bond pricing from the Treasury "
                "par-yield curve, discounting the security's own cash flows. "
                "No per-security Treasury price source exists at all - this is "
                "the only priced view of a Treasury Note/Bond this platform can "
                "currently produce. TIPS/Bill/FRN are out of scope - see the "
                "spec's own docstring."
            ),
        )
        await _seed_calculation_specification(
            session,
            code="treasury_risk_metrics_v1",
            version="1",
            description=(
                "US Treasury Note/Bond yield, Macaulay and modified duration, DV01 "
                "and convexity from the FedInvest end-of-day price (31 CFR 356 "
                "App. B price/yield, closed-form derivatives). DRAFT until "
                "Product+Methodology sign-off."
            ),
        )
        await _seed_calculation_specification(
            session,
            code="gilt_model_risk_metrics_v1",
            version="1",
            description=(
                "MODEL ESTIMATE: conventional-gilt yield, duration, DV01 and "
                "convexity from Talvrin's BoE-curve model price "
                "(gilt_price_from_curve_v1), via the DMO price/yield formula and "
                "gilt_risk_metrics_v1's closed-form derivatives. Used until a "
                "licensed gilt market price exists. DRAFT until "
                "Product+Methodology sign-off."
            ),
        )
        await _seed_calculation_specification(
            session,
            code="gilt_yield_shock_v1",
            version="1",
            description=(
                "SCENARIO (conditional, never an observation): a conventional gilt "
                "repriced with the DMO price/yield formula after a typed yield shock "
                "(add bp/pct, set pct, multiply x), with duration and convexity "
                "estimates labelled as approximations. TAL-GAP-002 section 8. DRAFT "
                "until its golden gate passes (scripts.approve_calculation_spec)."
            ),
        )
        await _seed_calculation_specification(
            session,
            code="treasury_yield_shock_v1",
            version="1",
            description=(
                "SCENARIO (conditional, never an observation): a fixed-coupon US "
                "Treasury Note or Bond repriced with the US Treasury price/yield "
                "formula (31 CFR 356 App. B) after a typed yield shock (add bp/pct, "
                "set pct, multiply x), from its FedInvest-price risk result, with "
                "duration and convexity estimates labelled as approximations. "
                "TAL-GAP-002 section 8. DRAFT until its golden gate passes "
                "(scripts.approve_calculation_spec)."
            ),
        )
        await _seed_calculation_specification(
            session,
            code="hypothesis_test_v1",
            version="1",
            description=(
                "HYPOTHESIS OUTCOME (never a rating): a user's proposition about one "
                "series (rose/fell every period, net rise/fall, always above/below a "
                "threshold) tested against accepted facts - supported, contradicted "
                "or inconclusive, with the evidence on each side, missing periods "
                "and comparability breaks. Descriptive only; association and causal "
                "questions are always inconclusive. TAL-GAP-002 section 6. DRAFT "
                "until its golden gate passes (scripts.approve_calculation_spec)."
            ),
        )
        await session.commit()
    print("Seed complete.")


if __name__ == "__main__":
    asyncio.run(seed())
