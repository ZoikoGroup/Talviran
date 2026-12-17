"""assemble_research_answer against real Postgres: each of the five
branches, the PDP gate actually blocking when a capability is unregistered,
and the gilt-facts/yield-curve branches pulling real accepted_fact/
calculation_result rows (never fabricated ones) with correct labeling.
"""

import datetime as dt
import uuid
from decimal import Decimal
from unittest.mock import patch

import httpx
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import Range
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.modules.calculation.models import (
    BASIS_MODEL_IMPLIED,
    CalculationResult,
    CalculationSpecification,
)
from app.modules.calculation.pipeline.curve_pricing import METRIC_MODEL_IMPLIED_CLEAN_PRICE
from app.modules.evidence.models import (
    QUALITY_PASS,
    Document,
    DocumentChunk,
    DocumentVersion,
    EvidenceBundle,
    ParsedDocumentVersion,
)
from app.modules.evidence.service import (
    SEED_GILT_ISIN,
    assemble_research_answer,
    is_macro_answer,
)
from app.modules.market.models import (
    AcceptedFact,
    Dataset,
    FactObservationLink,
    Source,
    SourceArtifact,
    SourceObservation,
)
from app.modules.market.pipeline.curve_ingest import (
    METRIC_UK_GILT_NOMINAL_SPOT_CURVE,
    SUBJECT_TYPE_YIELD_CURVE_POINT,
    curve_point_subject_id,
)
from app.modules.market.pipeline.equity_ingest import METRIC_EQUITY_EOD_PRICE
from app.modules.market.pipeline.fx_ingest import METRIC_FX_SPOT_RATE, fx_pair_subject_id
from app.modules.market.pipeline.macro_ingest import macro_series_subject_id
from app.modules.market.pipeline.stages import METRIC_GILT_REFERENCE_TERMS
from app.modules.market.pipeline.tradeweb_price_ingest import METRIC_GILT_MARKET_CLOSE_PRICE
from app.modules.market.pipeline.treasury_curve_ingest import (
    METRIC_US_TREASURY_PAR_YIELD_CURVE,
    SUBJECT_TYPE_TREASURY_CURVE_POINT,
    treasury_curve_point_subject_id,
)
from app.modules.policy.allowed_output_type import AllowedOutputType
from app.modules.policy.models import ActivationRecord, CapabilityStatus
from app.modules.reference.models import Instrument, InstrumentAlias, Issuer
from app.modules.rights.models import RightsGrant, RightsProfile

_OPEN_RANGE: Range[dt.datetime] = Range(
    lower=dt.datetime(2003, 2, 27, tzinfo=dt.UTC), upper=None, bounds="[)"
)
_CURVE_DAY_RANGE: Range[dt.datetime] = Range(
    lower=dt.datetime(2026, 9, 14, tzinfo=dt.UTC),
    upper=dt.datetime(2026, 9, 15, tzinfo=dt.UTC),
    bounds="[)",
)


async def _seed_capability_and_jurisdiction(session: AsyncSession) -> None:
    session.add(
        CapabilityStatus(
            capability_code="research.answer", jurisdiction_code=None, status="AVAILABLE"
        )
    )
    session.add(
        ActivationRecord(
            jurisdiction_code="GB",
            operating_entity="Test Entity",
            status="ACTIVE",
            effective_from=dt.datetime.now(dt.UTC) - dt.timedelta(days=1),
            effective_to=None,
        )
    )
    await session.flush()


async def _seed_rights_profile(
    session: AsyncSession, *, code: str, actions: list[str]
) -> uuid.UUID:
    profile = RightsProfile(code=code, status="ACTIVE")
    session.add(profile)
    await session.flush()
    for action in actions:
        session.add(
            RightsGrant(rights_profile_id=profile.id, action=action, permission_state="ALLOW")
        )
    await session.flush()
    return profile.id


async def _seed_accrued_document_chunk(
    session: AsyncSession,
    *,
    rights_profile_id: uuid.UUID,
    text_content: str = (
        "Calculating accrued interest for conventional gilts: the "
        "ex-dividend convention means accrued interest can go negative inside the "
        "ex-dividend window."
    ),
) -> Document:
    source = Source(code=f"test-source-{uuid.uuid4().hex[:8]}", name="Test Source")
    session.add(source)
    await session.flush()
    dataset = Dataset(source_id=source.id, code="methodology-docs", name="Methodology Docs")
    session.add(dataset)
    await session.flush()
    artifact = SourceArtifact(
        dataset_id=dataset.id, sha256=uuid.uuid4().hex + uuid.uuid4().hex,
        storage_ref="test://fixture", media_type="application/pdf", byte_length=1,
        retrieved_at=dt.datetime.now(dt.UTC),
    )
    session.add(artifact)
    await session.flush()

    document = Document(title="UK DMO Worked Examples (test)", media_type="application/pdf")
    session.add(document)
    await session.flush()
    version = DocumentVersion(
        document_id=document.id, source_artifact_id=artifact.id,
        rights_profile_id=rights_profile_id, retrieved_at=dt.datetime.now(dt.UTC),
    )
    session.add(version)
    await session.flush()
    parsed = ParsedDocumentVersion(
        document_version_id=version.id, parser_name="test", parser_version="1",
        parse_started_at=dt.datetime.now(dt.UTC), extraction_quality=QUALITY_PASS,
    )
    session.add(parsed)
    await session.flush()
    session.add(
        DocumentChunk(
            parsed_document_version_id=parsed.id, chunker_version="1", ordinal=0,
            page_start=5, text_content=text_content,
            content_hash=uuid.uuid4().hex + uuid.uuid4().hex,
        )
    )
    await session.flush()
    return document


async def _seed_gilt(session: AsyncSession) -> Instrument:
    issuer = Issuer(name="HM Treasury", country_code="GB", status="ACTIVE")
    session.add(issuer)
    await session.flush()
    instrument = Instrument(
        issuer_id=issuer.id, instrument_type="FI_SOVEREIGN",
        name="4 1/4% Treasury Stock 2036", currency_code="GBP", status="ACTIVE",
    )
    session.add(instrument)
    await session.flush()
    session.add(
        InstrumentAlias(instrument_id=instrument.id, alias_type="ISIN", alias_value=SEED_GILT_ISIN)
    )
    await session.flush()
    return instrument


async def _seed_another_gilt(
    session: AsyncSession, *, isin: str, name: str, redemption_date: str, coupon_rate: str,
) -> Instrument:
    """A second, independently-named/ISIN'd gilt - for exercising the
    multi-gilt resolution and disambiguation paths _gilt_facts_reply
    gained once scripts.onboard_all_gilts widened real coverage beyond
    the single seed instrument these other fixtures assume.
    """
    issuer = (
        await session.execute(select(Issuer).where(Issuer.name == "HM Treasury"))
    ).scalar_one_or_none()
    if issuer is None:
        issuer = Issuer(name="HM Treasury", country_code="GB", status="ACTIVE")
        session.add(issuer)
        await session.flush()
    instrument = Instrument(
        issuer_id=issuer.id, instrument_type="FI_SOVEREIGN", name=name,
        currency_code="GBP", status="ACTIVE",
    )
    session.add(instrument)
    await session.flush()
    session.add(InstrumentAlias(instrument_id=instrument.id, alias_type="ISIN", alias_value=isin))
    session.add(
        AcceptedFact(
            subject_type="INSTRUMENT", subject_id=instrument.id,
            metric_id=METRIC_GILT_REFERENCE_TERMS, valid_range=_OPEN_RANGE,
            knowledge_range=Range(lower=dt.datetime.now(dt.UTC), upper=None, bounds="[)"),
            value={
                "instrument_name": name, "gilt_type": "CONVENTIONAL", "coupon_rate": coupon_rate,
                "redemption_date": redemption_date, "first_issue_date": "2020-01-01",
                "dividend_dates": "some dates",
            },
            status="ACTIVE",
        )
    )
    await session.flush()
    return instrument


async def _seed_reference_fact(
    session: AsyncSession, instrument_id: uuid.UUID, *, knowledge_time: dt.datetime | None = None
) -> None:
    session.add(
        AcceptedFact(
            subject_type="INSTRUMENT", subject_id=instrument_id,
            metric_id=METRIC_GILT_REFERENCE_TERMS, valid_range=_OPEN_RANGE,
            knowledge_range=Range(
                lower=knowledge_time or dt.datetime.now(dt.UTC), upper=None, bounds="[)"
            ),
            value={
                "instrument_name": "4 1/4% Treasury Stock 2036",
                "gilt_type": "CONVENTIONAL", "coupon_rate": "4.25",
                "redemption_date": "2036-03-07", "first_issue_date": "2003-02-27",
                "dividend_dates": "07-Mar and 07-Sep",
            },
            status="ACTIVE",
        )
    )
    await session.flush()


async def _seed_curve_points(
    session: AsyncSession,
    tenor_to_rate: dict[str, str],
    *,
    knowledge_time: dt.datetime | None = None,
) -> None:
    for tenor, rate in tenor_to_rate.items():
        session.add(
            AcceptedFact(
                subject_type=SUBJECT_TYPE_YIELD_CURVE_POINT,
                subject_id=curve_point_subject_id(Decimal(tenor)),
                metric_id=METRIC_UK_GILT_NOMINAL_SPOT_CURVE,
                valid_range=_CURVE_DAY_RANGE,
                knowledge_range=Range(
                    lower=knowledge_time or dt.datetime.now(dt.UTC), upper=None, bounds="[)"
                ),
                value={"tenor_years": tenor, "spot_rate_pct": rate},
                status="ACTIVE",
            )
        )
    await session.flush()


async def _seed_treasury_curve_points(
    session: AsyncSession,
    field_to_rate: dict[str, str],
    *,
    knowledge_time: dt.datetime | None = None,
) -> None:
    labels = {
        "BC_1MONTH": "1 Month", "BC_3MONTH": "3 Month", "BC_6MONTH": "6 Month",
        "BC_1YEAR": "1 Year", "BC_2YEAR": "2 Year", "BC_5YEAR": "5 Year",
        "BC_10YEAR": "10 Year", "BC_20YEAR": "20 Year", "BC_30YEAR": "30 Year",
    }
    for field, rate in field_to_rate.items():
        session.add(
            AcceptedFact(
                subject_type=SUBJECT_TYPE_TREASURY_CURVE_POINT,
                subject_id=treasury_curve_point_subject_id(field),
                metric_id=METRIC_US_TREASURY_PAR_YIELD_CURVE,
                valid_range=_CURVE_DAY_RANGE,
                knowledge_range=Range(
                    lower=knowledge_time or dt.datetime.now(dt.UTC), upper=None, bounds="[)"
                ),
                value={"tenor_field": field, "tenor_label": labels[field], "par_yield_pct": rate},
                status="ACTIVE",
            )
        )
    await session.flush()


async def _seed_model_implied_price(session: AsyncSession, instrument_id: uuid.UUID) -> None:
    spec = CalculationSpecification(
        code=f"test-spec-{uuid.uuid4().hex[:8]}", version="1", status="DRAFT",
        description="test",
    )
    session.add(spec)
    await session.flush()
    session.add(
        CalculationResult(
            calculation_specification_id=spec.id,
            subject_type="INSTRUMENT", subject_id=instrument_id,
            metric_id=METRIC_MODEL_IMPLIED_CLEAN_PRICE, as_of_date=dt.date(2026, 9, 14),
            basis=BASIS_MODEL_IMPLIED,
            value={"dirty_price": "92.44", "accrued_interest": "0.08", "clean_price": "92.36"},
            status="ACTIVE",
        )
    )
    await session.flush()


async def _seed_market_close_price(
    session: AsyncSession, instrument_id: uuid.UUID, *, knowledge_time: dt.datetime | None = None
) -> None:
    session.add(
        AcceptedFact(
            subject_type="INSTRUMENT", subject_id=instrument_id,
            metric_id=METRIC_GILT_MARKET_CLOSE_PRICE, valid_range=_CURVE_DAY_RANGE,
            knowledge_range=Range(
                lower=knowledge_time or dt.datetime.now(dt.UTC), upper=None, bounds="[)"
            ),
            value={
                "instrument_name": "4 1/4% Treasury Stock 2036",
                "instrument_type": "Conventional",
                "clean_price": "93.410", "dirty_price": "93.512",
                "yield_pct": "4.612", "mod_duration": "7.912",
                "accrued_interest": "0.102",
            },
            status="ACTIVE",
        )
    )
    await session.flush()


async def _seed_fx_fact(
    session: AsyncSession, *, rate: str = "1.3350", knowledge_time: dt.datetime | None = None
) -> AcceptedFact:
    fact = AcceptedFact(
        subject_type="FX_PAIR", subject_id=fx_pair_subject_id("GBP", "USD"),
        metric_id=METRIC_FX_SPOT_RATE, valid_range=_CURVE_DAY_RANGE,
        knowledge_range=Range(
            lower=knowledge_time or dt.datetime.now(dt.UTC), upper=None, bounds="[)"
        ),
        value={"base_currency": "GBP", "quote_currency": "USD", "rate": rate},
        status="ACTIVE",
    )
    session.add(fact)
    await session.flush()
    return fact


async def _link_fact_to_new_observation(
    session: AsyncSession, *, fact: AcceptedFact, rights_profile_id: uuid.UUID
) -> None:
    """A real observation, linked via FactObservationLink, backed by its
    own distinct rights_profile_id - the exact shape _confirming_source_
    count counts, mirroring how a real second source (e.g. boe) actually
    gets linked in production by reconcile.py.
    """
    source = Source(code=f"test-source-{uuid.uuid4().hex[:8]}", name="Test Source")
    session.add(source)
    await session.flush()
    dataset = Dataset(source_id=source.id, code="rates", name="Test Rates")
    session.add(dataset)
    await session.flush()
    artifact = SourceArtifact(
        dataset_id=dataset.id, sha256=uuid.uuid4().hex + uuid.uuid4().hex,
        storage_ref="test://fx-fixture", media_type="application/json", byte_length=1,
        retrieved_at=dt.datetime.now(dt.UTC),
    )
    session.add(artifact)
    await session.flush()
    observation = SourceObservation(
        source_artifact_id=artifact.id, rights_profile_id=rights_profile_id,
        subject_type=fact.subject_type, subject_id=fact.subject_id, metric_id=fact.metric_id,
        semantic_observation_key=str(uuid.uuid4()), raw_value=fact.value,
        observed_at=dt.datetime.now(dt.UTC),
    )
    session.add(observation)
    await session.flush()
    session.add(
        FactObservationLink(
            accepted_fact_id=fact.id, source_observation_id=observation.id, role="PRIMARY"
        )
    )
    await session.flush()


async def _seed_equity(
    session: AsyncSession, *, issuer_name: str, symbol: str, exchange: str = "NASDAQ",
) -> Instrument:
    issuer = Issuer(name=issuer_name, country_code="US", status="ACTIVE")
    session.add(issuer)
    await session.flush()
    instrument = Instrument(
        issuer_id=issuer.id, instrument_type="EQUITY_COMMON", name=issuer_name,
        currency_code="USD", status="ACTIVE",
    )
    session.add(instrument)
    await session.flush()
    session.add(
        InstrumentAlias(
            instrument_id=instrument.id, alias_type="TICKER", alias_value=f"{exchange}:{symbol}"
        )
    )
    await session.flush()
    return instrument


async def _seed_equity_fact(
    session: AsyncSession, *, instrument_id: uuid.UUID, close_price: str = "335.92",
    symbol: str = "AAPL", exchange: str = "NASDAQ", knowledge_time: dt.datetime | None = None,
) -> None:
    session.add(
        AcceptedFact(
            subject_type="INSTRUMENT", subject_id=instrument_id, metric_id=METRIC_EQUITY_EOD_PRICE,
            valid_range=_CURVE_DAY_RANGE,
            knowledge_range=Range(
                lower=knowledge_time or dt.datetime.now(dt.UTC), upper=None, bounds="[)"
            ),
            value={
                "symbol": symbol, "exchange": exchange, "close_price": close_price,
                "currency_code": "USD",
            },
            status="ACTIVE",
        )
    )
    await session.flush()


async def test_fx_query_returns_real_rate_confirmed_by_two_sources(
    db_session: AsyncSession,
) -> None:
    await _seed_capability_and_jurisdiction(db_session)
    frankfurter_rights = await _seed_rights_profile(
        db_session, code="frankfurter.fx", actions=["display"]
    )
    boe_rights = await _seed_rights_profile(db_session, code="boe.fx-rates", actions=["display"])
    fact = await _seed_fx_fact(db_session)
    await _link_fact_to_new_observation(db_session, fact=fact, rights_profile_id=frankfurter_rights)
    await _link_fact_to_new_observation(db_session, fact=fact, rights_profile_id=boe_rights)

    answer = await assemble_research_answer(
        db_session, query_text="what is the gbp to usd exchange rate",
        principal_id=None, account_id=None,
    )

    assert answer.allowed_output_type == AllowedOutputType.FACTUAL_EVIDENCE
    assert answer.facts is not None
    rows = dict(answer.facts.rows)
    assert rows["Spot rate"] == "1.3350"
    assert rows["Confirmed by"] == "2 independent sources"
    assert "2 independent sources" in answer.text
    assert answer.evidence_bundle_id is not None


async def test_fx_query_with_one_source_reports_singular(db_session: AsyncSession) -> None:
    await _seed_capability_and_jurisdiction(db_session)
    frankfurter_rights = await _seed_rights_profile(
        db_session, code="frankfurter.fx", actions=["display"]
    )
    fact = await _seed_fx_fact(db_session)
    await _link_fact_to_new_observation(db_session, fact=fact, rights_profile_id=frankfurter_rights)

    answer = await assemble_research_answer(
        db_session, query_text="exchange rate please", principal_id=None, account_id=None,
    )

    assert answer.facts is not None
    rows = dict(answer.facts.rows)
    assert rows["Confirmed by"] == "1 independent source"


async def test_fx_query_without_display_rights_falls_back(db_session: AsyncSession) -> None:
    await _seed_capability_and_jurisdiction(db_session)
    fact = await _seed_fx_fact(db_session)
    profile_id = await _seed_rights_profile(
        db_session, code="frankfurter.fx", actions=["retrieve"]
    )
    await _link_fact_to_new_observation(db_session, fact=fact, rights_profile_id=profile_id)

    answer = await assemble_research_answer(
        db_session, query_text="what is the gbp usd exchange rate",
        principal_id=None, account_id=None,
    )

    assert answer.facts is None
    assert answer.evidence_bundle_id is None


async def test_fx_query_with_no_data_falls_back(db_session: AsyncSession) -> None:
    await _seed_capability_and_jurisdiction(db_session)
    await _seed_rights_profile(db_session, code="frankfurter.fx", actions=["display"])

    answer = await assemble_research_answer(
        db_session, query_text="what is the gbp usd exchange rate",
        principal_id=None, account_id=None,
    )

    assert answer.facts is None
    assert answer.evidence_bundle_id is None


async def test_equity_query_matches_by_uppercase_ticker(db_session: AsyncSession) -> None:
    await _seed_capability_and_jurisdiction(db_session)
    await _seed_rights_profile(db_session, code="twelve-data.equity", actions=["display"])
    instrument = await _seed_equity(db_session, issuer_name="Apple Inc.", symbol="AAPL")
    await _seed_equity_fact(db_session, instrument_id=instrument.id, close_price="335.92")

    answer = await assemble_research_answer(
        db_session, query_text="what's AAPL trading at", principal_id=None, account_id=None,
    )

    assert answer.allowed_output_type == AllowedOutputType.FACTUAL_EVIDENCE
    assert answer.facts is not None
    rows = dict(answer.facts.rows)
    assert rows["Close price"] == "335.92 USD"
    assert rows["Ticker"] == "NASDAQ:AAPL"
    assert answer.evidence_bundle_id is not None


async def test_equity_query_resolves_dual_listed_ticker_by_data_availability(
    db_session: AsyncSession,
) -> None:
    """A real bug found live (not in this test suite originally): a
    dual-listed issuer onboarded under two exchanges sharing the same bare
    symbol ("VOD" on both LSE and, via its NASDAQ ADR) made every bare-
    ticker query see 2 matches and silently fall through to "no data" -
    even though only the NASDAQ listing actually has a tracked price.
    Breaking the tie by which listing has real accepted_fact data is
    still deterministic (the symbol match itself was never ambiguous),
    not a guess about identity.
    """
    await _seed_capability_and_jurisdiction(db_session)
    await _seed_rights_profile(db_session, code="twelve-data.equity", actions=["display"])
    lse_instrument = await _seed_equity(
        db_session, issuer_name="Vodafone Group", symbol="VOD", exchange="LSE"
    )
    nasdaq_instrument = await _seed_equity(
        db_session, issuer_name="Vodafone Group", symbol="VOD", exchange="NASDAQ"
    )
    # LSE listing deliberately has NO accepted_fact - never ingested,
    # matching the real pilot data (only the ADR line is tracked).
    await _seed_equity_fact(
        db_session, instrument_id=nasdaq_instrument.id, close_price="16.49",
        symbol="VOD", exchange="NASDAQ",
    )

    answer = await assemble_research_answer(
        db_session, query_text="VOD", principal_id=None, account_id=None,
    )

    assert answer.facts is not None, "bare 'VOD' must resolve to NASDAQ, not fall through"
    rows = dict(answer.facts.rows)
    assert rows["Ticker"] == "NASDAQ:VOD"
    assert rows["Close price"] == "16.49 USD"
    assert lse_instrument.id != nasdaq_instrument.id  # sanity: genuinely two instruments


async def test_stale_equity_price_is_dated_and_carries_a_visible_note(
    db_session: AsyncSession,
) -> None:
    """2026-12-05 live report: a five-week-old BP close was served as
    "closed at 49.79000 USD." - the feed's padding, no date, and its age
    shown only by the citation pill, collapsed inside Evidence."""
    await _seed_capability_and_jurisdiction(db_session)
    await _seed_rights_profile(db_session, code="twelve-data.equity", actions=["display"])
    instrument = await _seed_equity(
        db_session, issuer_name="BP p.l.c.", symbol="BP", exchange="NYSE"
    )
    await _seed_equity_fact(
        db_session, instrument_id=instrument.id, close_price="49.79000",
        symbol="BP", exchange="NYSE",
        knowledge_time=dt.datetime.now(dt.UTC) - dt.timedelta(days=37),
    )

    answer = await assemble_research_answer(
        db_session, query_text="What is BP's current share price?",
        principal_id=None, account_id=None,
    )

    assert answer.facts is not None
    rows = dict(answer.facts.rows)
    assert rows["Close price"] == "49.79 USD"
    assert rows["Trade date"] == "2026-09-14"  # _CURVE_DAY_RANGE, the fact's valid day
    assert answer.text == "BP p.l.c. (NYSE:BP) closed at 49.79 USD on 2026-09-14."
    assert answer.citations[0].pill == "UNAVAILABLE"
    assert answer.note is not None
    assert "Not a current value" in answer.note
    assert "37 days ago" in answer.note


async def test_current_equity_price_has_no_staleness_note(db_session: AsyncSession) -> None:
    await _seed_capability_and_jurisdiction(db_session)
    await _seed_rights_profile(db_session, code="twelve-data.equity", actions=["display"])
    instrument = await _seed_equity(db_session, issuer_name="Apple Inc.", symbol="AAPL")
    await _seed_equity_fact(db_session, instrument_id=instrument.id, close_price="335.92")

    answer = await assemble_research_answer(
        db_session, query_text="what's AAPL trading at", principal_id=None, account_id=None,
    )

    assert answer.citations[0].pill == "CURRENT"
    assert answer.note is None


async def test_equity_query_matches_by_lowercase_company_name(db_session: AsyncSession) -> None:
    await _seed_capability_and_jurisdiction(db_session)
    await _seed_rights_profile(db_session, code="twelve-data.equity", actions=["display"])
    instrument = await _seed_equity(db_session, issuer_name="Apple Inc.", symbol="AAPL")
    await _seed_equity_fact(db_session, instrument_id=instrument.id, close_price="335.92")

    answer = await assemble_research_answer(
        db_session, query_text="what's apple's stock price today",
        principal_id=None, account_id=None,
    )

    assert answer.facts is not None
    assert dict(answer.facts.rows)["Close price"] == "335.92 USD"


async def test_equity_query_bp_ticker_does_not_false_positive_on_basis_points(
    db_session: AsyncSession,
) -> None:
    """A real collision found while building this: "BP" is also common
    finance jargon for "basis points". Lowercase "bp" in that context must
    never be mistaken for the BP p.l.c. ticker - only exact-case "BP"
    should match.
    """
    await _seed_capability_and_jurisdiction(db_session)
    await _seed_rights_profile(db_session, code="twelve-data.equity", actions=["display"])
    instrument = await _seed_equity(
        db_session, issuer_name="BP p.l.c.", symbol="BP", exchange="NYSE",
    )
    await _seed_equity_fact(
        db_session, instrument_id=instrument.id, close_price="35.10", symbol="BP", exchange="NYSE",
    )

    answer = await assemble_research_answer(
        db_session, query_text="what does a 10 bp move in yield mean",
        principal_id=None, account_id=None,
    )

    assert answer.facts is None, "lowercase 'bp' jargon must not match the BP ticker"


async def test_equity_query_bp_uppercase_ticker_does_match(db_session: AsyncSession) -> None:
    await _seed_capability_and_jurisdiction(db_session)
    await _seed_rights_profile(db_session, code="twelve-data.equity", actions=["display"])
    instrument = await _seed_equity(
        db_session, issuer_name="BP p.l.c.", symbol="BP", exchange="NYSE",
    )
    await _seed_equity_fact(
        db_session, instrument_id=instrument.id, close_price="35.10", symbol="BP", exchange="NYSE",
    )

    answer = await assemble_research_answer(
        db_session, query_text="what is BP's share price", principal_id=None, account_id=None,
    )

    assert answer.facts is not None
    assert dict(answer.facts.rows)["Close price"] == "35.10 USD"


async def test_equity_query_with_no_company_mentioned_falls_through(
    db_session: AsyncSession,
) -> None:
    await _seed_capability_and_jurisdiction(db_session)
    await _seed_rights_profile(db_session, code="twelve-data.equity", actions=["display"])
    instrument = await _seed_equity(db_session, issuer_name="Apple Inc.", symbol="AAPL")
    await _seed_equity_fact(db_session, instrument_id=instrument.id)

    answer = await assemble_research_answer(
        db_session, query_text="what's the capital of France?",
        principal_id=None, account_id=None,
    )

    assert answer.facts is None
    assert answer.allowed_output_type == AllowedOutputType.NEUTRAL_EDUCATION


async def test_equity_query_without_display_rights_falls_back(db_session: AsyncSession) -> None:
    await _seed_capability_and_jurisdiction(db_session)
    await _seed_rights_profile(db_session, code="twelve-data.equity", actions=["retrieve"])
    instrument = await _seed_equity(db_session, issuer_name="Apple Inc.", symbol="AAPL")
    await _seed_equity_fact(db_session, instrument_id=instrument.id)

    answer = await assemble_research_answer(
        db_session, query_text="AAPL price", principal_id=None, account_id=None,
    )

    assert answer.facts is None
    assert answer.evidence_bundle_id is None


# ---------------------------------------------------------------- E1 / E2
# 2026-11-10 UAT gap analysis: two reproduced wrong-entity-routing defects.
# E1 - "NVIDIA financials & TradingView chart" matched both
# _mentions_global_index (via the stray "tradingview" keyword) and
# _mentions_deep_equity, and because global-index was checked first in
# _dispatch_answer, the query was misrouted to "global market indices not
# yet connected" instead of the correct equity-fundamentals answer.
# E2 - a bare "$MELI" fell through every branch to the fully generic
# _default_reply with zero acknowledgment that a specific ticker had even
# been named.


async def test_nvidia_financials_and_tradingview_chart_routes_to_deep_equity(
    db_session: AsyncSession,
) -> None:
    """The exact E1 reproduction query. NVDA is deliberately NOT onboarded
    as a real instrument (DATA-002: no fabricated coverage) - the correct
    outcome is an honest "equity fundamentals / deep research" refusal,
    never "global market indices" and never a real NVIDIA answer.
    """
    await _seed_capability_and_jurisdiction(db_session)
    answer = await assemble_research_answer(
        db_session, query_text="NVIDIA financials & TradingView chart",
        principal_id=None, account_id=None,
    )

    assert "global market indices" not in answer.text
    assert "equity fundamentals" in answer.text
    assert answer.facts is None
    assert answer.evidence_bundle_id is None


async def test_nvidia_financials_alone_routes_to_deep_equity(db_session: AsyncSession) -> None:
    await _seed_capability_and_jurisdiction(db_session)
    answer = await assemble_research_answer(
        db_session, query_text="NVIDIA financials", principal_id=None, account_id=None,
    )
    assert "equity fundamentals" in answer.text
    assert "global market indices" not in answer.text


async def test_nvidia_price_says_nvda_is_not_covered(db_session: AsyncSession) -> None:
    """A price question about an uncovered large cap names the ticker and
    says it isn't covered - not "equity fundamentals isn't connected",
    which is the wrong reason for a price question (2026-12-10)."""
    await _seed_capability_and_jurisdiction(db_session)
    answer = await assemble_research_answer(
        db_session, query_text="NVIDIA price", principal_id=None, account_id=None,
    )
    assert "$NVDA" in answer.text
    assert "isn't in Talvrin's current reconciled coverage" in answer.text
    assert "equity fundamentals" not in answer.text
    assert answer.facts is None


async def test_global_indices_query_still_routes_to_global_index(
    db_session: AsyncSession,
) -> None:
    """Regression: fixing the TradingView collision must not touch a real
    global-index question.
    """
    await _seed_capability_and_jurisdiction(db_session)
    answer = await assemble_research_answer(
        db_session, query_text="What is the S&P 500 level today?",
        principal_id=None, account_id=None,
    )
    assert "global market indices" in answer.text


async def test_tradingview_without_equity_request_falls_through_to_default(
    db_session: AsyncSession,
) -> None:
    """A lone TradingView mention names no instrument and no real category
    - it must not match global-index (the fixed collision) and must not
    match deep-equity either, so it reaches the fully generic catch-all.
    """
    await _seed_capability_and_jurisdiction(db_session)
    answer = await assemble_research_answer(
        db_session, query_text="Show me a TradingView chart",
        principal_id=None, account_id=None,
    )
    assert "global market indices" not in answer.text
    assert "equity fundamentals" not in answer.text


async def test_mixed_instrument_and_chart_request_resolves_real_equity(
    db_session: AsyncSession,
) -> None:
    """"TradingView chart" for a REALLY onboarded equity must still resolve
    to the real price answer - _equity_price_reply is checked well before
    the global-index/deep-equity/cashtag branches in _dispatch_answer, so
    this already worked before the fix; this proves the fix didn't change it.
    """
    await _seed_capability_and_jurisdiction(db_session)
    await _seed_rights_profile(db_session, code="twelve-data.equity", actions=["display"])
    instrument = await _seed_equity(db_session, issuer_name="Apple Inc.", symbol="AAPL")
    await _seed_equity_fact(db_session, instrument_id=instrument.id, close_price="235.50")

    answer = await assemble_research_answer(
        db_session, query_text="Show me a TradingView chart for AAPL",
        principal_id=None, account_id=None,
    )

    assert answer.facts is not None
    assert dict(answer.facts.rows)["Close price"] == "235.50 USD"


async def test_bare_cashtag_meli_names_the_ticker_and_lists_covered_equities(
    db_session: AsyncSession,
) -> None:
    """The exact E2 reproduction query. MELI is not onboarded, and the
    reply must name the ticker it saw and what IS covered - never guess at
    MercadoLibre's identity or fuzzy-match it to an onboarded equity.
    """
    await _seed_capability_and_jurisdiction(db_session)
    await _seed_rights_profile(db_session, code="twelve-data.equity", actions=["display"])
    instrument = await _seed_equity(db_session, issuer_name="Apple Inc.", symbol="AAPL")
    await _seed_equity_fact(db_session, instrument_id=instrument.id)

    answer = await assemble_research_answer(
        db_session, query_text="$MELI", principal_id=None, account_id=None,
    )

    assert "$MELI" in answer.text
    assert "Apple" in answer.text
    assert answer.facts is None
    assert answer.evidence_bundle_id is None


async def test_bare_upper_case_ticker_in_a_price_question_is_named(
    db_session: AsyncSession,
) -> None:
    """Live 2026-12-17: "What is the MELI share price?" got the generic
    reply, while "$MELI" was named."""
    await _seed_capability_and_jurisdiction(db_session)
    await _seed_rights_profile(db_session, code="twelve-data.equity", actions=["display"])
    instrument = await _seed_equity(db_session, issuer_name="Apple Inc.", symbol="AAPL")
    await _seed_equity_fact(db_session, instrument_id=instrument.id)

    answer = await assemble_research_answer(
        db_session, query_text="What is the MELI share price?",
        principal_id=None, account_id=None,
    )

    assert "$MELI" in answer.text
    assert "Apple" in answer.text
    assert answer.facts is None


async def test_alphabet_names_both_share_classes(db_session: AsyncSession) -> None:
    """Live 2026-12-17: "Alphabet share price" named only GOOGL."""
    await _seed_capability_and_jurisdiction(db_session)

    answer = await assemble_research_answer(
        db_session, query_text="What is the Alphabet share price?",
        principal_id=None, account_id=None,
    )

    assert "Alphabet has two listed share classes, $GOOGL and $GOOG" in answer.text
    assert "Neither $GOOGL nor $GOOG" in answer.text
    assert answer.facts is None


async def test_unsupported_ticker_is_distinguished_from_no_instrument(
    db_session: AsyncSession,
) -> None:
    """A different unsupported ticker from the MELI case, proving this is a
    general mechanism, not a MELI-specific special case - and proving a
    query with NO ticker at all still gets the fully generic reply, not
    the ticker-specific one.
    """
    await _seed_capability_and_jurisdiction(db_session)
    answer_with_ticker = await assemble_research_answer(
        db_session, query_text="what about $KO today", principal_id=None, account_id=None,
    )
    assert "$KO" in answer_with_ticker.text

    answer_without_ticker = await assemble_research_answer(
        db_session, query_text="what's the capital of France?",
        principal_id=None, account_id=None,
    )
    assert "$KO" not in answer_without_ticker.text
    assert "names a specific instrument" not in answer_without_ticker.text


async def test_ambiguous_ticker_never_guesses_a_wrong_instrument(
    db_session: AsyncSession,
) -> None:
    """Two onboarded equities sharing one ticker, neither with real price
    data to break the tie (the real-world dual-listing scenario
    _match_equity_instrument's own docstring describes). This must never
    silently resolve to either one - the honest outcome is the same
    unsupported-ticker reply, never a guess (DATA-002).
    """
    await _seed_capability_and_jurisdiction(db_session)
    await _seed_rights_profile(db_session, code="twelve-data.equity", actions=["display"])
    await _seed_equity(db_session, issuer_name="Ambiguous Corp One", symbol="XYZ", exchange="LSE")
    await _seed_equity(
        db_session, issuer_name="Ambiguous Corp Two", symbol="XYZ", exchange="NASDAQ"
    )

    answer = await assemble_research_answer(
        db_session, query_text="$XYZ price", principal_id=None, account_id=None,
    )

    assert "$XYZ" in answer.text
    assert answer.facts is None
    assert "Ambiguous Corp" not in answer.text


async def _seed_macro_fact(
    session: AsyncSession, *, metric_id: str, series_code: str, period: str = "2023",
    value: str = "3340032380668.04", knowledge_time: dt.datetime | None = None,
) -> None:
    subject_id = macro_series_subject_id("WB", "WDI", series_code)
    period_start = dt.datetime(int(period), 1, 1, tzinfo=dt.UTC)
    period_end = dt.datetime(int(period) + 1, 1, 1, tzinfo=dt.UTC)
    session.add(
        AcceptedFact(
            subject_type="MACRO_SERIES", subject_id=subject_id, metric_id=metric_id,
            valid_range=Range(lower=period_start, upper=period_end, bounds="[)"),
            knowledge_range=Range(
                lower=knowledge_time or dt.datetime.now(dt.UTC), upper=None, bounds="[)"
            ),
            value={
                "provider_code": "WB", "dataset_code": "WDI", "series_code": series_code,
                "period": period, "value": value,
            },
            status="ACTIVE",
        )
    )
    await session.flush()


async def test_macro_gdp_query_for_uk_returns_real_value(db_session: AsyncSession) -> None:
    await _seed_capability_and_jurisdiction(db_session)
    await _seed_rights_profile(db_session, code="dbnomics.macro", actions=["display"])
    await _seed_macro_fact(
        db_session, metric_id="MACRO_GDP", series_code="A-NY.GDP.MKTP.CD-GBR",
        period="2023", value="3340032380668.04",
    )

    answer = await assemble_research_answer(
        db_session, query_text="what is the UK's GDP", principal_id=None, account_id=None,
    )

    assert answer.allowed_output_type == AllowedOutputType.FACTUAL_EVIDENCE
    assert answer.facts is not None
    rows = dict(answer.facts.rows)
    assert rows["Country"] == "United Kingdom"
    assert rows["Period"] == "2023"
    assert rows["Value"] == "$3,340,032,380,668"
    assert answer.evidence_bundle_id is not None


async def test_macro_cpi_query_for_usa_returns_real_value(db_session: AsyncSession) -> None:
    await _seed_capability_and_jurisdiction(db_session)
    await _seed_rights_profile(db_session, code="dbnomics.macro", actions=["display"])
    await _seed_macro_fact(
        db_session, metric_id="MACRO_CPI", series_code="A-FP.CPI.TOTL.ZG-USA",
        period="2023", value="4.11633838374488",
    )

    answer = await assemble_research_answer(
        db_session, query_text="what's the inflation rate in america",
        principal_id=None, account_id=None,
    )

    assert answer.facts is not None
    rows = dict(answer.facts.rows)
    assert rows["Country"] == "United States"
    assert rows["Value"] == "4.12%"


async def test_latest_uk_inflation_is_the_ons_monthly_rate(db_session: AsyncSession) -> None:
    """Found live 2026-12-14: "latest UK inflation" gave the World Bank's
    2023 yearly figure. ONS's monthly rate is used first when it has data."""
    await _seed_capability_and_jurisdiction(db_session)
    await _seed_rights_profile(db_session, code="dbnomics.macro", actions=["display"])
    await _seed_macro_fact(
        db_session, metric_id="MACRO_CPI", series_code="A-FP.CPI.TOTL.ZG-GBR",
        period="2023", value="7.3",
    )
    db_session.add(
        AcceptedFact(
            subject_type="MACRO_SERIES",
            subject_id=macro_series_subject_id("ONS", "MM23", "D7G7.M"),
            metric_id="MACRO_CPI",
            valid_range=Range(
                lower=dt.datetime(2026, 10, 1, tzinfo=dt.UTC),
                upper=dt.datetime(2026, 11, 1, tzinfo=dt.UTC),
                bounds="[)",
            ),
            knowledge_range=Range(lower=dt.datetime.now(dt.UTC), upper=None, bounds="[)"),
            value={
                "provider_code": "ONS", "dataset_code": "MM23", "series_code": "D7G7.M",
                "period": "2026-10", "value": "3.6",
            },
            status="ACTIVE",
        )
    )
    await db_session.flush()

    answer = await assemble_research_answer(
        db_session, query_text="latest UK inflation", principal_id=None, account_id=None,
    )

    assert answer.facts is not None
    rows = dict(answer.facts.rows)
    assert rows["Period"] == "October 2026"
    assert rows["Value"] == "3.60%"
    assert "latest month published by the Office for National Statistics" in answer.text
    assert answer.citations[0].label.startswith("Office for National Statistics")
    # Composition keeps this wording (live 2026-12-17 it called the rate an index value).
    assert is_macro_answer(answer)


async def test_uk_inflation_falls_back_to_the_yearly_series_and_names_its_year(
    db_session: AsyncSession,
) -> None:
    await _seed_capability_and_jurisdiction(db_session)
    await _seed_rights_profile(db_session, code="dbnomics.macro", actions=["display"])
    await _seed_macro_fact(
        db_session, metric_id="MACRO_CPI", series_code="A-FP.CPI.TOTL.ZG-GBR",
        period="2023", value="7.3",
    )

    answer = await assemble_research_answer(
        db_session, query_text="latest UK inflation", principal_id=None, account_id=None,
    )

    assert answer.facts is not None
    assert dict(answer.facts.rows)["Period"] == "2023"
    assert "2023 is the newest year this yearly World Bank series has published" in answer.text
    assert is_macro_answer(answer)


async def test_macro_query_without_country_falls_through(db_session: AsyncSession) -> None:
    await _seed_capability_and_jurisdiction(db_session)
    await _seed_rights_profile(db_session, code="dbnomics.macro", actions=["display"])
    await _seed_macro_fact(
        db_session, metric_id="MACRO_GDP", series_code="A-NY.GDP.MKTP.CD-GBR",
    )

    answer = await assemble_research_answer(
        db_session, query_text="what is GDP", principal_id=None, account_id=None,
    )

    assert answer.facts is None
    assert answer.allowed_output_type == AllowedOutputType.NEUTRAL_EDUCATION


async def test_macro_query_without_display_rights_falls_back(db_session: AsyncSession) -> None:
    await _seed_capability_and_jurisdiction(db_session)
    await _seed_rights_profile(db_session, code="dbnomics.macro", actions=["retrieve"])
    await _seed_macro_fact(
        db_session, metric_id="MACRO_GDP", series_code="A-NY.GDP.MKTP.CD-GBR",
    )

    answer = await assemble_research_answer(
        db_session, query_text="what is the UK's GDP", principal_id=None, account_id=None,
    )

    assert answer.facts is None
    assert answer.evidence_bundle_id is None


async def test_macro_query_with_no_data_falls_back(db_session: AsyncSession) -> None:
    await _seed_capability_and_jurisdiction(db_session)
    await _seed_rights_profile(db_session, code="dbnomics.macro", actions=["display"])

    answer = await assemble_research_answer(
        db_session, query_text="what is the UK's GDP", principal_id=None, account_id=None,
    )

    assert answer.facts is None
    assert answer.evidence_bundle_id is None


async def test_advice_query_is_redirected(db_session: AsyncSession) -> None:
    await _seed_capability_and_jurisdiction(db_session)
    answer = await assemble_research_answer(
        db_session, query_text="should I buy this gilt?",
        principal_id=None, account_id=None,
    )
    assert answer.allowed_output_type == AllowedOutputType.NEUTRAL_EDUCATION
    assert "can't tell you whether to buy" in answer.text
    assert answer.evidence_bundle_id is None


async def test_accrued_query_returns_explanation(db_session: AsyncSession) -> None:
    await _seed_capability_and_jurisdiction(db_session)
    answer = await assemble_research_answer(
        db_session, query_text="what is accrued interest?",
        principal_id=None, account_id=None,
    )
    assert answer.allowed_output_type == AllowedOutputType.DOCUMENT_EXPLANATION
    assert "Accrued interest" in answer.text
    assert len(answer.citations) == 1
    assert answer.citations[0].pill == "SOURCE"
    # No real document acquired/parsed in this test's DB - the static
    # fallback citation, not a real evidence bundle.
    assert answer.evidence_bundle_id is None


async def test_accrued_query_with_real_document_cites_real_evidence(
    db_session: AsyncSession,
) -> None:
    await _seed_capability_and_jurisdiction(db_session)
    profile_id = await _seed_rights_profile(
        db_session, code="test.doc-display", actions=["display"]
    )
    document = await _seed_accrued_document_chunk(db_session, rights_profile_id=profile_id)

    answer = await assemble_research_answer(
        db_session, query_text="what is accrued interest?",
        principal_id=None, account_id=None,
    )

    assert answer.allowed_output_type == AllowedOutputType.DOCUMENT_EXPLANATION
    assert answer.evidence_bundle_id is not None
    assert len(answer.citations) == 1
    assert answer.citations[0].label == document.title
    assert answer.citations[0].meta == "Page 5"

    bundle = await db_session.get(EvidenceBundle, answer.evidence_bundle_id)
    assert bundle is not None


async def test_accrued_query_without_display_rights_falls_back_to_static(
    db_session: AsyncSession,
) -> None:
    await _seed_capability_and_jurisdiction(db_session)
    # Deliberately no "display" grant - rights denial, fail-closed.
    profile_id = await _seed_rights_profile(
        db_session, code="test.doc-no-display", actions=["store"]
    )
    await _seed_accrued_document_chunk(db_session, rights_profile_id=profile_id)

    answer = await assemble_research_answer(
        db_session, query_text="what is accrued interest?",
        principal_id=None, account_id=None,
    )

    assert answer.evidence_bundle_id is None
    assert answer.citations[0].label == "UK DMO — Gilt Formulae and Examples, 4th ed. Section Three"


async def test_catch_all_query_finds_real_document_evidence_via_lexical_fallback(
    db_session: AsyncSession,
) -> None:
    """No http client passed (http=None, the default) - the catch-all
    branch must still work via lexical-only search, never require Gemini.
    """
    await _seed_capability_and_jurisdiction(db_session)
    profile_id = await _seed_rights_profile(
        db_session, code="test.doc-display-2", actions=["display"]
    )
    document = await _seed_accrued_document_chunk(
        db_session, rights_profile_id=profile_id,
        text_content="The quasi-coupon schedule for a conventional gilt is built by "
        "counting back in exact half-year steps from the redemption date.",
    )

    answer = await assemble_research_answer(
        db_session, query_text="how is the quasi-coupon schedule built?",
        principal_id=None, account_id=None,
    )

    assert answer.allowed_output_type == AllowedOutputType.DOCUMENT_EXPLANATION
    assert answer.evidence_bundle_id is not None
    assert answer.citations[0].label == document.title


async def test_catch_all_query_with_no_document_match_falls_back_to_default(
    db_session: AsyncSession,
) -> None:
    await _seed_capability_and_jurisdiction(db_session)

    answer = await assemble_research_answer(
        db_session, query_text="what's the weather like in London?",
        principal_id=None, account_id=None,
    )

    assert answer.evidence_bundle_id is None
    assert answer.allowed_output_type == AllowedOutputType.NEUTRAL_EDUCATION


async def test_catch_all_query_degrades_to_lexical_when_gemini_call_fails(
    db_session: AsyncSession,
) -> None:
    """A broken/erroring Gemini call must never fail the whole request -
    it degrades to lexical search, same as if no http client were passed
    at all (GeminiEmbeddingError is caught, not propagated).

    Forces gemini_api_key to a fake truthy value via a patched Settings so
    the semantic attempt is always exercised regardless of whether the
    real environment happens to have GEMINI_API_KEY configured - this
    test's whole point is the failure-handling path, not the real key.
    """
    await _seed_capability_and_jurisdiction(db_session)
    profile_id = await _seed_rights_profile(
        db_session, code="test.doc-display-3", actions=["display"]
    )
    document = await _seed_accrued_document_chunk(
        db_session, rights_profile_id=profile_id,
        text_content="Long first dividend periods require a separate quasi-coupon "
        "schedule anchored to the irregular first coupon date.",
    )

    async def _broken_gemini(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="internal error")

    fake_settings = get_settings().model_copy(
        update={"gemini_api_key": SecretStr("fake-test-key")}
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(_broken_gemini)) as http:
        with patch("app.modules.evidence.service.get_settings", return_value=fake_settings):
            answer = await assemble_research_answer(
                db_session, query_text="what is a long first dividend schedule?",
                principal_id=None, account_id=None, http=http,
            )

    assert answer.evidence_bundle_id is not None
    assert answer.citations[0].label == document.title


async def test_typo_glit_routes_to_gilt_facts_not_document_search(
    db_session: AsyncSession,
) -> None:
    # Real bug found live: "glit" (a real typo for "gilt": "todays uk glit
    # closing prices") didn't match _GILT_PATTERN, so a genuine live-price
    # question fell through to the document-search catch-all instead of
    # _gilt_facts_reply - landing on an unrelated DMO worked-example table
    # instead of real data, a materially wrong answer, not just a miss.
    await _seed_capability_and_jurisdiction(db_session)
    instrument = await _seed_gilt(db_session)
    await _seed_reference_fact(db_session, instrument.id)
    await _seed_rights_profile(db_session, code="uk-dmo.gilts", actions=["display"])

    answer = await assemble_research_answer(
        db_session, query_text="todays uk glit closing prices",
        principal_id=None, account_id=None,
    )

    assert answer.facts is not None
    assert dict(answer.facts.rows)["ISIN"] == SEED_GILT_ISIN


async def test_catch_all_query_with_a_dense_numeric_chunk_is_not_dumped_raw(
    db_session: AsyncSession,
) -> None:
    # Real bug found live: a genuine, honestly-cited excerpt match (a DMO
    # worked-example table - dates/decimals packed one row per line) got
    # dumped verbatim into the chat reply. Real source, real citation, but
    # unreadable and unprofessional - the fix points at the citation
    # instead of inlining dense tabular text.
    await _seed_capability_and_jurisdiction(db_session)
    profile_id = await _seed_rights_profile(
        db_session, code="test.doc-display-table", actions=["display"]
    )
    dense_text = (
        "Scenario 1 2 3 4\nYield 0.04445 0.04445 0.04445 0.04445\n"
        "Settlement date 24-May-99 26-May-99 27-May-99 07-Jun-99\n"
        "Dirty Price 145.012268 145.047301 141.070132 141.257676"
    )
    document = await _seed_accrued_document_chunk(
        db_session, rights_profile_id=profile_id, text_content=dense_text,
    )

    answer = await assemble_research_answer(
        db_session, query_text="what is the settlement date scenario",
        principal_id=None, account_id=None,
    )

    assert answer.evidence_bundle_id is not None
    assert answer.citations[0].label == document.title
    assert dense_text not in answer.text
    assert "not something I can read out cleanly" in answer.text


async def test_catch_all_query_reducing_to_one_common_word_does_not_false_positive(
    db_session: AsyncSession,
) -> None:
    # Real bug found live: "what's your name" reduces (after English
    # stopword removal) to just "name", which then confidently matched a
    # document chunk containing an unrelated form field ("Name of firm:
    # ___") instead of admitting no real match exists. The lexical
    # fallback's own relevance floor (added to fix this) must now filter
    # it out, same as the semantic path's distance cutoff already does.
    await _seed_capability_and_jurisdiction(db_session)
    profile_id = await _seed_rights_profile(
        db_session, code="test.doc-display-form", actions=["display"]
    )
    await _seed_accrued_document_chunk(
        db_session, rights_profile_id=profile_id,
        text_content="Name of firm: ___________ Address: ___________ Date of application: ___",
    )

    answer = await assemble_research_answer(
        db_session, query_text="what's your name", principal_id=None, account_id=None,
    )

    assert answer.evidence_bundle_id is None
    assert answer.allowed_output_type == AllowedOutputType.NEUTRAL_EDUCATION


async def test_default_query_has_no_facts(db_session: AsyncSession) -> None:
    await _seed_capability_and_jurisdiction(db_session)
    answer = await assemble_research_answer(
        db_session, query_text="what's the capital of France?",
        principal_id=None, account_id=None,
    )
    assert answer.allowed_output_type == AllowedOutputType.NEUTRAL_EDUCATION
    assert answer.facts is None
    assert answer.evidence_bundle_id is None


async def test_default_reply_capability_text_is_not_stale(db_session: AsyncSession) -> None:
    # Real gap found live 2026-09-25: this text still said "only ... one
    # seeded instrument" long after 70 gilts, real Tradeweb prices, FX,
    # equity and macro data all shipped - a genuinely misleading "sorry,
    # no data" message.
    await _seed_capability_and_jurisdiction(db_session)
    answer = await assemble_research_answer(
        db_session, query_text="what's the capital of France?",
        principal_id=None, account_id=None,
    )
    assert "one seeded instrument" not in answer.text
    assert "exchange rate" in answer.text.lower()
    assert "equity" in answer.text.lower()
    assert "macroeconomic" in answer.text.lower()


async def test_market_maker_question_reaches_document_search_not_instrument_facts(
    db_session: AsyncSession,
) -> None:
    """Found live 2026-09-23: "Gilt-Edged Market Maker" contains the
    substring "gilt", so without _MARKET_STRUCTURE_PATTERN being checked
    first, this silently misrouted to the single-instrument facts branch
    and never reached the document corpus that actually answers it (the
    GEMM Guidebook, added the same day).
    """
    await _seed_capability_and_jurisdiction(db_session)
    profile_id = await _seed_rights_profile(
        db_session, code="test.doc-display-gemm", actions=["display"]
    )
    document = await _seed_accrued_document_chunk(
        db_session, rights_profile_id=profile_id,
        text_content="GEMM Criteria, Obligations and Privileges: GEMMs are committed to make "
        "continuous bid and offer prices to their clients in all gilts in which they are "
        "recognised as a market maker.",
    )

    # No hyphenated "gilt-edged" here - plainto_tsquery tokenizes it into
    # two lexemes ("gilt", "edged"), and the seeded chunk above doesn't
    # contain "edged", so an AND-match would fail for a reason unrelated
    # to what this test actually verifies (routing, not lexical parsing
    # of compound words).
    answer = await assemble_research_answer(
        db_session, query_text="obligations of a gilt market maker",
        principal_id=None, account_id=None,
    )

    assert answer.allowed_output_type == AllowedOutputType.DOCUMENT_EXPLANATION
    assert answer.citations and answer.citations[0].label == document.title
    # The instrument-facts branch never even considered - no seed gilt
    # was registered in this test's DB at all, so a misroute there would
    # have surfaced as the "no data" default, not a document citation.


async def test_dmo_question_reaches_the_guidebook_not_a_no_data_reply(
    db_session: AsyncSession,
) -> None:
    """Found live 2026-10-15 (100-query sweep): "what is the DMO?" reduces
    through plainto_tsquery to just 'dmo', a token so common in the corpus
    that every match ranks below _MIN_LEXICAL_MATCH_RANK - so the honest
    "we don't cover this" reply came back about a topic the Guidebook is
    literally "a guide to the roles of the DMO and Primary Dealers" for.
    The market-structure branch now re-anchors on the Guidebook's own
    section heading when the caller's own words find nothing.

    The seeded chunk deliberately never says "DMO", so the raw query cannot
    match it - this only passes through the anchor path.
    """
    await _seed_capability_and_jurisdiction(db_session)
    profile_id = await _seed_rights_profile(
        db_session, code="test.doc-display-dmo", actions=["display"]
    )
    document = await _seed_accrued_document_chunk(
        db_session, rights_profile_id=profile_id,
        text_content="1. Gilt-edged Market Makers 1.1 Introduction This Guidebook sets out "
        "the relationship with, and expectations of, the primary dealer firms, the GEMMs.",
    )

    answer = await assemble_research_answer(
        db_session, query_text="what is the DMO?", principal_id=None, account_id=None,
    )

    assert answer.allowed_output_type == AllowedOutputType.DOCUMENT_EXPLANATION
    assert answer.citations and answer.citations[0].label == document.title
    assert "DMO" in answer.text  # the caller's own wording is what is echoed


async def test_gilt_query_returns_real_facts_and_model_price(db_session: AsyncSession) -> None:
    await _seed_capability_and_jurisdiction(db_session)
    instrument = await _seed_gilt(db_session)
    await _seed_reference_fact(db_session, instrument.id)
    await _seed_model_implied_price(db_session, instrument.id)
    await _seed_rights_profile(db_session, code="uk-dmo.gilts", actions=["display"])
    await _seed_rights_profile(db_session, code="boe.yield-curve", actions=["display"])

    answer = await assemble_research_answer(
        db_session, query_text="tell me about the 2036 gilt",
        principal_id=None, account_id=None,
    )

    assert answer.allowed_output_type == AllowedOutputType.FACTUAL_EVIDENCE
    assert answer.facts is not None
    rows = dict(answer.facts.rows)
    assert rows["ISIN"] == SEED_GILT_ISIN
    assert "Model-implied clean price (estimate)" in rows
    assert rows["Model-implied clean price (estimate)"] == "92.36"

    labels = [c.label for c in answer.citations]
    assert any("Talvrin model estimate" in label for label in labels), (
        "the model-implied price must be labeled as an estimate, never as a market quote"
    )

    assert answer.evidence_bundle_id is not None
    bundle = await db_session.get(EvidenceBundle, answer.evidence_bundle_id)
    assert bundle is not None
    assert bundle.status == "ASSEMBLING"  # not READY until the caller links a message


async def test_gilt_query_returns_real_market_price(db_session: AsyncSession) -> None:
    # A genuine Tradeweb quote is a distinct fact from the model-implied
    # estimate above - must appear as its own row, labeled as a real
    # quote (never conflated with the "not a market quote" model row).
    await _seed_capability_and_jurisdiction(db_session)
    instrument = await _seed_gilt(db_session)
    await _seed_reference_fact(db_session, instrument.id)
    await _seed_market_close_price(db_session, instrument.id)
    await _seed_rights_profile(db_session, code="uk-dmo.gilts", actions=["display"])
    await _seed_rights_profile(db_session, code="tradeweb.gilt-prices", actions=["display"])

    answer = await assemble_research_answer(
        db_session, query_text="tell me about the 2036 gilt",
        principal_id=None, account_id=None,
    )

    assert answer.facts is not None
    rows = dict(answer.facts.rows)
    assert rows["Market close price (Tradeweb — real quote)"] == "93.41"

    market_citation = next(c for c in answer.citations if "Tradeweb" in c.label)
    assert market_citation.meta is not None
    assert "real market quote" in market_citation.meta
    assert market_citation.pill == "CURRENT"


async def test_gilt_query_without_tradeweb_rights_omits_market_price(
    db_session: AsyncSession,
) -> None:
    await _seed_capability_and_jurisdiction(db_session)
    instrument = await _seed_gilt(db_session)
    await _seed_reference_fact(db_session, instrument.id)
    await _seed_market_close_price(db_session, instrument.id)
    await _seed_rights_profile(db_session, code="uk-dmo.gilts", actions=["display"])
    # deliberately no tradeweb.gilt-prices rights profile seeded

    answer = await assemble_research_answer(
        db_session, query_text="tell me about the 2036 gilt",
        principal_id=None, account_id=None,
    )

    assert answer.facts is not None
    assert "Market close price (Tradeweb — real quote)" not in dict(answer.facts.rows)


async def test_gilt_query_pill_reflects_real_fact_age_not_hardcoded_current(
    db_session: AsyncSession,
) -> None:
    # Before compute_freshness existed, every citation's pill was hardcoded
    # to "CURRENT" regardless of how old the underlying accepted_fact
    # actually was - a fail-loud (D-15) violation. A reference-terms fact
    # 60 days old is beyond GILT_REFERENCE_TERMS_FRESHNESS's 30-day SLO but
    # within its 90-day delay tolerance, so it must show DELAYED, not
    # CURRENT.
    await _seed_capability_and_jurisdiction(db_session)
    instrument = await _seed_gilt(db_session)
    await _seed_reference_fact(
        db_session, instrument.id,
        knowledge_time=dt.datetime.now(dt.UTC) - dt.timedelta(days=60),
    )
    await _seed_rights_profile(db_session, code="uk-dmo.gilts", actions=["display"])

    answer = await assemble_research_answer(
        db_session, query_text="tell me about the 2036 gilt",
        principal_id=None, account_id=None,
    )

    dmo_citation = next(c for c in answer.citations if "UK DMO" in c.label)
    assert dmo_citation.pill == "DELAYED"


async def test_gilt_query_about_a_different_gilt_does_not_show_the_wrong_one(
    db_session: AsyncSession,
) -> None:
    # Only the seed gilt is registered in this test's DB, but the query
    # pattern matches ANY "gilt" mention - a query about a maturity year
    # nothing matches must NOT silently show this instrument's facts.
    await _seed_capability_and_jurisdiction(db_session)
    instrument = await _seed_gilt(db_session)
    await _seed_reference_fact(db_session, instrument.id)
    await _seed_rights_profile(db_session, code="uk-dmo.gilts", actions=["display"])

    answer = await assemble_research_answer(
        db_session, query_text="tell me about the 2065 gilt",
        principal_id=None, account_id=None,
    )

    assert answer.facts is None, "must never show the 2036 gilt's facts for a 2065 question"
    assert answer.evidence_bundle_id is None
    assert "2065" in answer.text


async def test_gilt_query_resolves_a_different_gilt_by_year(db_session: AsyncSession) -> None:
    # scripts.onboard_all_gilts widened real coverage beyond the single
    # seed instrument - a year matching a DIFFERENT onboarded gilt must
    # actually return THAT gilt's facts, not just correctly refuse.
    await _seed_capability_and_jurisdiction(db_session)
    seed_instrument = await _seed_gilt(db_session)
    await _seed_reference_fact(db_session, seed_instrument.id)
    other = await _seed_another_gilt(
        db_session, isin="GB00BYYMZX75", name="2½% Treasury Gilt 2065",
        redemption_date="2065-07-22", coupon_rate="2.5",
    )
    await _seed_rights_profile(db_session, code="uk-dmo.gilts", actions=["display"])

    answer = await assemble_research_answer(
        db_session, query_text="what is the coupon rate of the 2065 gilt?",
        principal_id=None, account_id=None,
    )

    assert answer.facts is not None
    rows = dict(answer.facts.rows)
    assert rows["ISIN"] == "GB00BYYMZX75"
    assert rows["Coupon"] == "2.5% semi-annual"
    assert rows["Maturity"] == "2065-07-22"
    assert other.id != seed_instrument.id  # sanity: genuinely a different instrument


async def test_gilt_query_with_ambiguous_year_asks_which_one(db_session: AsyncSession) -> None:
    # Real UK gilts often share a maturity year (confirmed live: four
    # different gilts mature in 2029) - never guess one, ask.
    await _seed_capability_and_jurisdiction(db_session)
    seed_instrument = await _seed_gilt(db_session)
    await _seed_reference_fact(db_session, seed_instrument.id)
    await _seed_another_gilt(
        db_session, isin="GB00BWBR1N39", name="4 7/8% Treasury Gilt 2036",
        redemption_date="2036-07-31", coupon_rate="4.875",
    )
    await _seed_rights_profile(db_session, code="uk-dmo.gilts", actions=["display"])

    answer = await assemble_research_answer(
        db_session, query_text="coupon rate of the 2036 gilt",
        principal_id=None, account_id=None,
    )

    assert answer.facts is None
    assert answer.evidence_bundle_id is None
    assert answer.allowed_output_type == AllowedOutputType.NEUTRAL_EDUCATION
    assert "4¼% Treasury Stock 2036" in answer.text or "4 1/4% Treasury Stock 2036" in answer.text
    assert "4 7/8% Treasury Gilt 2036" in answer.text
    assert "which one" in answer.text.lower()


async def test_ambiguous_year_follow_up_naming_one_option_resolves_it(
    db_session: AsyncSession,
) -> None:
    # A real bug found via live testing: asking about "2027"/"2036" gets an
    # ambiguous-year list back, and replying with one of the EXACT options
    # just offered (its instrument_name, copied verbatim) must resolve to
    # that gilt, not repeat the same ambiguous list - "2036" is still
    # present in the follow-up, so only the year-based lookup ran before.
    await _seed_capability_and_jurisdiction(db_session)
    seed_instrument = await _seed_gilt(db_session)
    await _seed_reference_fact(db_session, seed_instrument.id)
    await _seed_another_gilt(
        db_session, isin="GB00BWBR1N39", name="4 7/8% Treasury Gilt 2036",
        redemption_date="2036-07-31", coupon_rate="4.875",
    )
    await _seed_rights_profile(db_session, code="uk-dmo.gilts", actions=["display"])

    answer = await assemble_research_answer(
        db_session, query_text="4 7/8% Treasury Gilt 2036",
        principal_id=None, account_id=None,
    )

    assert answer.facts is not None
    rows = dict(answer.facts.rows)
    assert rows["ISIN"] == "GB00BWBR1N39"
    assert rows["Coupon"] == "4.875% semi-annual"


async def test_ambiguous_year_follow_up_naming_an_isin_resolves_it(
    db_session: AsyncSession,
) -> None:
    # ISIN alone never carries a year token _mentioned_year can extract
    # (no word boundary inside a contiguous alphanumeric string), so this
    # only exercises the narrowing branch when the year is repeated too -
    # a natural follow-up like "the 2036 one, GB00BWBR1N39".
    await _seed_capability_and_jurisdiction(db_session)
    seed_instrument = await _seed_gilt(db_session)
    await _seed_reference_fact(db_session, seed_instrument.id)
    await _seed_another_gilt(
        db_session, isin="GB00BWBR1N39", name="4 7/8% Treasury Gilt 2036",
        redemption_date="2036-07-31", coupon_rate="4.875",
    )
    await _seed_rights_profile(db_session, code="uk-dmo.gilts", actions=["display"])

    answer = await assemble_research_answer(
        db_session, query_text="the 2036 one, GB00BWBR1N39",
        principal_id=None, account_id=None,
    )

    assert answer.facts is not None
    rows = dict(answer.facts.rows)
    assert rows["ISIN"] == "GB00BWBR1N39"


async def test_ambiguous_year_coupon_spellings_resolve_the_right_gilt(
    db_session: AsyncSession,
) -> None:
    # Found live 2026-10-15 (100-query sweep): "what is the redemption date of
    # the 4.25% Treasury Stock 2036?" names one gilt unambiguously, but
    # re-triggered the ambiguous two-gilt 2036 list - the narrowing is an
    # exact substring test against the canonical instrument_name, and the
    # decimal (and ASCII mixed-fraction) spellings of the same coupon don't
    # match the canonical vulgar-fraction form without normalisation.
    await _seed_capability_and_jurisdiction(db_session)
    seed_instrument = await _seed_gilt(db_session)
    await _seed_reference_fact(db_session, seed_instrument.id)
    await _seed_another_gilt(
        db_session, isin="GB00BWBR1N39", name="4 7/8% Treasury Gilt 2036",
        redemption_date="2036-07-31", coupon_rate="4.875",
    )
    await _seed_rights_profile(db_session, code="uk-dmo.gilts", actions=["display"])

    for query in (
        "what is the redemption date of the 4.25% Treasury Stock 2036?",
        "what is the redemption date of the 4 1/4% Treasury Stock 2036?",
        "what is the redemption date of the 4\u00bc% Treasury Stock 2036?",
    ):
        answer = await assemble_research_answer(
            db_session, query_text=query, principal_id=None, account_id=None,
        )
        assert answer.facts is not None, query
        assert dict(answer.facts.rows)["ISIN"] == SEED_GILT_ISIN, query


async def test_gilt_query_with_no_year_mentioned_shows_the_one_seeded_gilt(
    db_session: AsyncSession,
) -> None:
    # A generic gilt question (no specific year) is fine to answer with the
    # one gilt that exists - there's no ambiguity to guard against here.
    await _seed_capability_and_jurisdiction(db_session)
    instrument = await _seed_gilt(db_session)
    await _seed_reference_fact(db_session, instrument.id)
    await _seed_rights_profile(db_session, code="uk-dmo.gilts", actions=["display"])

    answer = await assemble_research_answer(
        db_session, query_text="what are the terms of the treasury gilt",
        principal_id=None, account_id=None,
    )

    assert answer.facts is not None


async def test_gilt_query_without_display_rights_falls_back(db_session: AsyncSession) -> None:
    await _seed_capability_and_jurisdiction(db_session)
    instrument = await _seed_gilt(db_session)
    await _seed_reference_fact(db_session, instrument.id)
    # No RightsGrant at all for "uk-dmo.gilts" -> fail-closed DENY on display.

    answer = await assemble_research_answer(
        db_session, query_text="tell me about the 2036 gilt",
        principal_id=None, account_id=None,
    )

    assert answer.facts is None
    assert answer.evidence_bundle_id is None


async def test_pdp_denies_when_capability_is_unregistered(db_session: AsyncSession) -> None:
    # Deliberately skip _seed_capability_and_jurisdiction - fail-closed DENY.
    answer = await assemble_research_answer(
        db_session, query_text="what's the capital of France?",
        principal_id=None, account_id=None,
    )
    assert "not currently permitted" in answer.text
    assert answer.evidence_bundle_id is None


_CURVE_FIXTURE = {"1": "4.0", "2": "4.2", "5": "4.5", "10": "5.2", "20": "5.5", "30": "5.6"}


async def test_yield_curve_query_returns_real_curve_points(db_session: AsyncSession) -> None:
    await _seed_capability_and_jurisdiction(db_session)
    await _seed_curve_points(db_session, _CURVE_FIXTURE)
    await _seed_rights_profile(db_session, code="boe.yield-curve", actions=["display"])

    answer = await assemble_research_answer(
        db_session, query_text="what's the current UK yield curve?",
        principal_id=None, account_id=None,
    )

    assert answer.allowed_output_type == AllowedOutputType.FACTUAL_EVIDENCE
    assert answer.facts is not None
    rows = dict(answer.facts.rows)
    assert rows == {
        "1Y": "4.0%", "2Y": "4.2%", "5Y": "4.5%",
        "10Y": "5.2%", "20Y": "5.5%", "30Y": "5.6%",
    }
    assert len(answer.citations) == 1
    assert answer.citations[0].label == "Bank of England — daily nominal gilt spot curve"
    assert answer.citations[0].pill == "CURRENT", "these are real published facts, not an estimate"
    assert answer.evidence_bundle_id is not None


async def test_yield_curve_query_pill_reflects_oldest_contributing_point(
    db_session: AsyncSession,
) -> None:
    # UK_GILT_NOMINAL_SPOT_CURVE_FRESHNESS: 1-day SLO, 7-day stale threshold.
    # 10 days old is beyond both, so the curve citation must say STALE, not
    # the old hardcoded "CURRENT".
    await _seed_capability_and_jurisdiction(db_session)
    await _seed_curve_points(
        db_session, _CURVE_FIXTURE,
        knowledge_time=dt.datetime.now(dt.UTC) - dt.timedelta(days=10),
    )
    await _seed_rights_profile(db_session, code="boe.yield-curve", actions=["display"])

    answer = await assemble_research_answer(
        db_session, query_text="what's the current UK yield curve?",
        principal_id=None, account_id=None,
    )

    assert answer.citations[0].pill == "STALE"
    # And says so where it's visible, not only in the collapsed pill.
    assert answer.note is not None
    assert "Not a current value" in answer.note


async def test_tenor_question_states_that_point_in_the_prose(db_session: AsyncSession) -> None:
    """2026-12-05 live report: "What is the current UK 10-year gilt yield?"
    got the whole curve, with prose that never stated the 10-year point."""
    await _seed_capability_and_jurisdiction(db_session)
    await _seed_curve_points(db_session, _CURVE_FIXTURE)
    await _seed_rights_profile(db_session, code="boe.yield-curve", actions=["display"])

    answer = await assemble_research_answer(
        db_session, query_text="What is the current UK 10-year gilt yield?",
        principal_id=None, account_id=None,
    )

    assert answer.facts is not None
    assert answer.facts.title == "UK nominal gilt spot curve (Bank of England)"
    assert dict(answer.facts.rows)["10Y"] == "5.2%"  # full curve still shown
    assert "10-year point" in answer.text
    assert "5.2% on 2026-09-14" in answer.text
    # Worded as what it is - the BoE's spot rate, not a specific gilt's yield.
    assert "spot" in answer.text
    assert "not any specific gilt's yield" in answer.text
    assert answer.note is None  # freshly seeded, so CURRENT


async def test_non_benchmark_tenor_question_adds_that_point_to_the_evidence(
    db_session: AsyncSession,
) -> None:
    await _seed_capability_and_jurisdiction(db_session)
    await _seed_curve_points(db_session, {**_CURVE_FIXTURE, "7": "4.9"})
    await _seed_rights_profile(db_session, code="boe.yield-curve", actions=["display"])

    answer = await assemble_research_answer(
        db_session, query_text="what is the 7 year gilt yield?",
        principal_id=None, account_id=None,
    )

    assert answer.facts is not None
    labels = [label for label, _ in answer.facts.rows]
    assert labels == ["1Y", "2Y", "5Y", "7Y", "10Y", "20Y", "30Y"]
    assert "4.9% on 2026-09-14" in answer.text


async def test_yield_curve_query_takes_priority_over_gilt_facts(db_session: AsyncSession) -> None:
    await _seed_capability_and_jurisdiction(db_session)
    instrument = await _seed_gilt(db_session)
    await _seed_reference_fact(db_session, instrument.id)
    await _seed_curve_points(db_session, _CURVE_FIXTURE)
    await _seed_rights_profile(db_session, code="uk-dmo.gilts", actions=["display"])
    await _seed_rights_profile(db_session, code="boe.yield-curve", actions=["display"])

    # Mentions both "gilt" and "yield curve" - the curve branch must win.
    answer = await assemble_research_answer(
        db_session, query_text="what's the yield curve for gilts?",
        principal_id=None, account_id=None,
    )

    assert answer.facts is not None
    assert answer.facts.title == "UK nominal gilt spot curve (Bank of England)"


async def test_yield_curve_query_without_display_rights_falls_back(
    db_session: AsyncSession,
) -> None:
    await _seed_capability_and_jurisdiction(db_session)
    await _seed_curve_points(db_session, _CURVE_FIXTURE)
    # No RightsGrant for "boe.yield-curve" -> fail-closed DENY on display.

    answer = await assemble_research_answer(
        db_session, query_text="what's the yield curve today?",
        principal_id=None, account_id=None,
    )

    assert answer.facts is None
    assert answer.evidence_bundle_id is None


async def test_yield_curve_query_with_no_curve_data_falls_back(db_session: AsyncSession) -> None:
    await _seed_capability_and_jurisdiction(db_session)
    await _seed_rights_profile(db_session, code="boe.yield-curve", actions=["display"])
    # No curve points seeded at all.

    answer = await assemble_research_answer(
        db_session, query_text="what's the yield curve today?",
        principal_id=None, account_id=None,
    )

    assert answer.facts is None
    assert answer.evidence_bundle_id is None


_TREASURY_CURVE_FIXTURE = {
    "BC_1MONTH": "4.09", "BC_3MONTH": "4.25", "BC_6MONTH": "4.35",
    "BC_1YEAR": "4.52", "BC_2YEAR": "4.81", "BC_5YEAR": "4.95",
    "BC_10YEAR": "5.13", "BC_20YEAR": "5.47", "BC_30YEAR": "5.42",
}


async def test_treasury_query_returns_real_curve_points(db_session: AsyncSession) -> None:
    await _seed_capability_and_jurisdiction(db_session)
    await _seed_treasury_curve_points(db_session, _TREASURY_CURVE_FIXTURE)
    await _seed_rights_profile(db_session, code="treasury.yield-curve", actions=["display"])

    answer = await assemble_research_answer(
        db_session, query_text="what is the 10 year treasury yield?",
        principal_id=None, account_id=None,
    )

    assert answer.allowed_output_type == AllowedOutputType.FACTUAL_EVIDENCE
    assert answer.facts is not None
    rows = dict(answer.facts.rows)
    assert rows == {
        "1 Month": "4.09%", "3 Month": "4.25%", "6 Month": "4.35%",
        "1 Year": "4.52%", "2 Year": "4.81%", "5 Year": "4.95%",
        "10 Year": "5.13%", "20 Year": "5.47%", "30 Year": "5.42%",
    }
    assert len(answer.citations) == 1
    assert (
        answer.citations[0].label
        == "U.S. Department of the Treasury — Daily Par Yield Curve Rates"
    )
    assert answer.citations[0].pill == "CURRENT", "these are real published facts, not an estimate"
    assert answer.evidence_bundle_id is not None
    # The question named a maturity, so the prose states that point.
    assert "10-year US Treasury par yield was 5.13%" in answer.text
    assert answer.note is None


async def test_treasury_query_does_not_misroute_to_fabrication_fallback(
    db_session: AsyncSession,
) -> None:
    """Regression guard for the 8 removed fabrication functions - a treasury
    query must reach the real curve reply (or the honest default fallback),
    never a hand-written answer with invented numbers.
    """
    await _seed_capability_and_jurisdiction(db_session)
    await _seed_treasury_curve_points(db_session, _TREASURY_CURVE_FIXTURE)
    await _seed_rights_profile(db_session, code="treasury.yield-curve", actions=["display"])

    answer = await assemble_research_answer(
        db_session, query_text="US Treasury yields outlook", principal_id=None, account_id=None,
    )

    assert answer.facts is not None
    assert answer.facts.title == "US Treasury par yield curve"


async def test_treasury_query_without_display_rights_falls_back(db_session: AsyncSession) -> None:
    await _seed_capability_and_jurisdiction(db_session)
    await _seed_treasury_curve_points(db_session, _TREASURY_CURVE_FIXTURE)
    # No RightsGrant for "treasury.yield-curve" -> fail-closed DENY on display.

    answer = await assemble_research_answer(
        db_session, query_text="what is the us treasury yield?",
        principal_id=None, account_id=None,
    )

    assert answer.facts is None
    assert answer.evidence_bundle_id is None


async def test_treasury_query_with_no_curve_data_falls_back(db_session: AsyncSession) -> None:
    await _seed_capability_and_jurisdiction(db_session)
    await _seed_rights_profile(db_session, code="treasury.yield-curve", actions=["display"])
    # No curve points seeded at all.

    answer = await assemble_research_answer(
        db_session, query_text="us treasury bond yield", principal_id=None, account_id=None,
    )

    assert answer.facts is None
    assert answer.evidence_bundle_id is None


async def _seed_corrected_uk_curve_point(
    session: AsyncSession,
    *,
    tenor: Decimal,
    valid_day: dt.date,
    ingested_at: dt.datetime,
    corrected_at: dt.datetime,
    original_rate: str,
    corrected_rate: str,
) -> None:
    valid_range: Range[dt.datetime] = Range(
        lower=dt.datetime.combine(valid_day, dt.time.min, tzinfo=dt.UTC),
        upper=dt.datetime.combine(valid_day, dt.time.min, tzinfo=dt.UTC) + dt.timedelta(days=1),
        bounds="[)",
    )
    subject_id = curve_point_subject_id(tenor)
    old_fact = AcceptedFact(
        subject_type=SUBJECT_TYPE_YIELD_CURVE_POINT, subject_id=subject_id,
        metric_id=METRIC_UK_GILT_NOMINAL_SPOT_CURVE, valid_range=valid_range,
        knowledge_range=Range(lower=ingested_at, upper=corrected_at, bounds="[)"),
        value={"tenor_years": str(tenor), "spot_rate_pct": original_rate}, status="SUPERSEDED",
    )
    session.add(old_fact)
    await session.flush()
    new_fact = AcceptedFact(
        subject_type=SUBJECT_TYPE_YIELD_CURVE_POINT, subject_id=subject_id,
        metric_id=METRIC_UK_GILT_NOMINAL_SPOT_CURVE, valid_range=valid_range,
        knowledge_range=Range(lower=corrected_at, upper=None, bounds="[)"),
        value={"tenor_years": str(tenor), "spot_rate_pct": corrected_rate}, status="ACTIVE",
    )
    session.add(new_fact)
    await session.flush()  # new_fact.id must exist before being assigned below
    old_fact.superseded_by_id = new_fact.id
    await session.flush()


async def test_historical_query_returns_pre_correction_value_not_todays_state(
    db_session: AsyncSession,
) -> None:
    """The acceptance test this whole feature exists to satisfy: asking
    about a historical date must return what Talvrin believed THEN, not
    today's since-revised state.
    """
    await _seed_capability_and_jurisdiction(db_session)
    await _seed_rights_profile(db_session, code="boe.yield-curve", actions=["display"])
    valid_day = dt.date(2026, 9, 10)
    await _seed_corrected_uk_curve_point(
        db_session, tenor=Decimal("10"), valid_day=valid_day,
        ingested_at=dt.datetime(2026, 9, 10, 16, 0, tzinfo=dt.UTC),
        corrected_at=dt.datetime(2026, 9, 15, 9, 0, tzinfo=dt.UTC),
        original_rate="5.100000", corrected_rate="5.250000",
    )

    answer = await assemble_research_answer(
        db_session,
        query_text="What did Talvrin know about the gilt yield curve on 10 September 2026?",
        principal_id=None, account_id=None,
    )

    assert answer.facts is not None
    rows = dict(answer.facts.rows)
    assert rows["10Y"] == "5.100000%", "must show the ORIGINAL value, not the later correction"
    assert answer.citations[0].pill == "SOURCE"
    assert answer.evidence_bundle_id is not None


async def test_historical_query_with_no_subject_returns_general_inventory(
    db_session: AsyncSession,
) -> None:
    await _seed_capability_and_jurisdiction(db_session)
    await _seed_rights_profile(db_session, code="boe.yield-curve", actions=["display"])
    await _seed_corrected_uk_curve_point(
        db_session, tenor=Decimal("10"), valid_day=dt.date(2026, 9, 10),
        ingested_at=dt.datetime(2026, 9, 10, 16, 0, tzinfo=dt.UTC),
        corrected_at=dt.datetime(2026, 9, 15, 9, 0, tzinfo=dt.UTC),
        original_rate="5.100000", corrected_rate="5.250000",
    )

    # Matches the acceptance test's own literal wording - no subject named.
    answer = await assemble_research_answer(
        db_session, query_text="What did Talvrin know on 10 September 2026?",
        principal_id=None, account_id=None,
    )

    assert answer.facts is not None
    assert answer.facts.title == "What Talvrin knew on 2026-09-10"
    rows = dict(answer.facts.rows)
    assert f"{SUBJECT_TYPE_YIELD_CURVE_POINT} / {METRIC_UK_GILT_NOMINAL_SPOT_CURVE}" in rows
    assert answer.evidence_bundle_id is not None


async def test_historical_query_future_date_with_no_data_falls_back(
    db_session: AsyncSession,
) -> None:
    await _seed_capability_and_jurisdiction(db_session)
    await _seed_rights_profile(db_session, code="boe.yield-curve", actions=["display"])
    # Nothing seeded at all for this date.

    answer = await assemble_research_answer(
        db_session, query_text="what did Talvrin know on 1 January 2030?",
        principal_id=None, account_id=None,
    )

    assert answer.facts is None
    assert answer.evidence_bundle_id is None


async def test_historical_query_does_not_misfire_on_an_unrelated_date_mention(
    db_session: AsyncSession,
) -> None:
    """A date mentioned in passing, with no historical-intent framing, must
    still reach the ordinary live gilt-yield-curve branch, not the
    historical one.
    """
    await _seed_capability_and_jurisdiction(db_session)
    await _seed_rights_profile(db_session, code="boe.yield-curve", actions=["display"])
    await _seed_curve_points(db_session, _CURVE_FIXTURE)

    answer = await assemble_research_answer(
        db_session,
        query_text="The budget was announced on 15 September 2026 - what's the yield curve?",
        principal_id=None, account_id=None,
    )

    assert answer.facts is not None
    assert answer.facts.title == "UK nominal gilt spot curve (Bank of England)"


async def test_help_query_lists_real_current_topics(db_session: AsyncSession) -> None:
    await _seed_capability_and_jurisdiction(db_session)

    answer = await assemble_research_answer(
        db_session, query_text="which topics do u answer",
        principal_id=None, account_id=None,
    )

    assert answer.allowed_output_type == AllowedOutputType.NEUTRAL_EDUCATION
    assert "gilt reference terms" in answer.text.lower()
    assert "spot curve" in answer.text.lower()
    assert "accrued" in answer.text.lower()
    assert "exchange rate" in answer.text.lower()
    assert "macroeconomic" in answer.text.lower()
    assert answer.facts is None
    assert answer.evidence_bundle_id is None


async def test_bare_greeting_gets_a_short_conversational_reply_not_the_cold_default(
    db_session: AsyncSession,
) -> None:
    """A real bug found via live UI testing: "hi" used to fall all the way
    through to the generic "no data" default, identical to a genuinely
    failed lookup - a poor first impression and not actually "no data",
    just no *query* to look anything up for. A second real complaint after
    that fix: routing "hi" to the full bulleted _CAPABILITY_SUMMARY (with
    its recommendation-disclaimer front-loaded) read as a scripted bot
    reply, not a chat - the greeting reply is now a short, plain sentence
    instead, and the full list stays reserved for an explicit "what can
    you do" (_help_reply, see test_help_query_lists_real_current_topics).
    """
    await _seed_capability_and_jurisdiction(db_session)

    for greeting in ("hi", "Hello!", "hey", "good morning", "hey there"):
        answer = await assemble_research_answer(
            db_session, query_text=greeting, principal_id=None, account_id=None,
        )
        assert answer.allowed_output_type == AllowedOutputType.NEUTRAL_EDUCATION
        assert not answer.text.startswith('You asked:'), greeting
        assert "-" not in answer.text, f"greeting reply must not be a bulleted list: {greeting}"
        assert len(answer.text) < 220, f"greeting reply must stay short: {greeting}"


async def test_closing_remark_gets_a_warm_reply_not_the_cold_default(
    db_session: AsyncSession,
) -> None:
    """"thank you" used to fall all the way through the document-search
    fallback (no chunk is actually about "thank you") to the same cold,
    generic "no data" default a genuinely failed lookup gets - technically
    correct, but an unfriendly answer to what's obviously a closing remark,
    not a data question.
    """
    await _seed_capability_and_jurisdiction(db_session)

    for closing in (
        "thanks", "thank you", "Thank you so much!", "cheers", "bye", "ok thanks",
        # multi-part closings (finding F1, 2026-10-15) - both of these
        # used to fall through to the cold generic reply
        "Thanks, that's all", "hello, thanks",
    ):
        answer = await assemble_research_answer(
            db_session, query_text=closing, principal_id=None, account_id=None,
        )
        assert answer.allowed_output_type == AllowedOutputType.NEUTRAL_EDUCATION
        assert "you're welcome" in answer.text.lower(), closing
        assert not answer.text.startswith('You asked:'), closing


async def test_closing_pattern_does_not_false_positive_on_real_questions(
    db_session: AsyncSession,
) -> None:
    """Whole-message match only - "thanks"/"bye" as real words inside an
    actual question must never be mis-routed to the closing branch.
    """
    await _seed_capability_and_jurisdiction(db_session)

    answer = await assemble_research_answer(
        db_session, query_text="thanks to the ex-dividend convention, what is accrued interest",
        principal_id=None, account_id=None,
    )
    assert "you're welcome" not in answer.text.lower()


async def test_greeting_pattern_does_not_false_positive_on_real_questions(
    db_session: AsyncSession,
) -> None:
    """Whole-message match only - "hi" as a real word inside an actual
    question must never be mis-routed to the greeting branch. No gilt
    data seeded here, so _gilt_facts_reply itself falls back to
    NEUTRAL_EDUCATION too - the distinguishing signal is *which* fallback
    text comes back: _gilt_facts_reply's own default("gilt reference
    facts") label, not the greeting/help branch's capability list.
    """
    await _seed_capability_and_jurisdiction(db_session)

    answer = await assemble_research_answer(
        db_session, query_text="hi there, what is the gilt price",
        principal_id=None, account_id=None,
    )
    assert "Right now I can answer" not in answer.text
    assert 'You asked: "gilt reference facts"' in answer.text


async def test_bare_isin_routes_to_that_gilts_facts(db_session: AsyncSession) -> None:
    """Found live 2026-10-15 (finding F2): "Tell me about GB0032452392"
    mentioned no keyword any intent branch recognised and fell to the
    document-search catch-all, despite the platform holding the very
    instrument that ISIN names. A bare ISIN now routes through exact
    alias resolution (DATA-002) to that gilt's own facts.
    """
    await _seed_capability_and_jurisdiction(db_session)
    instrument = await _seed_gilt(db_session)
    await _seed_reference_fact(db_session, instrument.id)
    await _seed_rights_profile(db_session, code="uk-dmo.gilts", actions=["display"])

    answer = await assemble_research_answer(
        db_session, query_text="Tell me about GB0032452392", principal_id=None, account_id=None,
    )

    assert answer.allowed_output_type == AllowedOutputType.FACTUAL_EVIDENCE
    assert answer.facts is not None
    rows = dict(answer.facts.rows)
    assert rows["ISIN"] == SEED_GILT_ISIN
    assert rows["Instrument"] == "4 1/4% Treasury Stock 2036"


async def test_isin_of_a_different_gilt_shows_that_gilt_not_the_seed(
    db_session: AsyncSession,
) -> None:
    """The F2 branch must resolve the named ISIN, never fall back to the
    seed gilt the no-year keyword path defaults to.
    """
    await _seed_capability_and_jurisdiction(db_session)
    seed = await _seed_gilt(db_session)
    await _seed_reference_fact(db_session, seed.id)
    other = await _seed_another_gilt(
        db_session, isin="GB00BM8Z2V59", name="4 7/8% Treasury Gilt 2055",
        redemption_date="2055-12-07", coupon_rate="4.875",
    )
    await _seed_rights_profile(db_session, code="uk-dmo.gilts", actions=["display"])

    answer = await assemble_research_answer(
        db_session, query_text="GB00BM8Z2V59 please", principal_id=None, account_id=None,
    )

    assert answer.facts is not None
    rows = dict(answer.facts.rows)
    assert rows["ISIN"] == "GB00BM8Z2V59"
    assert rows["Instrument"] == "4 7/8% Treasury Gilt 2055"
    assert other is not None


async def test_unknown_isin_gets_an_honest_unresolved_reply(db_session: AsyncSession) -> None:
    """The other half of F2: "what is the price of GB00BNNGP668?" was
    answered from an unrelated corpus excerpt ("I do not have sufficient
    evidence..."). An ISIN that is not in the reference data must get an
    honest "can't resolve it" - never a fuzzy guess, and never some other
    instrument's facts.
    """
    await _seed_capability_and_jurisdiction(db_session)
    await _seed_rights_profile(db_session, code="uk-dmo.gilts", actions=["display"])

    answer = await assemble_research_answer(
        db_session, query_text="what is the price of GB00BNNGP668?",
        principal_id=None, account_id=None,
    )

    assert answer.allowed_output_type == AllowedOutputType.NEUTRAL_EDUCATION
    assert answer.facts is None
    assert answer.evidence_bundle_id is None
    assert "GB00BNNGP668" in answer.text
    assert "reference data" in answer.text
    # the honest gap reply, not the cold generic capability list
    assert "doesn't yet have reconciled data" not in answer.text


async def test_gilt_explanation_question_reaches_the_document_corpus(
    db_session: AsyncSession,
) -> None:
    """Found live 2026-10-15 (finding F12): document questions containing
    "gilt" were captured by the instrument-facts branch, whose one-instrument
    data table is never an answer to "how"/"why". An explanation-framed
    question with no year, no ISIN and no data-request term now searches
    the document corpus first.
    """
    await _seed_capability_and_jurisdiction(db_session)
    profile_id = await _seed_rights_profile(
        db_session, code="test.doc-display-f12", actions=["display"]
    )
    document = await _seed_accrued_document_chunk(
        db_session, rights_profile_id=profile_id,
        text_content="Issue and redemption of gilts: the DMO issues gilts through "
        "competitive auction, with gilt-edged market makers bidding at every auction "
        "in the gilts they are committed to make markets in.",
    )
    # A gilt is seeded on purpose: the misroute this replaces answered with
    # its data table, so with the fix the document citation - not the
    # facts table - is the distinguishing signal.
    instrument = await _seed_gilt(db_session)
    await _seed_reference_fact(db_session, instrument.id)
    await _seed_rights_profile(db_session, code="uk-dmo.gilts", actions=["display"])

    answer = await assemble_research_answer(
        db_session, query_text="how are gilts issued?", principal_id=None, account_id=None,
    )

    assert answer.allowed_output_type == AllowedOutputType.DOCUMENT_EXPLANATION
    assert answer.citations and answer.citations[0].label == document.title


async def test_gilt_data_question_still_reaches_the_facts_branch(
    db_session: AsyncSession,
) -> None:
    """The F12 explanation-first path must not steal data questions that
    also open with "how"/"why" - a price question with a year in it is
    unambiguously the facts branch's.
    """
    await _seed_capability_and_jurisdiction(db_session)
    instrument = await _seed_gilt(db_session)
    await _seed_reference_fact(db_session, instrument.id)
    await _seed_rights_profile(db_session, code="uk-dmo.gilts", actions=["display"])

    answer = await assemble_research_answer(
        db_session, query_text="why is the price of the 2036 gilt what it is?",
        principal_id=None, account_id=None,
    )

    assert answer.allowed_output_type == AllowedOutputType.FACTUAL_EVIDENCE
    assert answer.facts is not None
    assert dict(answer.facts.rows)["ISIN"] == SEED_GILT_ISIN


async def test_change_query_for_uk_yield_curve_shows_material_move(
    db_session: AsyncSession,
) -> None:
    """The acceptance test for P4 (#3, "what changed in the market"): a
    before/after comparison with both states, supporting evidence, and a
    materiality verdict - no AI model call anywhere in this code path.
    """
    await _seed_capability_and_jurisdiction(db_session)
    await _seed_rights_profile(db_session, code="boe.yield-curve", actions=["display"])
    # 40bp move on the 10Y point - well past the 5bp materiality threshold.
    await _seed_corrected_uk_curve_point(
        db_session, tenor=Decimal("10"), valid_day=dt.date(2026, 9, 10),
        ingested_at=dt.datetime(2026, 9, 10, 16, 0, tzinfo=dt.UTC),
        corrected_at=dt.datetime(2026, 9, 15, 9, 0, tzinfo=dt.UTC),
        original_rate="5.000000", corrected_rate="5.400000",
    )

    answer = await assemble_research_answer(
        db_session, query_text="what changed in the UK gilt yield curve?",
        principal_id=None, account_id=None,
    )

    assert answer.facts is not None
    assert answer.facts.title == "UK nominal gilt spot curve — before vs after"
    rows = dict(answer.facts.rows)
    assert "MATERIAL" in rows["10Y"]
    assert "5.000000" in rows["10Y"]
    assert "5.400000" in rows["10Y"]
    assert "1 of 1" in answer.text
    assert answer.evidence_bundle_id is not None
    assert "no AI model is involved" in (answer.note or "")


async def test_change_query_for_treasury_curve_shows_material_move(
    db_session: AsyncSession,
) -> None:
    await _seed_capability_and_jurisdiction(db_session)
    await _seed_rights_profile(db_session, code="treasury.yield-curve", actions=["display"])

    valid_range: Range[dt.datetime] = Range(
        lower=dt.datetime(2026, 10, 21, tzinfo=dt.UTC),
        upper=dt.datetime(2026, 10, 22, tzinfo=dt.UTC), bounds="[)",
    )
    subject_id = treasury_curve_point_subject_id("BC_10YEAR")
    old_fact = AcceptedFact(
        subject_type=SUBJECT_TYPE_TREASURY_CURVE_POINT, subject_id=subject_id,
        metric_id=METRIC_US_TREASURY_PAR_YIELD_CURVE, valid_range=valid_range,
        knowledge_range=Range(
            lower=dt.datetime(2026, 10, 21, 9, 0, tzinfo=dt.UTC),
            upper=dt.datetime(2026, 10, 22, 9, 0, tzinfo=dt.UTC), bounds="[)",
        ),
        value={"tenor_field": "BC_10YEAR", "tenor_label": "10 Year", "par_yield_pct": "5.000"},
        status="SUPERSEDED",
    )
    db_session.add(old_fact)
    await db_session.flush()
    new_fact = AcceptedFact(
        subject_type=SUBJECT_TYPE_TREASURY_CURVE_POINT, subject_id=subject_id,
        metric_id=METRIC_US_TREASURY_PAR_YIELD_CURVE, valid_range=valid_range,
        knowledge_range=Range(
            lower=dt.datetime(2026, 10, 22, 9, 0, tzinfo=dt.UTC), upper=None, bounds="[)"
        ),
        value={"tenor_field": "BC_10YEAR", "tenor_label": "10 Year", "par_yield_pct": "5.300"},
        status="ACTIVE",
    )
    db_session.add(new_fact)
    await db_session.flush()
    old_fact.superseded_by_id = new_fact.id
    await db_session.flush()

    answer = await assemble_research_answer(
        db_session, query_text="what's changed in US treasury yields?",
        principal_id=None, account_id=None,
    )

    assert answer.facts is not None
    assert answer.facts.title == (
        "US Treasury par yield curve — before vs after"
    )
    rows = dict(answer.facts.rows)
    assert "MATERIAL" in rows["10 Year"]
    assert answer.evidence_bundle_id is not None


async def test_change_query_for_fx_shows_material_move(db_session: AsyncSession) -> None:
    await _seed_capability_and_jurisdiction(db_session)
    await _seed_rights_profile(db_session, code="frankfurter.fx", actions=["display"])

    subject_id = fx_pair_subject_id("GBP", "USD")
    old_fact = AcceptedFact(
        subject_type="FX_PAIR", subject_id=subject_id, metric_id=METRIC_FX_SPOT_RATE,
        valid_range=_CURVE_DAY_RANGE,
        knowledge_range=Range(
            lower=dt.datetime(2026, 9, 10, tzinfo=dt.UTC),
            upper=dt.datetime(2026, 9, 11, tzinfo=dt.UTC), bounds="[)",
        ),
        value={"base_currency": "GBP", "quote_currency": "USD", "rate": "1.3000"},
        status="SUPERSEDED",
    )
    db_session.add(old_fact)
    await db_session.flush()
    new_fact = AcceptedFact(
        subject_type="FX_PAIR", subject_id=subject_id, metric_id=METRIC_FX_SPOT_RATE,
        valid_range=_CURVE_DAY_RANGE,
        knowledge_range=Range(
            lower=dt.datetime(2026, 9, 11, tzinfo=dt.UTC), upper=None, bounds="[)"
        ),
        value={"base_currency": "GBP", "quote_currency": "USD", "rate": "1.3200"},
        status="ACTIVE",
    )
    db_session.add(new_fact)
    await db_session.flush()
    old_fact.superseded_by_id = new_fact.id
    await db_session.flush()

    answer = await assemble_research_answer(
        db_session, query_text="any changes to the GBP USD exchange rate?",
        principal_id=None, account_id=None,
    )

    assert answer.facts is not None
    rows = dict(answer.facts.rows)
    assert rows["Material?"] == "Yes"
    assert rows["Before"] == "1.3000"
    assert rows["After"] == "1.3200"
    assert answer.evidence_bundle_id is not None


async def test_change_query_with_nothing_to_compare_falls_back_honestly(
    db_session: AsyncSession,
) -> None:
    await _seed_capability_and_jurisdiction(db_session)
    await _seed_rights_profile(db_session, code="boe.yield-curve", actions=["display"])
    # Only today's "live" curve is seeded (no predecessor at all).
    await _seed_curve_points(db_session, _CURVE_FIXTURE)

    answer = await assemble_research_answer(
        db_session, query_text="what changed in the yield curve?",
        principal_id=None, account_id=None,
    )

    assert answer.facts is None
    assert answer.evidence_bundle_id is None
    assert "No recorded change" in answer.text


async def _seed_approved_spec(session: AsyncSession, code: str) -> None:
    """Unlike _seed_model_implied_price's test-namespaced spec (that
    reply reads an already-computed CalculationResult directly, never
    checking spec status), the spread/holding-period-return replies
    compute on demand and check APPROVAL status first - so the test spec
    must use the exact real production code they look up by.
    """
    session.add(
        CalculationSpecification(code=code, version="1", status="APPROVED", description="test")
    )
    await session.flush()


async def _seed_treasury_curve_point_for_spread(
    session: AsyncSession, *, tenor_field: str, rate: str, valid_day: dt.date
) -> None:
    valid_range: Range[dt.datetime] = Range(
        lower=dt.datetime.combine(valid_day, dt.time.min, tzinfo=dt.UTC),
        upper=dt.datetime.combine(valid_day, dt.time.min, tzinfo=dt.UTC) + dt.timedelta(days=1),
        bounds="[)",
    )
    session.add(
        AcceptedFact(
            subject_type=SUBJECT_TYPE_TREASURY_CURVE_POINT,
            subject_id=treasury_curve_point_subject_id(tenor_field),
            metric_id=METRIC_US_TREASURY_PAR_YIELD_CURVE, valid_range=valid_range,
            knowledge_range=Range(lower=dt.datetime.now(dt.UTC), upper=None, bounds="[)"),
            value={"tenor_field": tenor_field, "tenor_label": "10 Year", "par_yield_pct": rate},
            status="ACTIVE",
        )
    )
    await session.flush()


async def _seed_uk_curve_point_for_spread(
    session: AsyncSession, *, tenor: Decimal, rate: str, valid_day: dt.date
) -> None:
    valid_range: Range[dt.datetime] = Range(
        lower=dt.datetime.combine(valid_day, dt.time.min, tzinfo=dt.UTC),
        upper=dt.datetime.combine(valid_day, dt.time.min, tzinfo=dt.UTC) + dt.timedelta(days=1),
        bounds="[)",
    )
    session.add(
        AcceptedFact(
            subject_type=SUBJECT_TYPE_YIELD_CURVE_POINT, subject_id=curve_point_subject_id(tenor),
            metric_id=METRIC_UK_GILT_NOMINAL_SPOT_CURVE, valid_range=valid_range,
            knowledge_range=Range(lower=dt.datetime.now(dt.UTC), upper=None, bounds="[)"),
            value={"tenor_years": str(tenor), "spot_rate_pct": rate}, status="ACTIVE",
        )
    )
    await session.flush()


async def test_spread_query_returns_computed_cross_market_spread(db_session: AsyncSession) -> None:
    await _seed_capability_and_jurisdiction(db_session)
    await _seed_approved_spec(db_session, "gilt_treasury_spread_v1")
    await _seed_uk_curve_point_for_spread(
        db_session, tenor=Decimal("10"), rate="5.3682", valid_day=dt.date(2026, 10, 21)
    )
    await _seed_treasury_curve_point_for_spread(
        db_session, tenor_field="BC_10YEAR", rate="5.1300", valid_day=dt.date(2026, 10, 21)
    )

    answer = await assemble_research_answer(
        db_session, query_text="what's the 10 year gilt vs treasury spread?",
        principal_id=None, account_id=None,
    )

    assert answer.facts is not None
    assert answer.facts.title == "10-year UK gilt vs US Treasury spread"
    rows = dict(answer.facts.rows)
    assert rows["Spread (basis points)"] == "+23.82"
    assert answer.evidence_bundle_id is not None
    assert "no AI model is involved" in (answer.note or "")


async def test_spread_query_with_no_data_falls_back_honestly(db_session: AsyncSession) -> None:
    await _seed_capability_and_jurisdiction(db_session)
    await _seed_approved_spec(db_session, "gilt_treasury_spread_v1")
    # No curve data seeded at all.

    answer = await assemble_research_answer(
        db_session, query_text="what's the us treasury spread?", principal_id=None, account_id=None,
    )

    assert answer.facts is None
    assert "can't compute" in answer.text


async def _seed_market_close_price_on(
    session: AsyncSession, *, instrument_id: uuid.UUID, trade_date: dt.date, dirty_price: str
) -> None:
    valid_range: Range[dt.datetime] = Range(
        lower=dt.datetime.combine(trade_date, dt.time.min, tzinfo=dt.UTC),
        upper=dt.datetime.combine(trade_date, dt.time.min, tzinfo=dt.UTC) + dt.timedelta(days=1),
        bounds="[)",
    )
    session.add(
        AcceptedFact(
            subject_type="INSTRUMENT", subject_id=instrument_id,
            metric_id=METRIC_GILT_MARKET_CLOSE_PRICE, valid_range=valid_range,
            knowledge_range=Range(lower=dt.datetime.now(dt.UTC), upper=None, bounds="[)"),
            value={
                "instrument_name": "4 1/4% Treasury Stock 2036", "instrument_type": "Conventional",
                "clean_price": str(Decimal(dirty_price) - Decimal("0.10")),
                "dirty_price": dirty_price, "yield_pct": "4.612", "mod_duration": "7.912",
                "accrued_interest": "0.10",
            },
            status="ACTIVE",
        )
    )
    await session.flush()


async def test_holding_period_return_query_returns_computed_return(
    db_session: AsyncSession,
) -> None:
    await _seed_capability_and_jurisdiction(db_session)
    await _seed_approved_spec(db_session, "gilt_holding_period_return_v1")
    instrument = await _seed_gilt(db_session)
    await _seed_reference_fact(db_session, instrument.id)
    await _seed_rights_profile(db_session, code="uk-dmo.gilts", actions=["display"])
    await _seed_market_close_price_on(
        db_session, instrument_id=instrument.id, trade_date=dt.date(2026, 1, 1),
        dirty_price="100.00",
    )
    await _seed_market_close_price_on(
        db_session, instrument_id=instrument.id, trade_date=dt.date(2026, 12, 31),
        dirty_price="101.50",
    )

    answer = await assemble_research_answer(
        db_session,
        query_text=(
            f"what was my return on {SEED_GILT_ISIN} from 1 January 2026 to 31 December 2026?"
        ),
        principal_id=None, account_id=None,
    )

    assert answer.facts is not None
    rows = dict(answer.facts.rows)
    assert rows["Holding-period return"] == "+5.75%"
    assert rows["Coupon payments received"] == "2"
    assert answer.evidence_bundle_id is not None


async def test_holding_period_return_query_with_no_market_price_falls_back_honestly(
    db_session: AsyncSession,
) -> None:
    await _seed_capability_and_jurisdiction(db_session)
    await _seed_approved_spec(db_session, "gilt_holding_period_return_v1")
    instrument = await _seed_gilt(db_session)
    await _seed_reference_fact(db_session, instrument.id)
    await _seed_rights_profile(db_session, code="uk-dmo.gilts", actions=["display"])
    # No market close price seeded at all.

    answer = await assemble_research_answer(
        db_session,
        query_text=(
            f"what was my return on {SEED_GILT_ISIN} from 1 January 2026 to 31 December 2026?"
        ),
        principal_id=None, account_id=None,
    )

    assert answer.facts is None
    assert "no real market close price" in answer.text


async def test_holding_period_return_query_without_isin_asks_for_one(
    db_session: AsyncSession,
) -> None:
    await _seed_capability_and_jurisdiction(db_session)

    answer = await assemble_research_answer(
        db_session, query_text="what was my return from 1 January 2026 to 31 December 2026?",
        principal_id=None, account_id=None,
    )

    assert answer.facts is None
    assert "ISIN" in answer.text


# ------------------------------------------------- curve on a past market date


async def _seed_newer_ten_year_point(session: AsyncSession) -> None:
    session.add(
        AcceptedFact(
            subject_type=SUBJECT_TYPE_YIELD_CURVE_POINT,
            subject_id=curve_point_subject_id(Decimal("10")),
            metric_id=METRIC_UK_GILT_NOMINAL_SPOT_CURVE,
            valid_range=Range(
                lower=dt.datetime(2026, 10, 1, tzinfo=dt.UTC),
                upper=dt.datetime(2026, 10, 2, tzinfo=dt.UTC),
                bounds="[)",
            ),
            knowledge_range=Range(lower=dt.datetime.now(dt.UTC), upper=None, bounds="[)"),
            value={"tenor_years": "10", "spot_rate_pct": "9.9"},
            status="ACTIVE",
        )
    )
    await session.flush()


async def test_curve_question_for_a_past_date_shows_that_days_curve(
    db_session: AsyncSession,
) -> None:
    """Found live 2026-12-08: "the yield curve on <past date>" was answered
    with the latest curve. A newer curve exists here, so only the requested
    day's values may appear."""
    await _seed_capability_and_jurisdiction(db_session)
    await _seed_curve_points(db_session, _CURVE_FIXTURE)
    await _seed_newer_ten_year_point(db_session)
    await _seed_rights_profile(db_session, code="boe.yield-curve", actions=["display"])

    answer = await assemble_research_answer(
        db_session, query_text="what was the 10 year gilt yield on 14 September 2026?",
        principal_id=None, account_id=None,
    )

    assert answer.facts is not None
    assert dict(answer.facts.rows)["10Y"] == "5.2%"
    assert "5.2%" in answer.text and "2026-09-14" in answer.text
    assert "9.9" not in answer.text
    assert answer.citations[0].pill == "SOURCE"


async def test_curve_question_for_a_weekend_uses_the_closest_earlier_day(
    db_session: AsyncSession,
) -> None:
    await _seed_capability_and_jurisdiction(db_session)
    await _seed_curve_points(db_session, _CURVE_FIXTURE)
    await _seed_rights_profile(db_session, code="boe.yield-curve", actions=["display"])

    answer = await assemble_research_answer(
        db_session, query_text="UK yield curve on 19 September 2026",
        principal_id=None, account_id=None,
    )

    assert answer.facts is not None
    assert "2026-09-14" in answer.text
    assert "Nothing was published for 2026-09-19" in answer.text


async def test_curve_question_before_stored_history_says_so(db_session: AsyncSession) -> None:
    await _seed_capability_and_jurisdiction(db_session)
    await _seed_curve_points(db_session, _CURVE_FIXTURE)
    await _seed_rights_profile(db_session, code="boe.yield-curve", actions=["display"])

    answer = await assemble_research_answer(
        db_session, query_text="UK yield curve as of 2 June 2025",
        principal_id=None, account_id=None,
    )

    assert answer.facts is None
    assert answer.evidence_bundle_id is None
    assert "2025-06-02" in answer.text
    assert "starts on 2026-09-14" in answer.text
