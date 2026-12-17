"""Item 1.6: duration/DV01 for bonds, end to end against real Postgres.

- gilt_model_risk_metrics_v1 persists a labelled MODEL ESTIMATE from the
  model-price result, and refuses under a DRAFT spec;
- treasury_risk_metrics_v1 persists yield/duration/DV01 from a FedInvest
  end-of-day price;
- chat answers a named US Treasury (CUSIP, or coupon + maturity year) with
  those figures, asks when the description fits more than one, and leaves
  curve questions to the curve answer;
- a gilt answer shows the model estimate, labelled, unless a market-price
  figure at least as recent exists.
"""

import datetime as dt
import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import Range
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.calculation.models import (
    BASIS_MODEL_IMPLIED,
    BASIS_OBSERVED_YIELD_DERIVED,
    CalculationInput,
    CalculationResult,
    CalculationSpecification,
)
from app.modules.calculation.pipeline.curve_pricing import METRIC_MODEL_IMPLIED_CLEAN_PRICE
from app.modules.calculation.pipeline.gilt_model_risk_metrics_pricing import (
    METRIC_GILT_MODEL_RISK_METRICS,
    GiltModelRiskMetricsComputed,
    GiltModelRiskMetricsSkipped,
    compute_and_persist_gilt_model_risk_metrics,
)
from app.modules.calculation.pipeline.gilt_risk_metrics_pricing import METRIC_GILT_RISK_METRICS
from app.modules.calculation.pipeline.treasury_risk_metrics_pricing import (
    TreasuryRiskMetricsComputed,
    compute_and_persist_treasury_risk_metrics,
)
from app.modules.evidence.service import assemble_research_answer, is_inventory_answer
from app.modules.market.models import AcceptedFact
from app.modules.market.pipeline.stages import METRIC_GILT_REFERENCE_TERMS
from app.modules.market.pipeline.treasury_price_ingest import METRIC_TREASURY_EOD_PRICE
from app.modules.market.pipeline.treasury_securities_ingest import (
    METRIC_TREASURY_SECURITY_REFERENCE_TERMS,
)
from app.modules.policy.models import ActivationRecord, CapabilityStatus
from app.modules.reference.models import Instrument, InstrumentAlias, Issuer
from app.modules.rights.models import RightsGrant, RightsProfile

_AS_OF = dt.date(2026, 12, 7)
_GILT_ISIN = "GB0032452392"
_OPEN: Range[dt.datetime] = Range(
    lower=dt.datetime(2020, 1, 1, tzinfo=dt.UTC), upper=None, bounds="[)"
)


def _day(d: dt.date) -> Range[dt.datetime]:
    start = dt.datetime.combine(d, dt.time.min, tzinfo=dt.UTC)
    return Range(lower=start, upper=start + dt.timedelta(days=1), bounds="[)")


def _known_now() -> Range[dt.datetime]:
    return Range(lower=dt.datetime.now(dt.UTC), upper=None, bounds="[)")


async def _spec(session: AsyncSession, code: str, status: str = "APPROVED") -> uuid.UUID:
    spec = CalculationSpecification(
        code=f"{code}.test.{uuid.uuid4().hex[:8]}", version="1", status=status, description="t"
    )
    session.add(spec)
    await session.flush()
    return spec.id


async def _instrument(
    session: AsyncSession, *, name: str, alias_type: str, alias: str
) -> uuid.UUID:
    issuer = Issuer(name=f"Issuer {uuid.uuid4().hex[:6]}", country_code="GB")
    session.add(issuer)
    await session.flush()
    instrument = Instrument(
        issuer_id=issuer.id, instrument_type="FI_SOVEREIGN", name=name, currency_code="GBP"
    )
    session.add(instrument)
    await session.flush()
    session.add(
        InstrumentAlias(instrument_id=instrument.id, alias_type=alias_type, alias_value=alias)
    )
    await session.flush()
    return instrument.id


async def _fact(
    session: AsyncSession,
    *,
    subject_id: uuid.UUID,
    metric_id: str,
    value: dict[str, Any],
    valid: Range[dt.datetime],
) -> AcceptedFact:
    fact = AcceptedFact(
        subject_type="INSTRUMENT",
        subject_id=subject_id,
        metric_id=metric_id,
        valid_range=valid,
        knowledge_range=_known_now(),
        value=value,
        status="ACTIVE",
    )
    session.add(fact)
    await session.flush()
    return fact


async def _allow(session: AsyncSession) -> None:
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
    for code in (
        "uk-dmo.gilts",
        "boe.yield-curve",
        "talvrin.gilt-risk-metrics",
        "tradeweb.gilt-prices",
        "treasurydirect.securities",
        "treasurydirect.fedinvest-prices",
    ):
        profile = RightsProfile(code=code, status="ACTIVE")
        session.add(profile)
        await session.flush()
        session.add(
            RightsGrant(rights_profile_id=profile.id, action="display", permission_state="ALLOW")
        )
    await session.flush()


# --- gilt model estimate ----------------------------------------------------


async def _gilt_with_model_price(session: AsyncSession, *, as_of: dt.date = _AS_OF) -> uuid.UUID:
    gilt = await _instrument(
        session, name="4 1/4% Treasury Stock 2036", alias_type="ISIN", alias=_GILT_ISIN
    )
    await _fact(
        session,
        subject_id=gilt,
        metric_id=METRIC_GILT_REFERENCE_TERMS,
        valid=_OPEN,
        value={
            "instrument_name": "4 1/4% Treasury Stock 2036",
            "gilt_type": "CONVENTIONAL",
            "coupon_rate": "4.25",
            "redemption_date": "2036-03-07",
            "first_issue_date": "2003-02-27",
            "dividend_dates": "07-Mar and 07-Sep",
        },
    )
    session.add(
        CalculationResult(
            calculation_specification_id=await _spec(session, "gilt_price_from_curve_v1"),
            subject_type="INSTRUMENT",
            subject_id=gilt,
            metric_id=METRIC_MODEL_IMPLIED_CLEAN_PRICE,
            as_of_date=as_of,
            basis=BASIS_MODEL_IMPLIED,
            value={"dirty_price": "95.0", "accrued_interest": "1.0", "clean_price": "94.0"},
            status="ACTIVE",
        )
    )
    await session.flush()
    return gilt


async def test_gilt_model_estimate_is_persisted_labelled_and_idempotent(
    db_session: AsyncSession,
) -> None:
    gilt = await _gilt_with_model_price(db_session)
    spec_id = await _spec(db_session, "gilt_model_risk_metrics_v1")

    first = await compute_and_persist_gilt_model_risk_metrics(
        db_session, instrument_id=gilt, as_of_date=_AS_OF, calculation_specification_id=spec_id
    )
    assert isinstance(first, GiltModelRiskMetricsComputed) and first.decision == "ACCEPTED"
    result = await db_session.get(CalculationResult, first.calculation_result_id)
    assert result is not None
    assert result.metric_id == METRIC_GILT_MODEL_RISK_METRICS
    assert result.basis == BASIS_MODEL_IMPLIED
    assert result.value["is_model_estimate"] is True
    assert "not a market price" in result.value["inputs"]["price_source"]
    outputs = result.value["outputs"]
    # A 2036 gilt priced below par: yield above its 4.25% coupon, duration
    # well inside its ~9 years to maturity.
    assert Decimal(outputs["yield_pct"]) > Decimal("4.25")
    assert Decimal("6") < Decimal(outputs["modified_duration"]) < Decimal("9")
    lineage = (
        (
            await db_session.execute(
                select(CalculationInput).where(CalculationInput.calculation_result_id == result.id)
            )
        )
        .scalars()
        .all()
    )
    assert [row.role for row in lineage] == ["REFERENCE_TERMS"]

    again = await compute_and_persist_gilt_model_risk_metrics(
        db_session, instrument_id=gilt, as_of_date=_AS_OF, calculation_specification_id=spec_id
    )
    assert isinstance(again, GiltModelRiskMetricsComputed) and again.decision == "NO_CHANGE"


async def test_gilt_model_estimate_refuses_a_draft_spec_and_a_missing_model_price(
    db_session: AsyncSession,
) -> None:
    gilt = await _gilt_with_model_price(db_session)
    draft = await _spec(db_session, "gilt_model_risk_metrics_v1", status="DRAFT")
    refused = await compute_and_persist_gilt_model_risk_metrics(
        db_session, instrument_id=gilt, as_of_date=_AS_OF, calculation_specification_id=draft
    )
    assert isinstance(refused, GiltModelRiskMetricsSkipped)
    assert "not APPROVED" in refused.reason

    approved = await _spec(db_session, "gilt_model_risk_metrics_v1")
    other_day = await compute_and_persist_gilt_model_risk_metrics(
        db_session,
        instrument_id=gilt,
        as_of_date=_AS_OF - dt.timedelta(days=1),
        calculation_specification_id=approved,
    )
    assert isinstance(other_day, GiltModelRiskMetricsSkipped)
    assert METRIC_MODEL_IMPLIED_CLEAN_PRICE in other_day.reason


async def test_gilt_answer_shows_the_model_estimate_over_an_older_market_figure(
    db_session: AsyncSession,
) -> None:
    await _allow(db_session)
    gilt = await _gilt_with_model_price(db_session)
    spec_id = await _spec(db_session, "gilt_model_risk_metrics_v1")
    await compute_and_persist_gilt_model_risk_metrics(
        db_session, instrument_id=gilt, as_of_date=_AS_OF, calculation_specification_id=spec_id
    )
    # A market-price figure from September: older than the model estimate.
    db_session.add(
        CalculationResult(
            calculation_specification_id=await _spec(db_session, "gilt_risk_metrics_v1"),
            subject_type="INSTRUMENT",
            subject_id=gilt,
            metric_id=METRIC_GILT_RISK_METRICS,
            as_of_date=dt.date(2026, 9, 22),
            basis=BASIS_OBSERVED_YIELD_DERIVED,
            value={
                "outputs": {
                    "calculation_status": "OK",
                    "modified_duration_full": "7.6070",
                    "dv01_full": "0.0710",
                    "convexity_full": "69.04",
                }
            },
            status="ACTIVE",
        )
    )
    await db_session.flush()

    answer = await assemble_research_answer(
        db_session,
        query_text=f"duration and DV01 of {_GILT_ISIN}",
        principal_id=None,
        account_id=None,
    )
    assert answer.facts is not None
    rows = dict(answer.facts.rows)
    assert "Modified duration (model estimate)" in rows
    assert "DV01 (model estimate)" in rows
    assert "Modified duration" not in rows  # the September market figure is not shown
    assert any("model estimate" in c.label.lower() for c in answer.citations)


# --- US Treasuries ------------------------------------------------------------


async def _treasury(
    session: AsyncSession,
    *,
    cusip: str,
    coupon: str,
    maturity: str,
    security_type: str = "Note",
    clean_price: str | None = "99.500000",
) -> uuid.UUID:
    instrument = await _instrument(
        session, name=f"{coupon}% Treasury {security_type}", alias_type="CUSIP", alias=cusip
    )
    await _fact(
        session,
        subject_id=instrument,
        metric_id=METRIC_TREASURY_SECURITY_REFERENCE_TERMS,
        valid=_OPEN,
        value={
            "issue_date": "2026-10-15",
            "coupon_rate": coupon,
            "maturity_date": maturity,
            "security_term": "10-Year",
            "security_type": security_type,
        },
    )
    if clean_price is not None:
        await _fact(
            session,
            subject_id=instrument,
            metric_id=METRIC_TREASURY_EOD_PRICE,
            valid=_day(_AS_OF),
            value={
                "cusip": cusip,
                "security_type": "MARKET BASED NOTE",
                "coupon_rate_pct": coupon,
                "maturity_date": maturity,
                "price_date": _AS_OF.isoformat(),
                "clean_price": clean_price,
                "buy_price": clean_price,
                "sell_price": clean_price,
            },
        )
    return instrument


async def test_treasury_risk_metrics_from_the_fedinvest_price(db_session: AsyncSession) -> None:
    note = await _treasury(db_session, cusip="91282CZZ1", coupon="4.250", maturity="2035-11-15")
    spec_id = await _spec(db_session, "treasury_risk_metrics_v1")
    outcome = await compute_and_persist_treasury_risk_metrics(
        db_session, instrument_id=note, as_of_date=_AS_OF, calculation_specification_id=spec_id
    )
    assert isinstance(outcome, TreasuryRiskMetricsComputed) and outcome.decision == "ACCEPTED"
    result = await db_session.get(CalculationResult, outcome.calculation_result_id)
    assert result is not None and result.basis == BASIS_OBSERVED_YIELD_DERIVED
    outputs = result.value["outputs"]
    assert Decimal(outputs["yield_pct"]) > Decimal("4.25")  # priced below par
    assert Decimal("6") < Decimal(outputs["modified_duration"]) < Decimal("9")


async def test_chat_answers_a_treasury_by_cusip_with_its_price_and_duration(
    db_session: AsyncSession,
) -> None:
    await _allow(db_session)
    note = await _treasury(db_session, cusip="91282CZZ1", coupon="4.250", maturity="2035-11-15")
    await compute_and_persist_treasury_risk_metrics(
        db_session,
        instrument_id=note,
        as_of_date=_AS_OF,
        calculation_specification_id=await _spec(db_session, "treasury_risk_metrics_v1"),
    )
    answer = await assemble_research_answer(
        db_session, query_text="duration and DV01 of 91282CZZ1", principal_id=None, account_id=None
    )
    assert answer.facts is not None
    rows = dict(answer.facts.rows)
    assert rows["CUSIP"] == "91282CZZ1"
    assert rows["End-of-day price (FedInvest)"] == "99.500000 per $100 face"
    assert rows["Yield to maturity"].endswith("%")
    assert rows["DV01"].startswith("$") and "Modified duration" in rows
    assert any("FedInvest" in c.label for c in answer.citations)
    assert answer.evidence_bundle_id is not None


async def test_chat_finds_a_treasury_by_coupon_and_year_and_asks_when_two_fit(
    db_session: AsyncSession,
) -> None:
    await _allow(db_session)
    await _treasury(db_session, cusip="91282CZY4", coupon="4.875", maturity="2029-04-30")
    await _treasury(db_session, cusip="91282CZX6", coupon="4.875", maturity="2029-10-15")

    both = await assemble_research_answer(
        db_session, query_text="4.875% Treasury note 2029", principal_id=None, account_id=None
    )
    assert both.facts is None
    assert "91282CZY4" in both.text and "91282CZX6" in both.text
    assert "Which one do you mean?" in both.text

    one = await assemble_research_answer(
        db_session,
        query_text="4.875% US Treasury note maturing October 2029",
        principal_id=None,
        account_id=None,
    )
    assert one.facts is not None
    assert dict(one.facts.rows)["CUSIP"] == "91282CZX6"


async def test_a_tips_answer_says_duration_is_for_notes_and_bonds_only(
    db_session: AsyncSession,
) -> None:
    await _allow(db_session)
    await _treasury(
        db_session, cusip="91282CZW8", coupon="2.250", maturity="2031-10-15", security_type="TIPS"
    )
    answer = await assemble_research_answer(
        db_session, query_text="91282CZW8", principal_id=None, account_id=None
    )
    assert answer.facts is not None
    assert "DV01" not in dict(answer.facts.rows)
    assert answer.note is not None and "Notes and Bonds only" in answer.note


async def test_a_curve_question_still_gets_the_curve_answer(db_session: AsyncSession) -> None:
    await _allow(db_session)
    await _treasury(db_session, cusip="91282CZZ1", coupon="4.250", maturity="2035-11-15")
    answer = await assemble_research_answer(
        db_session,
        query_text="What is the US 10-year Treasury yield?",
        principal_id=None,
        account_id=None,
    )
    assert answer.facts is None or answer.facts.title != "US Treasury security"


# --- how many Treasuries ----------------------------------------------------


async def _treasury_bill(session: AsyncSession, *, cusip: str, maturity: str) -> uuid.UUID:
    """TreasuryDirect gives a bill no coupon - only auction rates."""
    instrument = await _instrument(
        session, name="Treasury Bill", alias_type="CUSIP", alias=cusip
    )
    await _fact(
        session,
        subject_id=instrument,
        metric_id=METRIC_TREASURY_SECURITY_REFERENCE_TERMS,
        valid=_OPEN,
        value={
            "issue_date": "2026-10-22",
            "maturity_date": maturity,
            "security_term": "26-Week",
            "security_type": "Bill",
            "high_rate": "4.220",
            "investment_rate": "4.372",
        },
    )
    return instrument


async def _three_treasuries(session: AsyncSession) -> None:
    await _treasury(session, cusip="91282CZZ1", coupon="4.250", maturity="2035-11-15")
    await _treasury(
        session, cusip="912810UA4", coupon="4.750", maturity="2045-02-15",
        security_type="Bond", clean_price=None,
    )
    await _treasury_bill(session, cusip="912797WG8", maturity="2099-04-22")


async def test_how_many_treasuries_lists_every_one(db_session: AsyncSession) -> None:
    """Found 2026-12-14: "how many US treasuries" got the yield curve, and
    "how many treasuries do you cover" the no-data reply. The answer is the
    count by type plus every security, like the gilt list."""
    await _allow(db_session)
    await _three_treasuries(db_session)

    for question in ("how many us treasuries", "how many treasuries do you cover"):
        answer = await assemble_research_answer(
            db_session, query_text=question, principal_id=None, account_id=None
        )
        assert answer.facts is not None, question
        assert answer.facts.title == "Onboarded US Treasuries (3)"
        assert "3 US Treasuries" in answer.text
        assert "1 bill, 1 note, 1 bond" in answer.text
        rows = dict(answer.facts.rows)
        assert list(rows) == [
            "4.25% US Treasury Note, maturing 2035-11-15",
            "4.75% US Treasury Bond, maturing 2045-02-15",
            "US Treasury Bill (26-Week), maturing 2099-04-22",
        ]
        assert rows["US Treasury Bill (26-Week), maturing 2099-04-22"].startswith(
            "CUSIP 912797WG8"
        )
        assert is_inventory_answer(answer), "the AI step must not summarise a full list"
        assert answer.evidence_bundle_id is not None


async def test_how_many_gilts_and_treasuries_answers_both(db_session: AsyncSession) -> None:
    await _allow(db_session)
    await _three_treasuries(db_session)
    gilt = await _instrument(
        db_session, name="4 1/4% Treasury Stock 2036", alias_type="ISIN", alias="GB0032452392"
    )
    await _fact(
        db_session,
        subject_id=gilt,
        metric_id=METRIC_GILT_REFERENCE_TERMS,
        valid=_OPEN,
        value={
            "instrument_name": "4 1/4% Treasury Stock 2036",
            "coupon_rate": "4.25",
            "redemption_date": "2036-03-07",
        },
    )

    answer = await assemble_research_answer(
        db_session, query_text="how many gilts and us treasuries do you have?",
        principal_id=None, account_id=None,
    )

    assert answer.facts is not None
    assert "1 UK gilt and 3 US Treasuries" in answer.text
    labels = [label for label, _ in answer.facts.rows]
    assert labels[0] == "4 1/4% Treasury Stock 2036"
    assert dict(answer.facts.rows)[labels[0]].endswith("ISIN GB0032452392 · outstanding")
    assert len(labels) == 4


async def test_gilt_lists_mark_a_matured_gilt(db_session: AsyncSession) -> None:
    """Found live 2026-12-14: the 0 3/8% 2026 gilt, redeemed 22 October, was
    listed with nothing saying it had matured."""
    await _allow(db_session)
    for name, isin, redemption in (
        ("0 3/8% Treasury Gilt 2026", "GB00BNNGP551", "2026-10-22"),
        ("4 1/4% Treasury Stock 2036", "GB0032452392", "2036-03-07"),
    ):
        gilt = await _instrument(db_session, name=name, alias_type="ISIN", alias=isin)
        await _fact(
            db_session,
            subject_id=gilt,
            metric_id=METRIC_GILT_REFERENCE_TERMS,
            valid=_OPEN,
            value={"instrument_name": name, "coupon_rate": "0.375", "redemption_date": redemption},
        )

    answer = await assemble_research_answer(
        db_session, query_text="show me all onboarded gilts", principal_id=None, account_id=None
    )
    assert answer.facts is not None
    rows = dict(answer.facts.rows)
    assert rows["0 3/8% Treasury Gilt 2026"].endswith("· matured")
    assert rows["4 1/4% Treasury Stock 2036"].endswith("· outstanding")
    assert "1 is still outstanding and 1 has matured" in answer.text

    both = await assemble_research_answer(
        db_session, query_text="how many gilts and us treasuries do you have?",
        principal_id=None, account_id=None,
    )
    assert "2 UK gilts (1 still outstanding)" in both.text


async def test_listing_one_treasury_type_and_a_bill_by_cusip(db_session: AsyncSession) -> None:
    await _allow(db_session)
    await _three_treasuries(db_session)

    bills = await assemble_research_answer(
        db_session, query_text="list all treasury bills", principal_id=None, account_id=None
    )
    assert bills.facts is not None
    assert [label for label, _ in bills.facts.rows] == [
        "US Treasury Bill (26-Week), maturing 2099-04-22"
    ]

    # Used to crash: a bill has no coupon_rate.
    one_bill = await assemble_research_answer(
        db_session, query_text="tell me about 912797WG8", principal_id=None, account_id=None
    )
    assert one_bill.facts is not None
    rows = dict(one_bill.facts.rows)
    assert rows["CUSIP"] == "912797WG8"
    assert rows["Coupon"].startswith("None - discount bill")
