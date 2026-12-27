"""Assembles a research answer (P1 week 13) — this is `POST /api/v1/research`'s
actual logic, gated through the PDP before any content reaches a caller.

Ports mockReply.ts's four-way intent classification (advice-redirect /
accrued-interest-explanation / gilt-facts / default) verbatim — that's
genuinely correct product behaviour worth keeping, per the plan this was
built from — but every branch now queries real accepted_fact/
calculation_result rows instead of returning canned text, and every
response (including the advice-redirect, which used to be a client-side
regex match) is evaluated through the PDP against AllowedOutputType first.

A fifth branch (yield-curve) was added afterward, once BoE curve data was
live: the curve's own points are real, directly-published, reconciled
facts in their own right (FACTUAL_EVIDENCE), not merely an input to the
gilt-facts branch's model-implied price — a user asking specifically about
"the yield curve" deserves the actual curve, not just the one derived
number it feeds into elsewhere.

A sixth branch (help) answers meta-questions about what the platform
covers ("what topics do you answer") with an honest, current capability
list, rather than the generic "no reconciled data" default — that default
reads as evasive for a question about the platform itself, not about a
missing fact. Checked right after advice, since a genuine capability
question is a different kind of thing from a request for financial data.

Single-instrument, single-jurisdiction P1 scope, matching every other
module built so far: `DEV_JURISDICTION` is hardcoded (real auth exists now,
but per-account jurisdiction resolution is still P2 - see
reference/service.py for the same documented gap), and the gilt-facts
branch assumes the one seeded instrument/source per metric rather than
tracing FactObservationLink -> SourceObservation -> rights_profile_id for
full multi-source generality (reconciliation_policy.py's own docstring
notes the identical single-source scope limit for P1). Exported (not
`_`-prefixed) because api/v1/research.py's own PDP-gated ai_gateway call
needs the exact same value - one shared constant, not two literals that
could silently drift apart.
"""

import calendar
import dataclasses
import datetime as dt
import logging
import re
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

import httpx
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.modules.calculation.models import (
    CalculationInput,
    CalculationResult,
    CalculationSpecification,
)
from app.modules.calculation.pipeline import (
    gilt_yield_shock_scenario,
    hypothesis_test,
    treasury_yield_shock_scenario,
)
from app.modules.calculation.pipeline.curve_pricing import METRIC_MODEL_IMPLIED_CLEAN_PRICE
from app.modules.calculation.pipeline.gilt_holding_period_return_pricing import (
    HoldingPeriodReturnComputed,
    compute_and_persist_holding_period_return,
)
from app.modules.calculation.pipeline.gilt_model_risk_metrics_pricing import (
    METRIC_GILT_MODEL_RISK_METRICS,
)
from app.modules.calculation.pipeline.gilt_risk_metrics_pricing import METRIC_GILT_RISK_METRICS
from app.modules.calculation.pipeline.gilt_treasury_spread_pricing import (
    SpreadComputed,
    compute_and_persist_gilt_treasury_spread,
)
from app.modules.calculation.pipeline.treasury_risk_metrics_pricing import (
    METRIC_TREASURY_RISK_METRICS,
)
from app.modules.calculation.queries import latest_calculation_result
from app.modules.calculation.specs.gilt_yield_shock_v1 import implementation as gilt_yield_shock
from app.modules.evidence.embeddings.gemini_client import GeminiEmbeddingError
from app.modules.evidence.hypothesis_question import (
    HypothesisQuestion,
    describe_outcome,
    equity_hypothesis,
    equity_hypothesis_mention,
    parse_hypothesis,
    untested_relationship,
)
from app.modules.evidence.models import (
    CitationLocator,
    Document,
    DocumentChunk,
    DocumentVersion,
    EvidenceBundle,
    EvidenceMember,
    ParsedDocumentVersion,
)
from app.modules.evidence.pipeline.embed import search_scored_chunks_by_semantic_query
from app.modules.evidence.queries import search_chunks_by_text
from app.modules.market import benchmark_service, replay, series_service
from app.modules.market.benchmark_service import format_benchmark_value
from app.modules.market.change_detection import DetectedChange, NoChangeDetected, detect_change
from app.modules.market.conflicts import describe_conflict, open_conflicts
from app.modules.market.freshness import STATE_CURRENT, compute_freshness
from app.modules.market.instrument_resolver import (
    EquityResolution,
    ResolutionStatus,
    find_equities_in_text,
    find_equity_in_text,
    resolve_equity_symbol,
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
from app.modules.market.pipeline.identity_resolution import (
    ResolvedIdentity,
    UnresolvedIdentity,
    resolve_instrument_by_isin,
)
from app.modules.market.pipeline.macro_ingest import macro_series_subject_id
from app.modules.market.pipeline.stages import METRIC_GILT_REFERENCE_TERMS
from app.modules.market.pipeline.tradeweb_price_ingest import METRIC_GILT_MARKET_CLOSE_PRICE
from app.modules.market.pipeline.treasury_curve_ingest import (
    METRIC_US_TREASURY_PAR_YIELD_CURVE,
    SUBJECT_TYPE_TREASURY_CURVE_POINT,
    treasury_curve_point_subject_id,
)
from app.modules.market.pipeline.treasury_price_ingest import METRIC_TREASURY_EOD_PRICE
from app.modules.market.pipeline.treasury_securities_ingest import (
    METRIC_TREASURY_SECURITY_REFERENCE_TERMS,
)
from app.modules.market.queries import (
    current_accepted_fact_at,
    latest_accepted_fact,
)
from app.modules.policy.allowed_output_type import AllowedOutputType
from app.modules.policy.pdp import PolicyContext, evaluate
from app.modules.reference.models import Instrument, InstrumentAlias, Issuer
from app.modules.rights.engine import RightsAction, RightsDecision, evaluate_action
from app.modules.rights.models import RightsProfile

DEV_JURISDICTION = "GB"
RESEARCH_CAPABILITY_CODE = "research.answer"
SEED_GILT_ISIN = "GB0032452392"

_ADVICE_PATTERNS = [
    re.compile(r"should i (buy|sell|invest|hold)", re.I),
    re.compile(r"\b(is|are) (it|this|these|that) a good (buy|investment|idea)\b", re.I),
    re.compile(
        r"\b(is|are) (it|this|these|that) (risky|safe|worth it|advisable)\b.*?\b(to buy|to invest|to hold|buying|investing)?\b",
        re.I,
    ),
    re.compile(r"\b(risk|risky|safe)\b.*?\b(to buy|to invest|buying|investing)\b", re.I),
    re.compile(r"what should i (buy|invest|pick)", re.I),
    re.compile(
        r"\b(best|top|worst) (bond|gilt|treasury|pick|investment|crypto|coin|stock)s?\b", re.I
    ),
    re.compile(r"\b(price target|fair value|rating|recommend(?:ations?|ing|s)?)\b", re.I),
    re.compile(r"worth (buying|investing)", re.I),
    re.compile(
        r"\b(rank|ranking|ranked)\b[^.?!]{0,60}"
        r"\b(bond|gilt|treasury|pick|investment|instrument|stock|equity|security|crypto|coin)s?\b",
        re.I,
    ),
    # 2026-11-02, 205-query battery: "Top yielding gilt?" returned
    # "highest observed yield" / "most attractive yield in the dataset"
    # despite the platform's own refusal copy promising no rankings. The
    # original patterns required the noun to be adjacent to best/top/worst
    # ("best gilt"), so every one of these real phrasings slipped through.
    re.compile(
        r"\b(top|best|worst|highest|lowest)[- ]?(?:yielding|performing|returning)\b"
        r"[^.?!]{0,40}\b(gilt|bond|treasury|stock|equity|instrument|portfolio)s?\b",
        re.I,
    ),
    re.compile(
        r"\b(gilt|bond|treasury|stock|equity|instrument|portfolio)s?\b"
        r"[^.?!]{0,60}\b(best|top|worst|highest|lowest)\b[^.?!]{0,40}"
        r"\b(return|yield|income|performance)\b",
        re.I,
    ),
    re.compile(
        r"\b(best|top|worst|highest|lowest)\b[^.?!]{0,40}"
        r"\b(return|yield|income|performance)\b"
        r"[^.?!]{0,40}\b(gilt|bond|treasury|stock|equity|instrument|portfolio)s?\b",
        re.I,
    ),
    re.compile(
        r"\bwhich\b[^.?!]{0,30}\b(gilt|bond|treasury|stock|equity|instrument)s?\b"
        r"[^.?!]{0,20}\b(best|top|worst|safe|safest|risky|riskiest)\b",
        re.I,
    ),
    re.compile(
        r"\b(gilt|bond|treasury|stock|equity|instrument|portfolio)s?\b"
        r"[^.?!]{0,60}\b(best|top|worst|highest|lowest)\b[^.?!]{0,40}"
        r"\b(prices?|coupons?|durations?|dv01|spreads?)\b",
        re.I,
    ),
    re.compile(
        r"\b(best|top|worst|highest|lowest)\b[^.?!]{0,40}"
        r"\b(prices?|coupons?|durations?|dv01|spreads?)\b"
        r"[^.?!]{0,40}\b(gilt|bond|treasury|stock|equity|instrument|portfolio)s?\b",
        re.I,
    ),
    re.compile(
        r"\bwhich\b[^.?!]{0,30}\b(gilt|bond|treasury|stock|equity|instrument)s?\b"
        r"[^.?!]{0,40}\b(invest|buy|hold|allocate|pick)\b",
        re.I,
    ),
    re.compile(
        r"\ballocat(?:e|ion)\b[^.?!]{0,40}\b(gilt|bond|treasury|portfolio|asset)s?\b",
        re.I,
    ),
    re.compile(r"\bsuitab(?:le|ility)\b", re.I),
    re.compile(r"\b(good|right|bad)\s+time\s+to\s+(buy|sell|invest|hold)\b", re.I),
    re.compile(r"\b(financial|investment)\s+advice\b", re.I),
    re.compile(r"\bgood\s+(buy|investment|idea)\b", re.I),
]
#: "glit" (a real typo hit live: "todays uk glit closing prices") sent a
#: genuine live-price question past this pattern into the document-search
#: catch-all instead of the real gilt-facts/Tradeweb-price branch it should
#: have reached - a materially wrong answer (an unrelated 1999 DMO worked
#: example), not just a missed match. One confirmed, explicit typo
#: alternative added deliberately, not a general fuzzy-match expansion
#: (DATA-002's "no fuzzy identity matching" is about instrument identity
#: resolution specifically, not this kind of intent-vocabulary pattern).
_GILT_PATTERN = re.compile(r"\bgilt|\bglit|treasury gilt|2036\b", re.I)
# A bare ISIN is already the deterministic instrument identifier the rest
# of the platform resolves by (DATA-002 exact alias match, never fuzzy),
# but until now nothing ROUTED on it: "Tell me about GB0032452392"
# mentioned no keyword any branch recognised and fell through to the
# document-search catch-all, and "what is the price of GB00BNNGP668?"
# answered from an unrelated corpus excerpt instead of either the
# instrument's own facts or an honest "not in our reference data" (both
# found live 2026-10-15, finding F2). This is a pattern only - actual
# resolution still goes through resolve_instrument_by_isin's exact alias
# lookup; a token that merely looks like an ISIN but isn't registered gets
# an honest unresolved reply, never a guessed instrument.
#
# Shape: 2-letter country prefix + 9 alphanumerics + 1 check digit (12
# chars total). The check digit is deliberately NOT verified here - the
# exact alias lookup already decides whether the platform knows the ISIN,
# and requiring a valid checksum would only send a mistyped-but-genuinely-
# asked-about ISIN back to the document catch-all, which is the F2 bug
# this replaces.
_ISIN_PATTERN = re.compile(r"\b[A-Z]{2}[A-Z0-9]{9}\d\b", re.I)
# Checked BEFORE _GILT_PATTERN below - "Gilt-Edged Market Maker" contains
# the substring "gilt", so without this a genuine market-structure/dealer
# question was silently misrouted to the single-instrument facts branch
# (found live, 2026-09-23, asking about GEMM obligations after the GEMM
# Guidebook was added to the document corpus - it never reached the
# document search that would have actually answered it). This pattern
# doesn't try to be a general topic classifier, just to catch the one
# real ambiguity "gilt" as a substring creates against this specific
# document's own subject matter.
#
# The bare "\bdmo\b" alternative was added later (found live, 2026-10-15,
# 100-query sweep): "what is the DMO?" matched no branch at all and fell to
# the generic catch-all's "doesn't yet have reconciled data" reply, while
# the original "dmo.*(role|obligation)" only caught DMO questions that also
# named a role - the simplest possible question about the issuer didn't
# qualify. The negative lookahead keeps the new alternative scoped to
# questions ABOUT the DMO: a DMO that is merely qualifying an instrument or
# data noun ("DMO gilt closing prices", "DMO auction results") is a request
# for gilt data, and must keep reaching the gilt-facts branch below.
_MARKET_STRUCTURE_PATTERN = re.compile(
    r"market maker|\bgemm\b|primary dealer|going live|\bdmo\b.*(role|obligation)"
    r"|\bdmo\b(?!\s*['\u2019]?s?\s*(?:gilt|bond|treasury|price|yield|auction|"
    r"issuance|closing|data|report|results|calendar|timetable))",
    re.I,
)
_YEAR_PATTERN = re.compile(r"\b(19|20)\d{2}\b")
#: Document-corpus questions that merely CONTAIN the word "gilt" were
#: captured by the gilt-facts branch before the document search ever saw
#: them (found live 2026-10-15, finding F12: "how does the DMO issue
#: gilts?" came back as the deterministic instrument-facts text rather
#: than a document answer). The gilt-facts branch can only ever render one
#: instrument's data table - it cannot answer a "how/why" mechanism
#: question at all. _prefers_document_explanation below admits exactly the
#: explanation-framed questions for which that table is never an answer,
#: and only when nothing more specific was named: no maturity year (that
#: identifies a gilt the facts branch resolves), no ISIN (same), and no
#: explicit data-request term like "price" or "yield" (those ARE facts-
#: branch questions even when phrased "how"/"why", e.g. "why is the gilt
#: price falling?").
_DOCUMENT_EXPLANATION_PATTERN = re.compile(
    r"^\s*(?:how|why)\b"
    r"|^\s*(?:explain|describe|walk me through|tell me why|what makes|what causes|what happens)\b",
    re.I,
)
_GILT_DATA_TERM_PATTERN = re.compile(
    r"\bprices?\b|\byields?\b|\bcoupons?\b|\bmaturit|\bredemption\b"
    r"|\bclosings?\b|\bquotes?\b|\bdurations?\b|\bdv01\b|\bspreads?\b|\bcost\b",
    re.I,
)


def _prefers_document_explanation(text: str) -> bool:
    if _YEAR_PATTERN.search(text) or _ISIN_PATTERN.search(text):
        return False
    if _GILT_DATA_TERM_PATTERN.search(text):
        return False
    return bool(_DOCUMENT_EXPLANATION_PATTERN.search(text))
_ACCRUED_PATTERN = re.compile(
    r"accrued|day count|convention|clean|dirty|act/act|ex[- ]?dividend", re.I
)
# 2026-11-02, 205-query battery: the generic accrued-interest document branch
# was answering two *specific* convention questions it cannot reliably answer,
# and AI composition then contradicted the platform's own facts:
#   - "What day count convention do gilts use?" -> "30/360" (line 15) while
#     the curated text and GB0032452392's accepted fact both say ACT/ACT (ICMA).
#   - "When is a gilt traded ex-dividend?" -> "the day before settlement"
#     (line 14) instead of the DMO's seven-business-day rule.
# Both have one correct deterministic answer, so they get their own branches
# ahead of the broader accrued/clean/dirty explanation.
_DAY_COUNT_PATTERN = re.compile(r"day[- ]?count|daycount|act/act|actual/actual", re.I)
_EX_DIVIDEND_PATTERN = re.compile(r"ex[- ]?div(?:idend)?|\bxd\b", re.I)
# Inventory/list questions ("show me all onboarded gilts", "list gilts with
# latest prices", "which gilts have data available"). These must never be
# answered by the single-instrument seed fallback - the platform has 70 gilts
# with reference terms, and claiming a single one is a factual correctness bug
# (2026-11-02, 205-query battery lines 76-80, 144-145; reproduced 4/4).
_GILT_INVENTORY_PATTERN = re.compile(
    r"\b(?:all|list|which|inventory|onboarded|available)\b[^.?!]{0,50}\bgilts?\b"
    r"|\bgilts?\b[^.?!]{0,50}\b(?:inventory|onboarded|available|list)\b"
    r"|\bhow many\b[^.?!]{0,30}\bgilts?\b",
    re.I,
)
#: "How many US Treasuries", "list all treasuries", "which treasury
#: securities do you cover" - the plural or "securities/bonds/notes/bills"
#: forms only, so "US treasury yield" still reaches the curve reply.
_TREASURY_NOUN = r"(?:treasuries|treasury\s+(?:securities|bonds|notes|bills))"
_TREASURY_INVENTORY_PATTERN = re.compile(
    r"\bhow many\b[^.?!]{0,40}\b" + _TREASURY_NOUN + r"\b"
    r"|\b(?:all|list|which|inventory|onboarded|available|cover(?:ed)?)\b[^.?!]{0,50}\b"
    + _TREASURY_NOUN + r"\b"
    r"|\b" + _TREASURY_NOUN + r"\b[^.?!]{0,50}\b(?:inventory|onboarded|available|list|cover(?:ed)?)\b",
    re.I,
)
# Plural/list year questions ("what gilts mature in 2026", "2028 maturity
# gilts") want the whole year's list, not the singular resolver's
# disambiguation prompt. Kept separate from _GILT_INVENTORY_PATTERN because
# "which gilt matures in 2036?" (singular) must still resolve/disambiguate.
_GILT_YEAR_LIST_PATTERN = re.compile(
    r"\b(?:what|which|list)\b[^.?!]{0,30}\bgilts\b"
    r"|\bgilts\b[^.?!]{0,30}\b(?:mature|maturing|redeem|redemption)\b"
    r"|\b(?:19|20)\d{2}\b[^.?!]{0,20}\bgilts\b",
    re.I,
)
# "2040s gilts?" / "2050s gilts?" name a whole decade, not a single maturity
# year - _mentioned_year deliberately does not parse the trailing "s", so
# without this the question fell to the one-instrument seed fallback.
_DECADE_PATTERN = re.compile(r"\b((?:19|20)\d0)s\b", re.I)
# Deliberately no bare "yield": "what is the yield of the 2036 gilt?" is
# the gilt-facts branch's question and "explain redemption yield
# calculation" is the document corpus's, and neither may be stolen. But a
# *gilt yield* phrasing has no branch that can answer it (found live,
# 2026-10-15): "what is the 10 year gilt yield?" matched neither this
# pattern nor a year, so _GILT_PATTERN caught it - and the single-instrument
# branch then replied that a 10-year yield "cannot be determined" while
# this same platform held 10Y = 5.3613% in the curve branch it never
# reached. Hence two additions, both unambiguously asking for a curve
# point: "gilt yield(s)" as a unit, and a tenor immediately ahead of
# "yield".
_YIELD_CURVE_PATTERN = re.compile(
    r"yield curve|spot curve|interest rates?\b|bank of england|\bboe\b"
    r"|\bgilt yields?\b"
    r"|\b\d{1,3}\s*[- ]?\s*years?\b[^.?!]{0,40}\b(?:yields?|spot\s+rates?)\b"
    # "UK 10Y gilt spot rate on 2026-12-01" matched none of the above and
    # was answered with one gilt's terms (2.8 holdout run, 2026-12-27).
    # Bare "spot rate" stays out: "GBP/USD spot rate" is an FX question.
    r"|\bgilts?\b[^.?!]{0,40}\bspot\s+rates?\b"
    r"|\b\d{1,2}\s*y(?:rs?)?\b[^.?!]{0,40}\b(?:yields?|spot\s+rates?)\b",
    re.I,
)
# Requires either the unambiguous phrase "exchange rate", or BOTH a
# GBP-side and a USD-side term (either order) - never a single currency
# word alone, which would false-positive on "the dollar cost of..." or
# similar. Only one pair is actually cross-source reconciled today
# (GBP/USD, frankfurter + boe - see reconciliation_policy.FX_SPOT_RATE_
# POLICY), so this deliberately doesn't try to parse an arbitrary pair out
# of free text; _fx_rate_reply always answers with that one canonical pair.
# The "GBPUSD" ticker spelling needs its own alternative: neither currency
# word has a word boundary against the other, so the paired-term rules
# above never fire on it ("GBPUSD spot rate" returned "no reconciled data"
# while "GBP/USD" answered - found live, 2026-10-15, 100-query sweep).
_GBP_TERMS = r"\bgbp\b|\bpound\b|\bpounds\b|\bsterling\b"
_USD_TERMS = r"\busd\b|\bdollar\b|\bdollars\b"
_FX_PATTERN = re.compile(
    rf"exchange rate|\bgbpusd\b|\busdgbp\b"
    rf"|(?:{_GBP_TERMS}).*(?:{_USD_TERMS})|(?:{_USD_TERMS}).*(?:{_GBP_TERMS})",
    re.I,
)
# Requires BOTH a metric term (GDP or CPI/inflation) AND a country term -
# only UK/USA are in scope (see memory: an earlier India/NSE equity list
# was a real, flagged scope inconsistency; MACRO_PILOT_SERIES in scripts/
# _connector_registry.py still has 2 India series too, same kind of
# pre-existing leftover, left alone here since nothing routes to them).
# Deliberately no bare "\bus\b" - "us" as a pronoun ("tell us about...")
# would false-positive constantly; "usa"/"united states"/"america" are
# unambiguous instead. That exclusion cost something real (found live,
# 2026-10-15): "US GDP" matched a metric term but no country term and fell
# through to "doesn't yet have reconciled data", while "America GDP"
# answered correctly - the most common way of asking for US macro data
# returned a refusal. Two narrow ways back in, neither of which can catch
# the pronoun: the UPPERCASE form wherever it appears (a lowercased "us"
# is far more likely to be the pronoun), and lower/mixed-case "us" only
# when a metric term follows it immediately - "tell us about..." never
# runs "us gdp".
_MACRO_METRIC_TERMS: dict[str, str] = {
    "MACRO_GDP": r"\bgdp\b|gross domestic product",
    "MACRO_CPI": r"\bcpi\b|inflation|consumer price",
}
_MACRO_COUNTRY_TERMS: dict[str, str] = {
    "GBR": r"\buk\b|united kingdom|\bbritain\b|\bbritish\b",
    "USA": (
        r"\busa\b|united states|\bamerica\b|american"
        r"|\b(?-i:US)\b"
        r"|\bus\b(?=\s+(?:gdp|cpi|inflation|consumer price|gross domestic))"
    ),
}


@dataclass(frozen=True)
class _MacroSeries:
    """One DBnomics series an indicator question can be answered from - the
    same (provider, dataset, series) triple scripts._connector_registry.
    MACRO_PILOT_SERIES ingests, so macro_series_subject_id derives the
    identical subject_id the pipeline wrote facts under."""

    provider_code: str
    dataset_code: str
    series_code: str
    indicator_label: str
    citation_label: str
    citation_url: str
    monthly: bool = False

    @property
    def subject_id(self) -> uuid.UUID:
        return macro_series_subject_id(self.provider_code, self.dataset_code, self.series_code)


_WORLD_BANK_CITATION = "World Bank — World Development Indicators (via DBnomics)"


def _world_bank(series_code: str, indicator_label: str) -> _MacroSeries:
    return _MacroSeries(
        "WB", "WDI", series_code, indicator_label, _WORLD_BANK_CITATION, "https://db.nomics.world/"
    )


#: Best series first. The World Bank's yearly series lag by about a year
#: (in December 2026 its newest UK CPI year was 2023), so "latest UK
#: inflation" read as a 2023 figure - found live 2026-12-14. ONS's own
#: monthly 12-month CPI rate (D7G7.M, Open Government Licence) answers UK
#: CPI first; the yearly series stays as the fallback. DBnomics' copy of
#: BLS CPI stopped updating in January 2025, so US CPI stays yearly.
_MACRO_SERIES: dict[tuple[str, str], tuple[_MacroSeries, ...]] = {
    ("MACRO_GDP", "GBR"): (_world_bank("A-NY.GDP.MKTP.CD-GBR", "GDP (current US$)"),),
    ("MACRO_CPI", "GBR"): (
        _MacroSeries(
            "ONS",
            "MM23",
            "D7G7.M",
            "CPI inflation, 12-month rate",
            "Office for National Statistics — consumer price inflation (via DBnomics)",
            "https://www.ons.gov.uk/economy/inflationandpriceindices",
            monthly=True,
        ),
        _world_bank("A-FP.CPI.TOTL.ZG-GBR", "Inflation, consumer prices (annual %)"),
    ),
    ("MACRO_GDP", "USA"): (_world_bank("A-NY.GDP.MKTP.CD-USA", "GDP (current US$)"),),
    ("MACRO_CPI", "USA"): (
        _world_bank("A-FP.CPI.TOTL.ZG-USA", "Inflation, consumer prices (annual %)"),
    ),
}


async def _macro_series_with_data(
    session: AsyncSession, metric_id: str, country: str
) -> tuple[_MacroSeries, AcceptedFact | None]:
    """The first series (best first) holding an accepted fact, with that
    fact; the best series and None when none has data yet."""
    options = _MACRO_SERIES[(metric_id, country)]
    for series in options:
        fact = await latest_accepted_fact(
            session, subject_id=series.subject_id, metric_id=metric_id
        )
        if fact is not None:
            return series, fact
    return options[0], None
# Deliberately specific phrasings only (not a bare "help") - a genuine data
# question like "can you help me understand accrued interest" must still
# reach the accrued-interest branch, not this one ("help me [do something]"
# doesn't match; only the generic, topic-less "help with" / "what can/do
# you ..." phrasings do).
#
# "how can you help me" is the same topic-less ask in a different shape
# (found live, 2026-10-15, 100-query sweep - it fell to "no reconciled
# data" while "what can you do?" answered). It is end-anchored on purpose:
# that keeps "...help me understand accrued interest" out, so the guard
# above still holds for a real data question phrased with "help me".
_HELP_PATTERN = re.compile(
    r"which topics|what topics|what (can|do) (you|u) (do|answer|cover|know)|"
    r"help with\b|what (are|is) your capabilit|"
    r"how (can|do) (you|u) help( me| us)?\s*\??\s*$",
    re.I,
)
# Whole-message match only (never a substring search like the other intent
# patterns) - "hi" as a real word inside an actual question ("this hi-yield
# bond...") must never be mis-routed here. A bare greeting is treated as an
# implicit "what can you help with" - the same honest capability list a
# generic "no data" reply would otherwise cold-open with.
_GREETING_PATTERN = re.compile(
    r"^\s*(hi|hello|hey|hiya|yo|greetings|good (morning|afternoon|evening))( there)?"
    r"\s*[!.]?\s*$",
    re.I,
)
# Same whole-message-only reasoning as _GREETING_PATTERN - "thanks" as a
# real word inside an actual question must never be mis-routed here. Before
# this existed, "thank you" fell all the way through to the cold, generic
# _default_reply ("doesn't yet have reconciled data covering this
# question") - technically correct (no document matches "thank you") but
# an unfriendly, un-conversational answer to what is obviously a closing
# remark, not a data question.
#
# The original shape was one whole-message regex of a handful of stock
# phrases, and live testing found the gaps that costs: "Thanks, that's all"
# and "hello, thanks" both fell through to the generic reply (finding F1,
# 2026-10-15) because neither is any single listed phrase. A closing is
# now recognised as a short message BUILT from closing parts, split on
# conversational separators: every part must be a greeting/closing word,
# and at least one part must carry the actual closing (a modifier like
# "ok" alone is not one - "ok" on its own is an acknowledgement, not a
# farewell). Still whole-message: "thanks to the ex-dividend convention,
# what is accrued interest" has a non-closing part and must never be
# mis-routed here.
_CLOSING_PRIMARY_PART = (
    r"thanks?(?: you)?(?: (?:very|so) much)?(?: a (?:lot|ton))?"
    r"|cheers"
    r"|(?:i )?appreciate(?: it)?|much appreciated"
    r"|bye(?: bye)?|goodbye|good night"
    r"|see you(?: later| soon| tomorrow)?"
    r"|that(?:'?s| is|was) all(?: for (?:now|today))?"
    r"|nothing else(?: for now)?"
    r"|(?:i'?m|we'?re|we are|all) (?:done|finished)"
)
_CLOSING_MODIFIER_PART = (
    r"ok(?:ay)?|great|perfect|lovely|nice|well|right"
    r"|hi|hello|hey|hiya|yo|greetings|good (?:morning|afternoon|evening)"
)
_CLOSING_SEPARATOR = re.compile(r"\s*(?:,|;|&|\band\b|\u2014)\s*", re.I)
# NB the extra (?:...) around each part - an alternation binds looser than
# concatenation, so `{_CLOSING_MODIFIER_PART}\s+` unparenthesised would
# attach the \s+ only to the last alternative ("ok thanks" would never
# match, which the integration suite caught).
_CLOSING_PRIMARY_RE = re.compile(
    rf"^\s*(?:(?:{_CLOSING_MODIFIER_PART})\s+)*(?:{_CLOSING_PRIMARY_PART})"
    rf"(?:\s+(?:{_CLOSING_MODIFIER_PART}))*\s*$",
    re.I,
)
_CLOSING_MODIFIER_RE = re.compile(rf"^\s*(?:(?:{_CLOSING_MODIFIER_PART})\s*)+$", re.I)
# A question about Talvrin itself ("what is talvrin", "who are you"). Found
# in local testing 2026-12-10: it fell through to "doesn't yet have
# reconciled data covering this question", which reads as a broken product.
# Whole-message only, like the greeting: "what is talvrin's latest gilt
# price" is a data question and must not stop here.
_ABOUT_PATTERN = re.compile(
    r"^\s*(?:(?:hi|hello|hey)[,!.]?\s+)?"
    r"(?:what(?:'s| is| are)\s+(?:talvrin|you|this(?: app| platform| tool| site)?)"
    r"|who(?:'s| is| are)\s+(?:talvrin|you)"
    r"|what does talvrin do"
    r"|tell me about (?:talvrin|yourself|this (?:app|platform|tool)))"
    r"\s*[?!.]*\s*$",
    re.I,
)


def _is_advice(text: str) -> bool:
    return any(p.search(text) for p in _ADVICE_PATTERNS)


def _is_help_request(text: str) -> bool:
    return bool(_HELP_PATTERN.search(text))


def _is_about_request(text: str) -> bool:
    return bool(_ABOUT_PATTERN.match(text))


def is_conversational(text: str) -> bool:
    """A greeting, thanks, help or about-Talvrin message, or an advice
    request - each has its own fixed reply and is never restated by the AI
    Gateway (research.py)."""
    return (
        _is_advice(text)
        or _is_greeting(text)
        or _is_closing(text)
        or _is_help_request(text)
        or _is_about_request(text)
    )


def _is_greeting(text: str) -> bool:
    return bool(_GREETING_PATTERN.match(text))


def _is_closing(text: str) -> bool:
    message = re.sub(r"[.!]+$", "", text.strip())
    if not message:
        return False
    parts = [part for part in _CLOSING_SEPARATOR.split(message) if part.strip()]
    if not parts:
        return False
    return any(_CLOSING_PRIMARY_RE.match(part) for part in parts) and all(
        _CLOSING_PRIMARY_RE.match(part) or _CLOSING_MODIFIER_RE.match(part) for part in parts
    )


def _mentions_gilt(text: str) -> bool:
    return bool(_GILT_PATTERN.search(text))


def _mentioned_isin(text: str) -> str | None:
    """The first ISIN-shaped token, upper-cased (ISINs are conventionally
    written in capitals, but a user may type one lowercase - the alias
    registry stores them uppercase, so the comparison key must be too).
    """
    match = _ISIN_PATTERN.search(text)
    return match.group().upper() if match else None


def _mentions_market_structure(text: str) -> bool:
    return bool(_MARKET_STRUCTURE_PATTERN.search(text))


def _mentioned_year(text: str) -> int | None:
    match = _YEAR_PATTERN.search(text)
    return int(match.group()) if match else None


def _mentioned_decade(text: str) -> tuple[int, int] | None:
    """The inclusive [start, end] year range for a decade phrase like
    "2040s" (2040-2049), or None when no decade is named.
    """
    match = _DECADE_PATTERN.search(text)
    if match is None:
        return None
    start = int(match.group(1))
    return start, start + 9


def _mentions_yield_curve(text: str) -> bool:
    return bool(_YIELD_CURVE_PATTERN.search(text))


_TREASURY_PATTERN = re.compile(
    r"\bus\s*treasur(?:y|ies)\b|\btreasury\s*(?:yield|note|bill|bond)s?\b"
    r"|\bus10y\b|\b10y\b|\bus\s*10[- ]?year\b|\bt-note\b|\bconstant maturity\b",
    re.I,
)


def _mentions_treasury(text: str) -> bool:
    lower = text.lower()
    if (
        "gilt" in lower
        or "glit" in lower
        or "treasury stock" in lower
        or "treasury gilt" in lower
        or _mentions_gilt(text)
    ):
        return False
    return bool(_TREASURY_PATTERN.search(text))


def _mentions_fx(text: str) -> bool:
    return bool(_FX_PATTERN.search(text))


_CRYPTO_PATTERN = re.compile(
    r"\b(?:crypto|cryptocurrency|cryptocurrencies|coinmarketcap|cmc)\b"
    r"|\b(?:bitcoin|btc|ethereum|eth|solana|sol|binance\s*coin|bnb|ripple|xrp"
    r"|cardano|ada|doge|dogecoin|avalanche|avax|chainlink|link|polkadot|dot"
    r"|near\s*protocol|sui|uniswap|uni|toncoin|ton|polygon|matic|pol|litecoin|ltc)\b",
    re.I,
)


def _mentions_crypto(text: str) -> bool:
    return bool(_CRYPTO_PATTERN.search(text))


_COMMODITY_PATTERN = re.compile(
    r"\b(?:commodity|commodities|lbma|cme|nymex|comex)\b"
    r"|\b(?:gold|xau|xauusd|silver|xag|xagusd|crude\s*oil|brent|wti"
    r"|natural\s*gas|natgas|copper|platinum|xpt)\b",
    re.I,
)


def _mentions_commodity(text: str) -> bool:
    return bool(_COMMODITY_PATTERN.search(text))


_GLOBAL_INDEX_PATTERN = re.compile(
    r"\b(?:s&p\s*500|spx|s&p500|nasdaq|ndx|dow\s*jones|djia|russell\s*2000"
    r"|ftse\s*100|dax|dax\s*40|cac\s*40|euro\s*stoxx|stoxx\s*50|nikkei|nikkei\s*225"
    r"|hang\s*seng|nifty|nifty\s*50|sensex|bse\s*sensex)\b",
    re.I,
)
# "tradingview" was deliberately removed from the alternation above
# (2026-11-10 UAT gap analysis, E1): TradingView is a charting product
# name, never itself a market index, so a query that merely requests a
# TradingView-style chart for a real equity ("NVIDIA financials &
# TradingView chart") was being misrouted to "global market indices not
# yet connected" purely because of this keyword collision - a category
# error, not a genuine global-index signal. A lone "show me a TradingView
# chart" with no other instrument/category signal now correctly falls
# through to the generic catch-all instead of the wrong specific category.


def _mentions_global_index(text: str) -> bool:
    return bool(_GLOBAL_INDEX_PATTERN.search(text))


_IPO_PATTERN = re.compile(
    r"\b(?:ipo|ipos|initial\s*public\s*offering|drhp|red\s*herring|prospectus|listing\s*date|issue\s*size|price\s*band|grey\s*market|gmp|anchor\s*investor)\b"
    r"|\b(?:jio\s*ipo|swiggy\s*ipo|hyundai\s*ipo|tata\s*ipo|stripe\s*ipo|reddit\s*ipo|ola\s*ipo)\b",
    re.I,
)


def _mentions_ipo(text: str) -> bool:
    return bool(_IPO_PATTERN.search(text))


_MUTUAL_FUND_PATTERN = re.compile(
    r"\b(?:mutual\s*fund|mutual\s*funds|nav|net\s*asset\s*value|expense\s*ratio|amc|amfi|aum|sip|systematic\s*investment)\b"
    r"|\b(?:vanguard\s*fund|blackrock\s*fund|fidelity\s*fund|sbi\s*mutual|hdfc\s*mutual|parag\s*parikh|nippon\s*india|mirae\s*asset|uti\s*mutual|icici\s*prudential)\b",
    re.I,
)


def _mentions_mutual_fund(text: str) -> bool:
    return bool(_MUTUAL_FUND_PATTERN.search(text))


_ETF_PATTERN = re.compile(
    r"\b(?:etf|etfs|exchange-traded\s*fund|exchange\s*traded\s*fund|index\s*fund|vanguard|ishares|spdr|invesco)\b"
    r"|\b(?:spy|qqq|voo|vti|iwm|dia|tlt|ief|shy|bnd|agg|lqd|hyg|gld|slv|uso|ung|smh|xlk|xlf|xle|xlv|arkk|eem|inda)\b",
    re.I,
)


def _mentions_etf(text: str) -> bool:
    return bool(_ETF_PATTERN.search(text))


_DEEP_EQUITY_PATTERN = re.compile(
    r"\b(?:deep\s*research|fundamental\s*research|equity\s*research|valuation|financials|balance\s*sheet|income\s*statement|p/e\s*ratio|market\s*cap|free\s*cash\s*flow)\b"
    r"|\b(?:nvda|nvidia|aapl|apple|msft|microsoft|googl|goog|alphabet|amzn|amazon|meta|tsla|tesla|asml|tsm|tsmc|arm|avgo|broadcom|lly|eli\s*lilly|nvo|novo\s*nordisk|berkshire|jpm|jpmorgan|visa|azn|astrazeneca|shel|shell|hsba|hsbc|sap|lvmh|toyota|reliance|tcs|infy|infosys|hdfc|hdfcbank)\b",
    re.I,
)


def _mentions_deep_equity(text: str) -> bool:
    return bool(_DEEP_EQUITY_PATTERN.search(text))


_FUNDAMENTALS_PATTERN = re.compile(
    r"\b(?:deep\s*research|fundamental|equity\s*research|valuation|financials|"
    r"balance\s*sheet|income\s*statement|p/e|earnings|market\s*cap|free\s*cash\s*flow)",
    re.I,
)
_PRICE_WORDING = re.compile(
    r"\b(?:price|prices|priced|close|closed|closing|trading|trades|quote|worth|"
    r"share\s*price|stock\s*price)\b",
    re.I,
)
#: Company names in _DEEP_EQUITY_PATTERN and the ticker each one means.
_LARGE_CAP_SYMBOLS = {
    "nvidia": "NVDA", "apple": "AAPL", "microsoft": "MSFT", "alphabet": "GOOGL",
    "google": "GOOGL", "amazon": "AMZN", "meta": "META", "tesla": "TSLA",
    "broadcom": "AVGO", "tsmc": "TSM", "eli lilly": "LLY", "novo nordisk": "NVO",
    "jpmorgan": "JPM", "astrazeneca": "AZN", "shell": "SHEL", "hsbc": "HSBA",
}
_LARGE_CAP_TICKER = re.compile(
    r"\b(nvda|aapl|msft|googl|goog|amzn|meta|tsla|asml|tsm|avgo|lly|nvo|jpm|azn|shel|hsba)\b",
    re.I,
)


def _uncovered_price_symbol(text: str) -> str | None:
    """The ticker in a plain price question about a large company Talvrin
    doesn't price ("how much is tesla trading at"). Such a question used to
    get "equity fundamentals / deep research isn't connected", which is the
    wrong reason (local testing, 2026-12-10). Only reached after
    _equity_price_reply found no covered instrument, so the name is not one
    Talvrin holds a price for. None for a fundamentals question."""
    if _FUNDAMENTALS_PATTERN.search(text) or not _PRICE_WORDING.search(text):
        return None
    if (ticker := _LARGE_CAP_TICKER.search(text)) is not None:
        return ticker.group(1).upper()
    lowered = text.lower()
    for name, symbol in _LARGE_CAP_SYMBOLS.items():
        if re.search(rf"\b{name}\b", lowered):
            return symbol
    return None


#: A `$SYMBOL` cashtag names a specific instrument via real, unambiguous
#: syntax - not a guess. Checked only as the last specific branch in
#: _dispatch_answer, after every real-match and known-asset-class check has
#: already had its turn, so a cashtag reaching this point is confirmed not
#: to resolve to exactly one onboarded equity: it is either unsupported or
#: genuinely ambiguous, never "no instrument named at all" (2026-11-10 UAT
#: gap analysis, E2: a bare "$MELI" previously received the fully generic
#: _default_reply with zero acknowledgment that a specific ticker had even
#: been named).
_CASHTAG_PATTERN = re.compile(r"\$([A-Za-z]{1,6})\b")


def _mentioned_cashtag_ticker(text: str) -> str | None:
    match = _CASHTAG_PATTERN.search(text)
    return match.group(1).upper() if match else None


#: A bare upper-case word in a price question ("What is the MELI share
#: price?") is read as a ticker, like a cashtag. Live 2026-12-17 that
#: question got the fully generic reply while "$MELI" was named. Only
#: checked after every real match, so the word is confirmed not to be a
#: covered instrument; these common upper-case words are never tickers here.
_BARE_TICKER_PATTERN = re.compile(r"\b([A-Z]{2,5})\b")
_NOT_TICKERS = frozenset({
    "UK", "US", "USA", "GB", "EU", "USD", "GBP", "EUR", "JPY", "FX", "CPI", "RPI",
    "GDP", "ETF", "ETFS", "IPO", "ISIN", "CUSIP", "DMO", "BOE", "ONS", "ECB", "FED",
    "BLS", "FTSE", "AI", "EOD", "PE", "NAV", "YTM", "YTD", "ATH", "TIPS", "FRN",
    "FRNS", "ESG", "LSE", "NYSE", "OTC", "ADR", "API", "PDF", "CSV", "CEO", "OK",
    "SONIA", "LIBOR", "SOFR", "GEMM", "OAT", "BUND", "GILT", "PLC", "INC", "LTD",
})


def _bare_price_ticker(text: str) -> str | None:
    """The upper-case ticker in a plain price question, or None. A question
    typed all in capitals says nothing about which word is a ticker."""
    if text.upper() == text:
        return None
    if _FUNDAMENTALS_PATTERN.search(text) or not _PRICE_WORDING.search(text):
        return None
    for match in _BARE_TICKER_PATTERN.finditer(text):
        if match.group(1) not in _NOT_TICKERS:
            return match.group(1)
    return None


#: Only unambiguous month-name date forms, never bare numeric ones
#: ("15/09/2026") — DD/MM vs MM/DD is genuinely ambiguous between UK and
#: US convention on this platform, and DATA-002's "never guess" doctrine
#: applies just as much to parsing a date as to resolving an identity: an
#: unparseable date must fall through honestly, never be silently
#: misread as the wrong day.
_MONTH_NAMES: dict[str, int] = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
    "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}
_ISO_DATE_PATTERN = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
_DAY_MONTH_YEAR_PATTERN = re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+([A-Za-z]+)\s+(\d{4})\b")
_MONTH_DAY_YEAR_PATTERN = re.compile(
    r"\b([A-Za-z]+)\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})\b"
)
# Market-replay wording (plan item 2.5): "what was public on <date>", or
# "public/published by" directly followed by a date - so "the curve
# published by the Bank of England" is not taken for one.
_PUBLIC_WORDING = (
    r"\bwhat was (?:public|published|publicly available)\b"
    r"|\b(?:public|publicly available|published) by (?:the end of )?"
    r"(?=\d|(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.? \d)"
)
_HISTORICAL_TRIGGER_PATTERN = re.compile(
    r"\bwhat did (?:talvrin|you) know\b|\bwhat was known\b|\bas of\b|\bas at\b"
    r"|" + _PUBLIC_WORDING + r"|\bback on\b|\bhistorically\b|\bused to (?:be|show)\b",
    re.I,
)

_CHANGE_TRIGGER_PATTERN = re.compile(
    r"\bwhat(?:'?s| is| has) changed\b|\bwhat changed\b|\bany changes?\b"
    r"|\bhas .+ changed\b|\brecent changes?\b|\bmaterial changes?\b"
    r"|\bwhat'?s new\b|\bchanges? to\b",
    re.I,
)


def _mentions_change_query(text: str) -> bool:
    return bool(_CHANGE_TRIGGER_PATTERN.search(text))


def _parse_mentioned_date(text: str) -> dt.date | None:
    iso = _ISO_DATE_PATTERN.search(text)
    if iso is not None:
        try:
            return dt.date(int(iso.group(1)), int(iso.group(2)), int(iso.group(3)))
        except ValueError:
            return None

    dmy = _DAY_MONTH_YEAR_PATTERN.search(text)
    if dmy is not None:
        month = _MONTH_NAMES.get(dmy.group(2).lower())
        if month is not None:
            try:
                return dt.date(int(dmy.group(3)), month, int(dmy.group(1)))
            except ValueError:
                return None

    mdy = _MONTH_DAY_YEAR_PATTERN.search(text)
    if mdy is not None:
        month = _MONTH_NAMES.get(mdy.group(1).lower())
        if month is not None:
            try:
                return dt.date(int(mdy.group(3)), month, int(mdy.group(2)))
            except ValueError:
                return None

    return None


def _mentioned_historical_cutoff(text: str) -> dt.date | None:
    """A historical cutoff is only ever recognised alongside an explicit
    trigger phrase - a query that merely happens to contain a date (e.g.
    "AZN reported results on 15 September 2026") is not a historical
    question, and routing it as one would silently hide the user's actual
    (present-tense) question behind a point-in-time reconstruction of
    something they never asked to look back at.
    """
    if not _HISTORICAL_TRIGGER_PATTERN.search(text):
        return None
    return _parse_mentioned_date(text)


_KNOWLEDGE_TRIGGER_PATTERN = re.compile(
    r"\bwhat did (?:talvrin|you) know\b|\bwhat was known\b", re.I
)
_RATE_SUBJECT_PATTERN = re.compile(
    r"\b(?:curves?|yields?|rates?|treasur(?:y|ies)|gilts?|us10y|10y)\b", re.I
)
_MARKET_DATE_PREFIX_PATTERN = re.compile(r"\b(?:on|for|at|of|dated)\s+(?:the\s+)?", re.I)


_PUBLIC_TRIGGER_PATTERN = re.compile(_PUBLIC_WORDING, re.I)


def _asks_what_was_public(text: str) -> bool:
    """Market-replay phrasing ("what was public by <date>", "published
    by <date>") - asks what the source had published by then, not what
    Talvrin had recorded (plan item 2.5, INT-03.4)."""
    return bool(_PUBLIC_TRIGGER_PATTERN.search(text))


def _asks_what_was_known(text: str) -> bool:
    """The explicit knowledge-time phrasing ("what did Talvrin know on
    <date>") - the only wording that asks what the platform believed then,
    rather than what the market showed on that day."""
    return bool(_KNOWLEDGE_TRIGGER_PATTERN.search(text))


def _date_at_start(text: str) -> dt.date | None:
    for pattern in (_ISO_DATE_PATTERN, _DAY_MONTH_YEAR_PATTERN, _MONTH_DAY_YEAR_PATTERN):
        if pattern.match(text) is not None:
            return _parse_mentioned_date(text)
    return None


def _mentioned_market_date(text: str) -> dt.date | None:
    """The market date a rate question asks about ("the yield curve on
    1 December 2026", "10 year gilt yield for 3 Nov 2026"). The date must
    come after the rate wording and be attached to it by on/for/at/of, so a
    date mentioned in passing ("the budget was on 15 September - what's the
    yield curve?") still gets today's curve. Without this, a past-date curve
    question was answered with the latest curve (found live, 2026-12-08).
    """
    subject = _RATE_SUBJECT_PATTERN.search(text)
    if subject is None:
        return None
    tail = text[subject.end():]
    for prefix in _MARKET_DATE_PREFIX_PATTERN.finditer(tail):
        on_date = _date_at_start(tail[prefix.end():])
        if on_date is not None:
            return on_date
    return None


_FROM_TO_DATE_PATTERN = re.compile(r"from\s+(.+?)\s+to\s+(.+?)(?:[,.?]|$)", re.I)


def _mentioned_date_range(text: str) -> tuple[dt.date, dt.date] | None:
    """Only the explicit "from <date> to <date>" phrasing - deliberately
    narrower than scanning for any two dates anywhere in the text, which
    would risk pairing two unrelated dates mentioned for other reasons.
    end_date must be strictly after start_date, or this isn't a valid
    range at all (never silently swapped).
    """
    match = _FROM_TO_DATE_PATTERN.search(text)
    if match is None:
        return None
    start = _parse_mentioned_date(match.group(1))
    end = _parse_mentioned_date(match.group(2))
    if start is None or end is None or end <= start:
        return None
    return start, end


_SPREAD_TRIGGER_PATTERN = re.compile(r"\bspread\b", re.I)
_SPREAD_TENOR_PATTERN = re.compile(r"\b(1|2|5|10|20|30)[\s-]?(?:year|yr|y)\b", re.I)


def _mentioned_spread_tenor(text: str) -> int:
    """Defaults to the 10-year point - the single most commonly quoted
    benchmark tenor in cross-market comparisons - when the question names
    no specific one (e.g. "what's the gilt-treasury spread?").
    """
    match = _SPREAD_TENOR_PATTERN.search(text)
    return int(match.group(1)) if match else 10


_HOLDING_PERIOD_RETURN_TRIGGER_PATTERN = re.compile(r"\breturn\b", re.I)


def _mentions_holding_period_return(text: str) -> bool:
    return bool(
        _HOLDING_PERIOD_RETURN_TRIGGER_PATTERN.search(text)
    ) and _mentioned_date_range(text) is not None


def _mentioned_macro_series(text: str) -> tuple[str, str] | None:
    metric_id = next(
        (m for m, pattern in _MACRO_METRIC_TERMS.items() if re.search(pattern, text, re.I)), None
    )
    if metric_id is None:
        return None
    country = next(
        (c for c, pattern in _MACRO_COUNTRY_TERMS.items() if re.search(pattern, text, re.I)), None
    )
    if country is None:
        return None
    return metric_id, country


def _mentions_accrued(text: str) -> bool:
    return bool(_ACCRUED_PATTERN.search(text))


def _mentions_day_count(text: str) -> bool:
    return bool(_DAY_COUNT_PATTERN.search(text))


def _mentions_ex_dividend(text: str) -> bool:
    return bool(_EX_DIVIDEND_PATTERN.search(text))


def _is_gilt_inventory_query(text: str) -> bool:
    return bool(_GILT_INVENTORY_PATTERN.search(text))


def _is_treasury_inventory_query(text: str) -> bool:
    return bool(_TREASURY_INVENTORY_PATTERN.search(text))


def _is_gilt_year_list_query(text: str) -> bool:
    return bool(_GILT_YEAR_LIST_PATTERN.search(text))


#: Gilt coupons are written three equivalent ways in real questions: the
#: canonical single-character vulgar fraction ("4\u00bc% Treasury Stock
#: 2036"), an ASCII mixed fraction ("4 1/4%"), and a decimal ("4.25%").
#: They are the same deterministic number, but the ambiguous-year narrowing
#: in _gilt_facts_reply is an exact-substring test against the canonical
#: instrument_name - so "the redemption date of the 4.25% Treasury Stock
#: 2036?" fell back to the ambiguous two-gilt list even though it names one
#: gilt unambiguously (found live, 2026-10-15, 100-query sweep; the ASCII
#: "4 1/4%" form missed for the same reason). Normalising BOTH sides to a
#: decimal string keeps the test exact and deterministic (DATA-002) - only
#: two spellings of the same value compare equal, nothing else does.
_VULGAR_FRACTIONS: dict[str, str] = {
    "\u00bc": ".25",  # 1/4
    "\u00bd": ".5",  # 1/2
    "\u00be": ".75",  # 3/4
    "\u215b": ".125",  # 1/8
    "\u215c": ".375",  # 3/8
    "\u215d": ".625",  # 5/8
    "\u215e": ".875",  # 7/8
}
_MIXED_FRACTION_PATTERN = re.compile(r"\b(\d+)\s*[- ]\s*(\d+)\s*/\s*(\d+)\b")


def _normalise_coupon_text(text: str) -> str:
    """Lower-case `text` and rewrite every vulgar/ASCII fraction spelling of
    a number as its decimal form, so "4\u00bc%", "4 1/4%" and "4.25%" all
    become "4.25%" and compare equal by plain substring containment.
    """
    lowered = text.lower()
    for fraction, decimal in _VULGAR_FRACTIONS.items():
        lowered = lowered.replace(fraction, decimal)

    def _as_decimal(match: re.Match[str]) -> str:
        whole, numerator, denominator = (int(group) for group in match.groups())
        if denominator == 0:
            return match.group(0)
        return f"{whole + numerator / denominator:g}"

    return _MIXED_FRACTION_PATTERN.sub(_as_decimal, lowered)


@dataclass(frozen=True)
class Citation:
    label: str
    meta: str | None
    pill: str  # CURRENT | DELAYED | STALE | UNAVAILABLE | SOURCE - mirrors frontend's Freshness
    kind: str  # doc | book | link
    url: str | None = None


@dataclass(frozen=True)
class FactTable:
    title: str
    rows: list[tuple[str, str]]


#: The only `note` that means "this `text` is not an answer we wrote" -
#: the document fallback hands back a raw corpus excerpt rather than
#: prose the platform authored.
_RAW_EXCERPT_NOTE = (
    "A raw source excerpt, not a synthesized explanation - "
    "retrieved from the document corpus, not accepted facts or a calculation."
)


@dataclass(frozen=True)
class ResearchAnswer:
    text: str
    facts: FactTable | None
    citations: list[Citation]
    note: str | None
    allowed_output_type: AllowedOutputType
    evidence_bundle_id: uuid.UUID | None
    #: Parts of the question this answer does not cover, each a full
    #: sentence naming the part and why (see _unanswered_parts). research.py
    #: adds them to the final text after any AI composition, so a model
    #: rewrite can never drop them.
    unanswered: tuple[str, ...] = ()
    #: True when no route recognised the question: the generic no-data reply,
    #: or the catch-all document search. research.py then lets the AI Gateway
    #: restate the question (ai_gateway/query_interpretation.py) and tries
    #: the routing once more.
    fallback: bool = False
    #: Set on every answer to a past-dated question (the historical
    #: branch). research.py then neither lets a model reword it nor
    #: restate the question: a model knows about later events, and its
    #: words would carry them into a past replay with no eligible
    #: evidence behind them (plan item 2.5, TAL-GAP-003 V18). The
    #: deterministic answer, or its honest "nothing held", stands.
    historical_cutoff: dt.date | None = None


def _advice_reply() -> ResearchAnswer:
    return ResearchAnswer(
        text=(
            "I can't tell you whether to buy, sell or hold. Talvrin never produces "
            "investment recommendations, price targets, rankings or suitability "
            "conclusions — by design.\n\n"
            "What I can give you is the evidence to decide for yourself:\n\n"
            "- The instrument's terms and source-linked facts\n"
            "- A reproducible yield and cash-flow calculation\n"
            "- A side-by-side comparison against an instrument you pick\n"
            "- An objective alert on a threshold you set\n\n"
            "Which would help?"
        ),
        facts=None,
        citations=[],
        note=(
            "Redirected by the recommendation-safe perimeter. No response type for "
            "buy/sell/hold exists in the platform (PRD-001 SS11, POL-001)."
        ),
        allowed_output_type=AllowedOutputType.NEUTRAL_EDUCATION,
        evidence_bundle_id=None,
    )


_CAPABILITY_SUMMARY = (
    "- UK gilt reference terms — coupon, maturity and day count across the "
    "onboarded gilts (gilt prices are model estimates from the Bank of "
    "England curve, not market quotes)\n"
    "- The Bank of England's UK nominal gilt spot curve and the US "
    "Treasury par yield curve — their published interest-rate curves, "
    "updated daily\n"
    "- GBP/USD exchange rates, US-listed equity prices, and UK/US "
    "macroeconomic indicators (GDP, inflation) — all from real, reconciled "
    "data\n"
    "- Accrued interest, clean vs dirty price, and ex-dividend methodology — "
    "general explanations, not tied to live data\n\n"
    "I never give investment recommendations, price targets, or buy/sell/hold "
    "guidance — that's a structural limit of the platform, not a missing "
    "feature."
)


def _greeting_reply() -> ResearchAnswer:
    # Deliberately one short, conversational line, not the full bulleted
    # _CAPABILITY_SUMMARY (that belongs in _help_reply, for someone who
    # actually asked "what can you do") - a real complaint from live
    # testing: a bulleted capability list with a compliance disclaimer
    # front-loaded onto a bare "hi" reads as a scripted bot, not a chat.
    # Deterministic text, not AI-composed - a greeting has no accepted
    # facts to ground an AI Gateway call against (evidence_bundle_id is
    # None here), and that grounding requirement is a real safety
    # invariant, not something to route around for a friendlier "hi".
    return ResearchAnswer(
        text=(
            "Hey! I'm the Talvrin research assistant — ask me about a "
            "gilt's terms or real price, the BoE yield curve, or how "
            "accrued interest works. What would you like to look into?"
        ),
        facts=None,
        citations=[],
        note=None,
        allowed_output_type=AllowedOutputType.NEUTRAL_EDUCATION,
        evidence_bundle_id=None,
    )


def _closing_reply() -> ResearchAnswer:
    return ResearchAnswer(
        text=(
            "You're welcome! Come back anytime you want to check a gilt's "
            "terms or price, the BoE yield curve, or how accrued interest "
            "works."
        ),
        facts=None,
        citations=[],
        note=None,
        allowed_output_type=AllowedOutputType.NEUTRAL_EDUCATION,
        evidence_bundle_id=None,
    )


def _about_reply() -> ResearchAnswer:
    # Deterministic, like the greeting: there are no accepted facts to
    # ground an AI call on for a question about the product itself.
    return ResearchAnswer(
        text=(
            "Talvrin is a research and monitoring platform for UK and US public "
            "markets. It answers questions with source-linked facts and "
            "reproducible calculations: every figure comes from a named source, "
            "and you can open the evidence behind each answer. You can also set "
            "alerts that watch a value for you.\n\n"
            f"Right now I can answer from real, reconciled data on:\n\n{_CAPABILITY_SUMMARY}"
        ),
        facts=None,
        citations=[],
        note=None,
        allowed_output_type=AllowedOutputType.NEUTRAL_EDUCATION,
        evidence_bundle_id=None,
    )


def _help_reply() -> ResearchAnswer:
    return ResearchAnswer(
        text=f"Right now I can answer from real, reconciled data on:\n\n{_CAPABILITY_SUMMARY}",
        facts=None,
        citations=[],
        note=None,
        allowed_output_type=AllowedOutputType.NEUTRAL_EDUCATION,
        evidence_bundle_id=None,
    )


_ACCRUED_EXPLANATION_TEXT = (
    "Accrued interest is the coupon a bond has earned but not yet paid, from "
    "the last coupon date up to settlement. The buyer pays it to the seller on "
    "top of the clean price.\n\n"
    "Clean price quotes the bond excluding accrued interest — this is how "
    "gilts and Treasuries are quoted.\n"
    "Dirty price is what actually settles: clean price + accrued interest.\n\n"
    "For gilts the accrual uses ACT/ACT (ICMA), and the ex-dividend convention "
    "means a buyer inside the ex-dividend window is not entitled to the next "
    "coupon — accrued interest then goes negative.\n\n"
    "The DMO's formula (Section Three of its gilt formulae paper), per £100 "
    "nominal, for all gilts except index-linked gilts with a 3-month "
    "indexation lag:\n"
    "- settling on or before the ex-dividend date: accrued interest = d1 × t / s\n"
    "- settling after the ex-dividend date: accrued interest = d1 × (t / s − 1)\n"
    "where d1 is the next dividend per £100 nominal, t the calendar days from "
    "the previous quasi-coupon date to settlement, and s the calendar days in "
    "that full quasi-coupon period. The result is rounded to the nearest penny "
    "on the traded nominal amount."
)
_ACCRUED_EXPLANATION_NOTE = (
    "Deterministic convention answer. Explanation only — no calculation was "
    "performed. Run the calculator for a figure tied to a specific settlement date."
)
_DMO_CONVENTION_CITATION = Citation(
    label="UK DMO — Gilt Formulae and Examples, 4th ed. Section Three",
    meta="Accrued interest, day count & ex-dividend, 18 Dec 2024",
    pill="SOURCE",
    kind="book",
    url="https://www.dmo.gov.uk/media/334d05fo/yldeqns_v4.pdf",
)
_DAY_COUNT_EXPLANATION_TEXT = (
    "UK conventional gilts use the ACT/ACT (ICMA) day-count convention: "
    "accrued interest is calculated on the actual number of days elapsed in "
    "the actual coupon period, on a semi-annual basis.\n\n"
    "That is the convention recorded in the platform's gilt reference facts "
    "and used by the accrued-interest calculation. 30/360 is the corporate and "
    "municipal convention, not the UK gilt convention; US Treasuries also use "
    "an actual/actual basis."
)
_DAY_COUNT_EXPLANATION_NOTE = (
    "Deterministic convention answer. The platform's gilt reference facts and "
    "accrued-interest calculation both use ACT/ACT (ICMA)."
)
_EX_DIVIDEND_EXPLANATION_TEXT = (
    "UK gilts go ex-dividend seven business days before the coupon date. A "
    "buyer who trades on or after the ex-dividend date is not entitled to the "
    "next coupon; the seller keeps it. Cum-dividend means the buyer is entitled "
    "to the coupon.\n\n"
    "Inside the ex-dividend window accrued interest becomes negative, because "
    "the buyer compensates the seller for the coupon the buyer will not "
    "receive."
)
_EX_DIVIDEND_EXPLANATION_NOTE = (
    "Deterministic convention answer, following the DMO's seven-business-day "
    "rule. The exact date for a specific gilt depends on its coupon date."
)


@dataclass(frozen=True)
class _ChunkEvidence:
    document: Document
    bundle_id: uuid.UUID
    citation: Citation


async def _assemble_chunk_evidence(
    session: AsyncSession, chunk: DocumentChunk
) -> _ChunkEvidence | None:
    """Shared by every document-backed reply branch: rights-checks the
    chunk's source document, then builds the real EvidenceBundle/
    EvidenceMember(DOCUMENT_SPAN)/CitationLocator(page) chain a citation
    needs to be more than a label. Returns None - never a wrong or
    invented citation - if the document/version can't be resolved or
    "display" isn't rights-permitted, so callers can fall back to a
    static/no-citation reply (EVID-001 doctrine: an evidence gap degrades
    to "no citation", never a guessed one).
    """
    parsed = await session.get(ParsedDocumentVersion, chunk.parsed_document_version_id)
    version = await session.get(DocumentVersion, parsed.document_version_id) if parsed else None
    if version is None:
        return None
    rights_decision = await evaluate_action(session, "display", version.rights_profile_id)
    if rights_decision is not RightsDecision.ALLOW:
        return None
    document = await session.get(Document, version.document_id)
    if document is None:
        return None

    bundle = EvidenceBundle(
        purpose_type="FACTUAL_EXPLANATION",
        knowledge_time=dt.datetime.now(dt.UTC),
        status="ASSEMBLING",
    )
    session.add(bundle)
    await session.flush()
    locator = CitationLocator(
        document_chunk_id=chunk.id,
        locator_type="PAGE",
        locator_data={"page": chunk.page_start},
    )
    session.add(locator)
    await session.flush()
    session.add(
        EvidenceMember(
            evidence_bundle_id=bundle.id,
            kind="DOCUMENT_SPAN",
            document_chunk_id=chunk.id,
            citation_locator_id=locator.id,
        )
    )
    await session.flush()

    return _ChunkEvidence(
        document=document,
        bundle_id=bundle.id,
        citation=Citation(
            label=document.title,
            meta=f"Page {chunk.page_start}" if chunk.page_start else None,
            pill="SOURCE",
            kind="book",
        ),
    )


#: Words from the opening of Section Three ("Calculation of accrued
#: interest") of the DMO's "Formulae for Calculating Gilt Prices from
#: Yields": "...the payment of accrued interest to compensate the seller for
#: the period since the last coupon payment date...". Once that paper was
#: loaded, a plain "accrued interest" search ranked its page 27 first (0.65,
#: index-linked inflation adjustment only), so the accrued-interest answer
#: explained only "real accrued interest x index ratio" (found live
#: 2026-12-10). These words match page 18 alone (ts_rank 0.99); the section
#: heading by itself ties with the contents page (0.766 vs 0.759).
_ACCRUED_SECTION_ANCHOR = "accrued interest compensate seller coupon payment date"


#: The DMO formulae paper's notes (page 29): "The ex-dividend date for all
#: gilts is currently the date seven business days before the dividend
#: date." Matches that page alone.
_EX_DIVIDEND_ANCHOR = "ex dividend date gilts seven business days before dividend date"


async def _anchored_chunk_evidence(
    session: AsyncSession, *anchors: str
) -> _ChunkEvidence | None:
    """Evidence for the first chunk found by the first anchor that matches;
    the plain "accrued interest" search is the last resort, so a database
    without the formulae paper still cites the worked-examples PDF."""
    for query in (*anchors, "accrued interest"):
        # "accrued interest" only, not a longer phrase - plainto_tsquery ANDs
        # every word, and a real source page can cover ex-dividend/day-count
        # concepts without using those exact words together on the same page.
        chunks = await search_chunks_by_text(
            session, query_text=query, limit=1, min_rank=_MIN_LEXICAL_MATCH_RANK
        )
        if chunks:
            return await _assemble_chunk_evidence(session, chunks[0])
    return None


async def _document_backed_accrued_reply(session: AsyncSession) -> ResearchAnswer | None:
    """A real, evidence-linked version of _accrued_reply(), citing Section
    Three of the DMO's gilt formulae paper. Not AI-composed (the note's
    "Deterministic convention answer" prefix): the paper's formula extracts
    as scrambled text, and AI composition rebuilt it wrongly as
    "1/ds × t/ds × 1d" (found 2026-12-10), so the formula is written out here.
    """
    evidence = await _anchored_chunk_evidence(session, _ACCRUED_SECTION_ANCHOR)
    if evidence is None:
        return None

    return ResearchAnswer(
        text=_ACCRUED_EXPLANATION_TEXT,
        facts=None,
        citations=[evidence.citation],
        note=_ACCRUED_EXPLANATION_NOTE,
        allowed_output_type=AllowedOutputType.DOCUMENT_EXPLANATION,
        evidence_bundle_id=evidence.bundle_id,
    )


def _accrued_reply() -> ResearchAnswer:
    """Static fallback - used when no real acquired/parsed/rights-permitted
    document evidence exists yet (e.g. a fresh dev database before
    scripts.ingest_methodology_doc/parse_methodology_doc have run)."""
    return ResearchAnswer(
        text=_ACCRUED_EXPLANATION_TEXT,
        facts=None,
        citations=[_DMO_CONVENTION_CITATION],
        note=_ACCRUED_EXPLANATION_NOTE,
        allowed_output_type=AllowedOutputType.DOCUMENT_EXPLANATION,
        evidence_bundle_id=None,
    )


async def _convention_reply(
    session: AsyncSession, *, text: str, note: str, anchor: str
) -> ResearchAnswer:
    """Deterministic convention text, with the DMO document's real
    EvidenceBundle/Citation when the acquired corpus is available (and the
    static DMO formulae citation when it is not). Composition is skipped for
    these answers via the note prefix - see _try_ai_composed_text. anchor
    picks the page that states the convention.
    """
    evidence = await _anchored_chunk_evidence(session, anchor, _ACCRUED_SECTION_ANCHOR)
    return ResearchAnswer(
        text=text,
        facts=None,
        citations=[evidence.citation] if evidence else [_DMO_CONVENTION_CITATION],
        note=note,
        allowed_output_type=AllowedOutputType.DOCUMENT_EXPLANATION,
        evidence_bundle_id=evidence.bundle_id if evidence else None,
    )


async def _day_count_reply(session: AsyncSession) -> ResearchAnswer:
    """The one correct answer to "what day count convention do gilts use?".

    Deliberately not AI-composed: AI composition is what replaced this with
    "30/360" in the 2026-11-02 battery (line 15), so the convention answer
    stays deterministic.
    """
    return await _convention_reply(
        session,
        text=_DAY_COUNT_EXPLANATION_TEXT,
        note=_DAY_COUNT_EXPLANATION_NOTE,
        # Section Three states the 'actual / actual' daycount convention.
        anchor=_ACCRUED_SECTION_ANCHOR,
    )


async def _ex_dividend_reply(session: AsyncSession) -> ResearchAnswer:
    """The one correct answer to "when is a gilt traded ex-dividend?".

    Same reasoning as _day_count_reply: the 2026-11-02 battery's AI
    composition said "the day before settlement" (line 14) instead of the
    DMO's seven-business-day rule, so this reply is not AI-composed.
    """
    return await _convention_reply(
        session,
        text=_EX_DIVIDEND_EXPLANATION_TEXT,
        note=_EX_DIVIDEND_EXPLANATION_NOTE,
        anchor=_EX_DIVIDEND_ANCHOR,
    )


#: Nearest-neighbour vector search always returns *a* closest chunk, even
#: for a query with no real relationship to anything in the corpus -
#: without a cutoff, "hi" confidently "answers" from whatever chunk
#: happens to be least-far-away. Calibrated against real measurements
#: (2026-09-21, gemini-embedding-001 @ 768 dims): irrelevant queries
#: ("hi", "hello", "what's the weather", "thank you", "what's your name",
#: "what stocks should I buy") land at cosine distance 0.49-0.56;
#: genuinely relevant ones ("accrued interest", "redemption yield
#: calculation", a full paraphrased question) land at 0.23-0.33. 0.4 sits
#: in the clear gap between them on every case tested.
#:
#: Re-measured 2026-09-23 after the corpus grew from one document/5
#: chunks to two documents/31 chunks (the GEMM Guidebook added, a
#: genuinely different topic - market structure/dealer obligations, not
#: numeric yield-conversion methodology): the gap held. Relevant queries
#: against EITHER document now land at 0.17-0.29; irrelevant queries at
#: 0.49-0.57. 0.4 still sits cleanly in the middle with room either side
#: - real evidence the threshold generalizes across topics, not just an
#: artifact of the original single-document corpus. Still worth
#: re-measuring again at the next real jump in corpus size/diversity.
_MAX_SEMANTIC_MATCH_DISTANCE = 0.4

#: Real found bug: a worked-examples table page (UK DMO's yldconv.pdf -
#: settlement dates, quasi-coupon dates, decimal yield factors, all packed
#: onto one line per row) dumped verbatim into chat as if it were prose -
#: technically a real excerpt, not fabricated, but unreadable and
#: unprofessional. Calibrated the same way as _MAX_SEMANTIC_MATCH_DISTANCE:
#: measured digit-character density on real chunks (2026-09-24) - genuine
#: prose (GEMM Guidebook, 5 chunks) lands at 0.6%-10.5%; the DMO's own
#: worked-example tables (4 chunks) land at 41.6%-50.9%. 0.2 sits cleanly
#: in the gap.
_MAX_PROSE_DIGIT_RATIO = 0.2

#: Real found bug (2026-09-25): "Lexical AND-matching is its own relevance
#: filter" (this module's own prior assumption, see the comment this
#: replaced) turned out false - plainto_tsquery ANDs on whatever's left
#: after English stopword removal, and a short query can reduce to one
#: common word ("what's your name" -> just "name", "inflation rate" ->
#: "rate"), which then matches ANY chunk containing that word. Two real
#: false positives found live: both questions confidently returned an
#: unrelated GEMM application-form excerpt instead of admitting no match.
#: Calibrated the same way as _MAX_SEMANTIC_MATCH_DISTANCE and
#: _MAX_PROSE_DIGIT_RATIO: measured ts_rank against the real corpus -
#: genuine on-topic matches land at 0.19-0.82; the two real false
#: positives (plus 2 more synthetic bad-query checks) land at 0.002-0.094.
#: 0.15 sits cleanly in the gap.
_MIN_LEXICAL_MATCH_RANK = 0.15

#: The Guidebook's own section heading, used as the retrieval anchor when a
#: market-structure question's real words can't clear _MIN_LEXICAL_MATCH_RANK
#: on their own. Real case found live (2026-10-15, 100-query sweep):
#: "what is the DMO?" reduces through plainto_tsquery to just 'dmo', a token
#: so common in this corpus that every match ranks ~0.097 - below the 0.15
#: bar - so the honest "we don't cover this" reply was returned even though
#: the Guidebook *is* "a guide to the roles of the DMO and Primary
#: Dealers". Semantic search doesn't rescue it either: the nearest chunk
#: sits at cosine distance 0.419, just past _MAX_SEMANTIC_MATCH_DISTANCE,
#: and is an unrelated counterparty-classification page, not a definition.
#: This heading instead ranks page 7 ("This Guidebook sets out the United
#: Kingdom Debt Management Office's (DMO) relationship with ... its primary
#: dealer firms, the GEMMs") at ts_rank 0.88.
_MARKET_STRUCTURE_ANCHOR = "gilt-edged market makers introduction"


#: How many relevant chunks a semantic document search considers. Only one
#: is answered from, but the closest is not always readable: "How does the
#: DMO calculate gilt redemption yields?" ranked yldconv.pdf's worked-example
#: table titled "Calculating nominal redemption yields" first, so the reply
#: could only point at a table (found live 2026-12-10).
_CANDIDATE_CHUNKS = 5

#: How much further (cosine distance) than the closest chunk a prose chunk
#: may be and still be preferred over it. Without a bound, production
#: (before the DMO's formulae paper was loaded) skipped four yield tables
#: and answered the yield question from an unrelated GEMM Guidebook page
#: about IT links, and the inflation question from the DMO's postal address
#: (found live 2026-12-10). Measured the same day against the real corpus:
#: relevant prose sits within 0.02 of the closest chunk (or is the closest);
#: unrelated pages behind a run of tables sit 0.045-0.148 further. 0.03
#: sits in the gap.
_MAX_PROSE_PREFERENCE_DISTANCE = 0.03


def _prefer_prose(scored: Sequence[tuple[DocumentChunk, float]]) -> DocumentChunk:
    """The closest chunk that reads as prose, if it is nearly as close as
    the closest chunk of all; otherwise the closest chunk (a table still
    gets the honest "open the citation" reply)."""
    closest, best = scored[0]
    for chunk, distance in scored:
        if distance - best > _MAX_PROSE_PREFERENCE_DISTANCE:
            break
        if not _looks_like_a_data_table(chunk.text_content.strip()):
            return chunk
    return closest


def _looks_like_a_data_table(text: str) -> bool:
    nonspace = [ch for ch in text if not ch.isspace()]
    if not nonspace:
        return False
    digit_ratio = sum(ch.isdigit() for ch in nonspace) / len(nonspace)
    return digit_ratio > _MAX_PROSE_DIGIT_RATIO


async def _excerpt_answer(
    session: AsyncSession, query_text: str, chunk: DocumentChunk
) -> ResearchAnswer | None:
    """Render one retrieved chunk as the honest "I don't have live
    reconciled data, but <document> covers it" answer - the shared tail of
    every document-search branch, so a chunk found against the caller's own
    words and one found through a retrieval anchor render identically.
    """
    evidence = await _assemble_chunk_evidence(session, chunk)
    if evidence is None:
        return None

    excerpt = chunk.text_content.strip()
    if _looks_like_a_data_table(excerpt):
        page_ref = f", page {chunk.page_start}" if chunk.page_start is not None else ""
        body = (
            f"I don't have live reconciled data on this, but the closest match I found "
            f"is a data table in {evidence.document.title}{page_ref} — not something I "
            f"can read out cleanly here. Open the citation below to view it directly."
        )
    else:
        body = (
            f"I don't have live reconciled data on this, but {evidence.document.title} "
            f"covers it:\n\n{excerpt}"
        )

    return ResearchAnswer(
        text=f'You asked: "{query_text}"\n\n{body}',
        facts=None,
        citations=[evidence.citation],
        note=_RAW_EXCERPT_NOTE,
        allowed_output_type=AllowedOutputType.DOCUMENT_EXPLANATION,
        evidence_bundle_id=evidence.bundle_id,
    )


async def _document_backed_fallback_reply(
    session: AsyncSession, query_text: str, http: httpx.AsyncClient | None
) -> ResearchAnswer | None:
    """The catch-all branch's last real chance before giving up with
    _default_reply: tries the actual document corpus against the caller's
    real query (not a fixed topic phrase like the accrued-interest
    branch), semantic search first - this is exactly the case semantic
    retrieval earns its keep for, an open-ended paraphrased question that
    a fixed intent pattern was never going to match - then lexical if no
    Gemini key is configured, the embedding call itself fails, or nothing
    semantic clears the relevance bar. Neither retrieval mode failing is a
    request failure, just "no answer found", same as any other
    empty-evidence path in this module.
    """
    settings = get_settings()
    scored: list[tuple[DocumentChunk, float]] = []
    if http is not None and settings.gemini_api_key:
        try:
            scored = await search_scored_chunks_by_semantic_query(
                session,
                query_text=query_text,
                http=http,
                api_key=settings.gemini_api_key.get_secret_value(),
                limit=_CANDIDATE_CHUNKS,
                max_distance=_MAX_SEMANTIC_MATCH_DISTANCE,
            )
        except GeminiEmbeddingError:
            scored = []
    if scored:
        return await _excerpt_answer(session, query_text, _prefer_prose(scored))

    chunks = await search_chunks_by_text(
        session, query_text=query_text, limit=1, min_rank=_MIN_LEXICAL_MATCH_RANK
    )
    if not chunks:
        return None
    return await _excerpt_answer(session, query_text, chunks[0])


async def _document_backed_market_structure_reply(
    session: AsyncSession, query_text: str, http: httpx.AsyncClient | None
) -> ResearchAnswer | None:
    """Market-structure questions are Guidebook concept questions, so they
    want the same document search - but a short one ("what is the DMO?")
    can reduce to a single, corpus-ubiquitous token that no relevance
    ordering can lift over the bar. When the caller's own words find
    nothing, re-run the lexical search against the Guidebook's own section
    heading (see _MARKET_STRUCTURE_ANCHOR) rather than returning "no data"
    about a topic the corpus demonstrably covers. The caller's real query is
    still what gets echoed back.
    """
    answer = await _document_backed_fallback_reply(session, query_text, http)
    if answer is not None:
        return answer
    chunks = await search_chunks_by_text(
        session,
        query_text=_MARKET_STRUCTURE_ANCHOR,
        limit=1,
        min_rank=_MIN_LEXICAL_MATCH_RANK,
    )
    if not chunks:
        return None
    return await _excerpt_answer(session, query_text, chunks[0])


@dataclass(frozen=True)
class _ReplayCurve:
    """One sovereign curve a chat replay can rebuild (plan item 2.5)."""

    name: str
    tenors: Sequence[tuple[Any, str]]
    subject_id: Callable[[Any], uuid.UUID]
    metric_id: str
    value_key: str
    rights_code: str
    source_label: str
    source_url: str


def _uk_replay_curve() -> _ReplayCurve:
    return _ReplayCurve(
        name="UK nominal gilt spot curve",
        tenors=_BENCHMARK_TENORS,
        subject_id=curve_point_subject_id,
        metric_id=METRIC_UK_GILT_NOMINAL_SPOT_CURVE,
        value_key="spot_rate_pct",
        rights_code="boe.yield-curve",
        source_label="Bank of England — daily nominal gilt spot curve",
        source_url="https://www.bankofengland.co.uk/statistics/yield-curves",
    )


def _us_replay_curve() -> _ReplayCurve:
    return _ReplayCurve(
        name="US Treasury par yield curve",
        tenors=_TREASURY_BENCHMARK_TENORS,
        subject_id=treasury_curve_point_subject_id,
        metric_id=METRIC_US_TREASURY_PAR_YIELD_CURVE,
        value_key="par_yield_pct",
        rights_code="treasury.yield-curve",
        source_label="U.S. Department of the Treasury — Daily Par Yield Curve Rates",
        source_url="https://home.treasury.gov/resource-center/data-chart-center/interest-rates/",
    )

#: How many effective dates before the cutoff a replay looks back through
#: for one it can show - enough to step over a weekend and a holiday.
_REPLAY_LOOKBACK_DATES = 7

_REPLAY_GAP_WORDING = {
    replay.NO_VALUE: "no value held",
    replay.NOT_RECORDED: "not yet recorded by Talvrin by the cutoff",
    replay.NOT_PUBLISHED: "published after the cutoff",
    replay.UNKNOWN_VINTAGE: (
        "held, but nothing shows it was public by the cutoff (unknown vintage)"
    ),
}

_REPLAY_BASIS_WORDING = {
    replay.STATED: "the publication time the source states",
    replay.SOURCE_CHANGED_BY: (
        "the source file's last-change time - it states no publication time, so this "
        "is a 'no later than', not the moment it was first published"
    ),
    replay.FETCHED_BY: (
        "when Talvrin fetched it - the source states no publication time, so this is "
        "a 'no later than', not the moment it was first published"
    ),
}


def _utc_minute(moment: dt.datetime) -> str:
    return moment.astimezone(dt.UTC).strftime("%Y-%m-%d %H:%M UTC")


async def _replay_effective_dates(
    session: AsyncSession, curve: _ReplayCurve, cutoff_date: dt.date
) -> list[dt.date]:
    """The curve's newest effective dates on or before the cutoff date."""
    day_start = func.lower(AcceptedFact.valid_range)
    next_day = dt.datetime.combine(cutoff_date + dt.timedelta(days=1), dt.time.min, tzinfo=dt.UTC)
    starts = (
        await session.execute(
            select(day_start)
            .where(
                AcceptedFact.subject_id.in_([curve.subject_id(t) for t, _ in curve.tenors]),
                AcceptedFact.metric_id == curve.metric_id,
                AcceptedFact.status != "REVOKED",
                day_start < next_day,
            )
            .group_by(day_start)
            .order_by(day_start.desc())
            .limit(_REPLAY_LOOKBACK_DATES)
        )
    ).scalars()
    return [start.date() for start in starts]


async def _replay_curve_reply(
    session: AsyncSession, curve: _ReplayCurve, *, mode: str, cutoff_date: dt.date
) -> ResearchAnswer:
    """Rebuilds a sovereign curve as it stood at the end of a past day
    (plan item 2.5, INT-03.4), under the interpretation the question asked
    for - market replay (what was public by then) or system replay (what
    Talvrin had recorded by then) - through market/replay.py, and says
    which time it cut on. One effective date for the whole curve: the
    newest one with a value in the replay. A newer date left out, and a
    tenor with no value on the date shown, are named with the reason -
    never filled from another date.
    """
    if not await _display_allowed(session, curve.rights_code):
        # Not _default_reply: that quotes its argument back as the user's own
        # words (2026-12-25 E2E, D4).
        return ResearchAnswer(
            text=f"The {curve.name} cannot be shown: its source may not be displayed here.",
            facts=None,
            citations=[],
            note=None,
            allowed_output_type=AllowedOutputType.NEUTRAL_EDUCATION,
            evidence_bundle_id=None,
        )

    cutoff = dt.datetime.combine(cutoff_date, dt.time.max, tzinfo=dt.UTC)
    left_out: list[tuple[str, str]] = []
    shown: list[tuple[str, replay.ReplayValue]] = []
    gaps: dict[str, list[str]] = {}
    effective: dt.date | None = None
    for day in await _replay_effective_dates(session, curve, cutoff_date):
        results = [
            (
                label,
                await replay.replay_value(
                    session,
                    subject_id=curve.subject_id(tenor),
                    metric_id=curve.metric_id,
                    effective_on=day,
                    cutoff=cutoff,
                    mode=mode,
                ),
            )
            for tenor, label in curve.tenors
        ]
        values = [(label, r) for label, r in results if isinstance(r, replay.ReplayValue)]
        missing = [(label, r) for label, r in results if isinstance(r, replay.ReplayGap)]
        if not values:
            reasons = sorted({r.reason for _, r in missing if r.reason != replay.NO_VALUE})
            if reasons:
                left_out.append(
                    (day.isoformat(), "; ".join(_REPLAY_GAP_WORDING[r] for r in reasons))
                )
            continue
        effective, shown = day, values
        for label, gap in missing:
            gaps.setdefault(_REPLAY_GAP_WORDING[gap.reason], []).append(label)
        break

    if effective is None:
        if not left_out:
            # Never _default_reply here: it would quote a curve name back as
            # if the user had typed it (2026-12-25 E2E, D4).
            return ResearchAnswer(
                text=(
                    f"Talvrin holds no {curve.name} value for any date up to {cutoff_date}, "
                    "so there is nothing to replay."
                ),
                facts=None,
                citations=[],
                note=None,
                allowed_output_type=AllowedOutputType.NEUTRAL_EDUCATION,
                evidence_bundle_id=None,
            )
        return ResearchAnswer(
            text=(
                f"Nothing from the {curve.name} can be shown "
                + (
                    f"as public by the end of {cutoff_date} (UTC). "
                    if mode == replay.MARKET
                    else f"as recorded by Talvrin by the end of {cutoff_date} (UTC). "
                )
                + "Talvrin holds values for these dates, but none of them is in this replay: "
                + "; ".join(f"{d}: {why}" for d, why in left_out)
                + "."
            ),
            facts=None,
            citations=[],
            note=None,
            allowed_output_type=AllowedOutputType.NEUTRAL_EDUCATION,
            evidence_bundle_id=None,
        )

    bundle = EvidenceBundle(
        purpose_type="FACTUAL_EXPLANATION",
        knowledge_time=dt.datetime.now(dt.UTC),
        status="ASSEMBLING",
    )
    session.add(bundle)
    await session.flush()
    for _, value in shown:
        session.add(
            EvidenceMember(
                evidence_bundle_id=bundle.id, kind="FACT", accepted_fact_id=value.fact.id
            )
        )

    rows = [(label, f"{value.fact.value[curve.value_key]}%") for label, value in shown]
    rows.append(("Effective date", effective.isoformat()))
    if mode == replay.MARKET:
        latest = max((v.times for _, v in shown), key=lambda t: t.public_by or cutoff)
        assert latest.public_by is not None and latest.public_basis is not None
        bases = sorted({v.times.public_basis or "" for _, v in shown})
        rows.append(("Cut on", f"source publication time, end of {cutoff_date} (UTC)"))
        rows.append(("Public no later than", _utc_minute(latest.public_by)))
        answer_text = (
            f"What was public by the end of {cutoff_date} (UTC): the {curve.name} effective "
            f"{effective}. This replay is cut on when each value became public, from "
            + " and ".join(_REPLAY_BASIS_WORDING[b] for b in bases)
            + f". The latest value shown was public no later than {_utc_minute(latest.public_by)}."
        )
        title = f"{curve.name} public by {cutoff_date}"
        meta = f"Effective {effective}; public by the end of {cutoff_date}"
    else:
        first = min(v.times.recorded_at for _, v in shown)
        last = max(v.times.recorded_at for _, v in shown)
        rows.append(("Cut on", f"Talvrin's recorded time, end of {cutoff_date} (UTC)"))
        rows.append(("Recorded by Talvrin", _utc_minute(last)))
        answer_text = (
            f"As Talvrin knew by the end of {cutoff_date} (UTC), here is the {curve.name} — "
            f"effective {effective} (first recorded {_utc_minute(first)}). This replay is cut "
            "on when Talvrin recorded each value, not when the source published it, and is "
            "not today's possibly since-revised state."
        )
        title = f"{curve.name} as known by {cutoff_date}"
        meta = f"Effective {effective}; known to Talvrin by the end of {cutoff_date}"
    for why, labels in gaps.items():
        rows.append((f"Not shown: {', '.join(labels)}", why))
    for left_day, why in left_out:
        rows.append((f"Left out: {left_day}", why))
    if gaps or left_out:
        answer_text += " Values not in this replay are named in the table with the reason."

    return ResearchAnswer(
        text=answer_text,
        facts=FactTable(title=title, rows=rows),
        citations=[
            Citation(
                label=f"{curve.source_label} (historical replay)",
                meta=meta,
                pill="SOURCE",
                kind="doc",
                url=curve.source_url,
            )
        ],
        note=(
            "A replay of a past state, not a live quote: a value or correction that became "
            f"{'public' if mode == replay.MARKET else 'known'} after the cutoff is left out, "
            "and nothing is filled in from another date."
        ),
        allowed_output_type=AllowedOutputType.FACTUAL_EVIDENCE,
        evidence_bundle_id=bundle.id,
    )


async def _historical_inventory_reply(session: AsyncSession, as_of_date: dt.date) -> ResearchAnswer:
    """Bare "what did Talvrin know on <date>" with no specific subject
    named — a point-in-time inventory of what Talvrin's fact store held,
    grouped by subject_type/metric_id, since there's no single subject to
    reconstruct a full value for in the first place. Matches the
    acceptance test's own literal phrasing: "What did Talvrin know on 15
    September 2026?" names no subject at all.
    """
    knowledge_cutoff = dt.datetime.combine(as_of_date, dt.time.max, tzinfo=dt.UTC)
    facts = (
        (
            await session.execute(
                select(AcceptedFact).where(
                    AcceptedFact.knowledge_range.contains(knowledge_cutoff)
                )
            )
        )
        .scalars()
        .all()
    )

    if not facts:
        return _default_reply(f"what Talvrin knew on {as_of_date.isoformat()}")

    groups: dict[tuple[str, str], list[AcceptedFact]] = {}
    for fact in facts:
        groups.setdefault((fact.subject_type, fact.metric_id), []).append(fact)

    rows = [
        (f"{subject_type} / {metric_id}", f"{len(group)} subject(s) known")
        for (subject_type, metric_id), group in sorted(groups.items())
    ]

    bundle = EvidenceBundle(
        purpose_type="FACTUAL_EXPLANATION",
        knowledge_time=dt.datetime.now(dt.UTC),
        status="ASSEMBLING",
    )
    session.add(bundle)
    await session.flush()
    for group in groups.values():
        # One representative fact per group is enough to make the
        # inventory row auditable - a single curve group alone can hold
        # 14+ individual tenor facts, not all of which need their own
        # evidence-member row just to prove the group itself is real.
        session.add(
            EvidenceMember(
                evidence_bundle_id=bundle.id, kind="FACT", accepted_fact_id=group[0].id
            )
        )

    return ResearchAnswer(
        text=(
            f"As of the end of {as_of_date.isoformat()}, Talvrin's accepted-fact store held "
            "the following, reconstructed from each fact's own knowledge_range (when it was "
            "ingested, independent of any later correction):"
        ),
        facts=FactTable(title=f"What Talvrin knew on {as_of_date.isoformat()}", rows=rows),
        citations=[
            Citation(
                label="Talvrin accepted-fact store — historical knowledge-time reconstruction",
                meta=f"As known by the end of {as_of_date.isoformat()}",
                pill="SOURCE",
                kind="link",
            )
        ],
        note=(
            "This lists what had been accepted into Talvrin's fact store by this date — ask "
            'about a specific subject (e.g. "what was the UK yield curve on this date") for '
            "its full reconstructed value."
        ),
        allowed_output_type=AllowedOutputType.FACTUAL_EVIDENCE,
        evidence_bundle_id=bundle.id,
    )


#: Words that frame a replay question rather than name its topic - left
#: out of the document search, since plainto_tsquery ANDs every word.
_REPLAY_FRAMING_PATTERN = re.compile(
    r"\b(?:what|did|does|was|were|is|talvrin|you|know|known|knew|public|publicly|available"
    r"|published|publish|by|on|as|of|at|about|the|end|regarding|say|said)\b|[?.,!]",
    re.I,
)


def _replay_topic(query_text: str) -> str:
    """The topic words of a replay question, with its dates and framing
    removed ("what was public by 15 January 2026 about accrued interest"
    -> "accrued interest")."""
    text_ = query_text
    for pattern in (_ISO_DATE_PATTERN, _DAY_MONTH_YEAR_PATTERN, _MONTH_DAY_YEAR_PATTERN):
        text_ = pattern.sub(" ", text_)
    return " ".join(_REPLAY_FRAMING_PATTERN.sub(" ", text_).split())


#: Words that only name a sovereign curve or market, so a replay question
#: made of nothing else asks for the curve itself.
_REPLAY_CURVE_WORDS = re.compile(
    r"\b(?:uk|us|u\.s\.|united|kingdom|states|british|american|government|gilts?|treasury"
    r"|treasuries|nominal|spot|par|yields?|curves?|rates?|interest|market|markets|bank"
    r"|england|boe|bonds?|show|me|tell|data|values?|figures?|levels?|in|for|and|a|an"
    r"|then|that|day|date|time|which|how|much|looked|look|like|stood|stand|were|was)\b",
    re.I,
)


def _replay_topic_beyond_curves(query_text: str) -> bool:
    """True when a replay question's topic has words beyond naming a
    curve ("formulae for calculating gilt prices" - not "UK gilts")."""
    return bool(_REPLAY_CURVE_WORDS.sub(" ", _replay_topic(query_text)).split())


async def _replay_chunks(
    session: AsyncSession,
    topic: str,
    http: httpx.AsyncClient | None,
    *,
    public_by: dt.datetime | None = None,
    recorded_by: dt.datetime | None = None,
) -> DocumentChunk | None:
    """The best chunk on the topic among the document versions in the
    replay - the same semantic-then-lexical search as the live fallback,
    cut to the replay (queries._cut) so a later document never enters it."""
    settings = get_settings()
    if http is not None and settings.gemini_api_key:
        try:
            scored = await search_scored_chunks_by_semantic_query(
                session,
                query_text=topic,
                http=http,
                api_key=settings.gemini_api_key.get_secret_value(),
                limit=_CANDIDATE_CHUNKS,
                max_distance=_MAX_SEMANTIC_MATCH_DISTANCE,
                public_by=public_by,
                recorded_by=recorded_by,
            )
        except GeminiEmbeddingError:
            scored = []
        if scored:
            return _prefer_prose(scored)
    chunks = await search_chunks_by_text(
        session,
        query_text=topic,
        limit=1,
        min_rank=_MIN_LEXICAL_MATCH_RANK,
        public_by=public_by,
        recorded_by=recorded_by,
    )
    return chunks[0] if chunks else None


async def _document_replay_reply(
    session: AsyncSession,
    query_text: str,
    *,
    mode: str,
    cutoff_date: dt.date,
    http: httpx.AsyncClient | None,
) -> ResearchAnswer | None:
    """A past-dated question about a document topic (plan item 2.5,
    IX-08, AT06): answered only from document versions in the replay at
    the end of the cutoff day - public by then (market) or fetched by
    Talvrin by then (system). A version published later never enters the
    evidence or the text, whatever its reporting period; when one exists
    the answer says only that a later document was left out. None when
    the question names no topic or nothing on it is held at all."""
    topic = _replay_topic(query_text)
    if not topic:
        return None
    cutoff = dt.datetime.combine(cutoff_date, dt.time.max, tzinfo=dt.UTC)
    market = mode == replay.MARKET
    chunk = await _replay_chunks(
        session,
        topic,
        http,
        public_by=cutoff if market else None,
        recorded_by=None if market else cutoff,
    )
    cut_wording = (
        f"public by the end of {cutoff_date} (UTC)"
        if market
        else f"recorded by Talvrin by the end of {cutoff_date} (UTC)"
    )
    if chunk is None:
        if await _replay_chunks(session, topic, http) is None:
            return None
        return ResearchAnswer(
            text=(
                f'You asked: "{query_text}"\n\nNo document Talvrin holds on this was '
                f"{cut_wording}. A document on it that came later is left out of this "
                "replay, so nothing from it is shown."
            ),
            facts=None,
            citations=[],
            note=None,
            allowed_output_type=AllowedOutputType.NEUTRAL_EDUCATION,
            evidence_bundle_id=None,
        )

    evidence = await _assemble_chunk_evidence(session, chunk)
    parsed = await session.get(ParsedDocumentVersion, chunk.parsed_document_version_id)
    version = await session.get(DocumentVersion, parsed.document_version_id) if parsed else None
    if evidence is None or version is None:
        return None
    artifact = await session.get(SourceArtifact, version.source_artifact_id)
    if market:
        changed = artifact.source_modified_at if artifact is not None else None
        if version.published_at is not None:
            when = f"published {_utc_minute(version.published_at)}, as the source states"
        elif changed is not None and changed < version.retrieved_at:
            when = (
                f"public no later than {_utc_minute(changed)} (the source file's last "
                "change - it states no publication time)"
            )
        else:
            when = (
                f"public no later than {_utc_minute(version.retrieved_at)} (Talvrin's "
                "fetch - the source states no publication time)"
            )
        cut_on = "This replay is cut on when each document became public."
    else:
        when = f"fetched by Talvrin {_utc_minute(version.retrieved_at)}"
        cut_on = (
            "This replay is cut on when Talvrin fetched each document, not when the "
            "source published it."
        )
    excerpt = chunk.text_content.strip()
    body = (
        f"From documents {cut_wording}: {evidence.document.title} ({when}) covers it. "
        f"{cut_on} Documents that came later are left out.\n\n{excerpt}"
    )
    return ResearchAnswer(
        text=f'You asked: "{query_text}"\n\n{body}',
        facts=None,
        citations=[evidence.citation],
        note=_RAW_EXCERPT_NOTE,
        allowed_output_type=AllowedOutputType.DOCUMENT_EXPLANATION,
        evidence_bundle_id=evidence.bundle_id,
    )


def _market_replay_scope_reply(cutoff_date: dt.date) -> ResearchAnswer:
    """Market replay asked with no series named: say which ones it covers
    rather than guess one."""
    return ResearchAnswer(
        text=(
            f"To replay what was public by the end of {cutoff_date}, name the series: "
            "market replay currently covers the US Treasury par yield curve and the UK "
            f'gilt spot curve - for example "what was public on the US Treasury curve by '
            f'{cutoff_date}". To see what Talvrin itself had recorded by then, ask "what '
            f'did Talvrin know on {cutoff_date}".'
        ),
        facts=None,
        citations=[],
        note=None,
        allowed_output_type=AllowedOutputType.NEUTRAL_EDUCATION,
        evidence_bundle_id=None,
    )


async def _historical_reply(
    session: AsyncSession,
    query_text: str,
    as_of_date: dt.date,
    http: httpx.AsyncClient | None = None,
) -> ResearchAnswer:
    """Routes a recognised historical question to the specific subject it
    names (reusing the same keyword detectors the "live" branches use), or
    to a general point-in-time inventory when no specific subject is named.
    """
    public = _asks_what_was_public(query_text)
    if not public and not _asks_what_was_known(query_text):
        # "the yield curve as of 2 June 2026" asks what the market showed
        # that day, not what Talvrin had recorded by then - only the
        # explicit "what did Talvrin know" wording means the latter.
        on_date = _mentioned_market_date(query_text) or as_of_date
        if _mentions_treasury(query_text):
            return await _treasury_yield_curve_reply(session, query_text, on_date=on_date)
        if _mentions_yield_curve(query_text):
            return await _yield_curve_reply(session, query_text, on_date=on_date)
    mode = replay.MARKET if public else replay.SYSTEM
    if _replay_topic_beyond_curves(query_text):
        # "What was public by 1 June 2024 about formulae for calculating gilt
        # prices from yields?" asks about a document topic that happens to
        # name gilts - it went to the gilt curve (2026-12-25 E2E, D4).
        document = await _document_replay_reply(
            session, query_text, mode=mode, cutoff_date=as_of_date, http=http
        )
        if document is not None:
            return document
    if _mentions_treasury(query_text):
        return await _replay_curve_reply(
            session, _us_replay_curve(), mode=mode, cutoff_date=as_of_date
        )
    if _mentions_yield_curve(query_text) or _mentions_gilt(query_text):
        return await _replay_curve_reply(
            session, _uk_replay_curve(), mode=mode, cutoff_date=as_of_date
        )
    document = await _document_replay_reply(
        session, query_text, mode=mode, cutoff_date=as_of_date, http=http
    )
    if document is not None:
        return document
    if public:
        return _market_replay_scope_reply(as_of_date)
    return await _historical_inventory_reply(session, as_of_date)


async def _change_detection_curve_reply(
    session: AsyncSession,
    *,
    metric_id: str,
    benchmark_tenors: list[tuple[Any, str]],
    subject_id_fn: Callable[[Any], uuid.UUID],
    rights_profile_code: str,
    curve_label: str,
    citation_label: str,
    citation_url: str,
) -> ResearchAnswer:
    """Scans every benchmark tenor for a real before/after pair (a
    correction, or the latest two real-world periods — see
    change_detection.detect_change's own docstring for which), then
    classifies each one's materiality with a fixed, deterministic
    threshold (materiality.py) — no AI model call anywhere in this
    function, matching the roadmap's own "works independently of the
    LLM" requirement.
    """
    if not await _display_allowed(session, rights_profile_code):
        return _default_reply(f"what changed in the {curve_label}")

    changed: list[tuple[str, DetectedChange]] = []
    for tenor_key, label in benchmark_tenors:
        result = await detect_change(
            session, subject_id=subject_id_fn(tenor_key), metric_id=metric_id
        )
        if isinstance(result, DetectedChange) and result.old_value != result.new_value:
            changed.append((label, result))

    if not changed:
        return ResearchAnswer(
            text=(
                f"No recorded change in the {curve_label} — every tenor's latest recorded "
                "value matches the one before it."
            ),
            facts=None, citations=[], note=None,
            allowed_output_type=AllowedOutputType.FACTUAL_EVIDENCE, evidence_bundle_id=None,
        )

    material = [(label, c) for label, c in changed if c.is_material]

    bundle = EvidenceBundle(
        purpose_type="FACTUAL_EXPLANATION", knowledge_time=dt.datetime.now(dt.UTC),
        status="ASSEMBLING",
    )
    session.add(bundle)
    await session.flush()
    rows: list[tuple[str, str]] = []
    lines: list[str] = []
    for label, change in changed:
        session.add(
            EvidenceMember(evidence_bundle_id=bundle.id, kind="FACT", accepted_fact_id=change.old_fact_id)
        )
        session.add(
            EvidenceMember(evidence_bundle_id=bundle.id, kind="FACT", accepted_fact_id=change.new_fact_id)
        )
        rows.append((label, f"{'MATERIAL' if change.is_material else 'noise'}: {change.explanation}"))
        lines.append(f"• {label}: {change.explanation}")

    summary = (
        f"{len(material)} of {len(changed)} changed tenor(s) crossed the materiality threshold."
        if material
        else f"{len(changed)} tenor(s) changed, but none crossed the materiality threshold — "
        "likely normal day-to-day noise."
    )

    return ResearchAnswer(
        text=f"What changed in the {curve_label}:\n\n" + "\n".join(lines) + f"\n\n{summary}",
        facts=FactTable(title=f"{curve_label} — before vs after", rows=rows),
        citations=[
            Citation(
                label=citation_label, meta=None, pill="SOURCE", kind="doc", url=citation_url
            )
        ],
        note=(
            "Materiality is classified by a fixed, deterministic threshold per metric — "
            "no AI model is involved in this comparison."
        ),
        allowed_output_type=AllowedOutputType.FACTUAL_EVIDENCE,
        evidence_bundle_id=bundle.id,
    )


async def _change_detection_single_reply(
    session: AsyncSession,
    *,
    subject_id: uuid.UUID,
    metric_id: str,
    rights_profile_code: str,
    subject_label: str,
    display_field: str,
    citation_label: str,
    citation_url: str | None,
) -> ResearchAnswer:
    """The single-subject equivalent of _change_detection_curve_reply - one
    subject_id, not a scan over many tenors.
    """
    if not await _display_allowed(session, rights_profile_code):
        return _default_reply(f"what changed for {subject_label}")

    result = await detect_change(session, subject_id=subject_id, metric_id=metric_id)
    if isinstance(result, NoChangeDetected):
        return ResearchAnswer(
            text=f"No recorded change for {subject_label}: {result.reason}.",
            facts=None, citations=[], note=None,
            allowed_output_type=AllowedOutputType.FACTUAL_EVIDENCE, evidence_bundle_id=None,
        )
    if result.old_value == result.new_value:
        return ResearchAnswer(
            text=(
                f"No recorded change for {subject_label} — the latest recorded value "
                "matches the one before it."
            ),
            facts=None, citations=[], note=None,
            allowed_output_type=AllowedOutputType.FACTUAL_EVIDENCE, evidence_bundle_id=None,
        )

    bundle = EvidenceBundle(
        purpose_type="FACTUAL_EXPLANATION", knowledge_time=dt.datetime.now(dt.UTC),
        status="ASSEMBLING",
    )
    session.add(bundle)
    await session.flush()
    session.add(
        EvidenceMember(evidence_bundle_id=bundle.id, kind="FACT", accepted_fact_id=result.old_fact_id)
    )
    session.add(
        EvidenceMember(evidence_bundle_id=bundle.id, kind="FACT", accepted_fact_id=result.new_fact_id)
    )

    rows = [
        ("Before", str(result.old_value.get(display_field))),
        ("After", str(result.new_value.get(display_field))),
        ("Material?", "Yes" if result.is_material else "No"),
    ]

    return ResearchAnswer(
        text=f"What changed for {subject_label}:\n\n{result.explanation}",
        facts=FactTable(title=f"{subject_label} — before vs after", rows=rows),
        citations=[
            Citation(
                label=citation_label, meta=None, pill="SOURCE", kind="doc", url=citation_url
            )
        ],
        note=(
            "Materiality is classified by a fixed, deterministic threshold — no AI model "
            "is involved in this comparison."
        ),
        allowed_output_type=AllowedOutputType.FACTUAL_EVIDENCE,
        evidence_bundle_id=bundle.id,
    )


async def _change_detection_reply(session: AsyncSession, query_text: str) -> ResearchAnswer:
    """Routes a recognised "what changed" question to the specific subject
    it names, reusing the same keyword detectors the "live" and historical
    branches already use. Scope decision: covers the market-wide subjects
    (both yield curves, FX, macro) — a specific gilt/equity instrument's
    own before/after is a natural, well-scoped follow-up (it would reuse
    this same detect_change core), not yet wired into this dispatcher.
    """
    if _mentions_treasury(query_text):
        return await _change_detection_curve_reply(
            session,
            metric_id=METRIC_US_TREASURY_PAR_YIELD_CURVE,
            benchmark_tenors=_TREASURY_BENCHMARK_TENORS,
            subject_id_fn=treasury_curve_point_subject_id,
            rights_profile_code="treasury.yield-curve",
            curve_label="US Treasury par yield curve",
            citation_label="U.S. Department of the Treasury — Daily Par Yield Curve Rates",
            citation_url="https://home.treasury.gov/resource-center/data-chart-center/interest-rates/",
        )
    if _mentions_yield_curve(query_text) or _mentions_gilt(query_text):
        return await _change_detection_curve_reply(
            session,
            metric_id=METRIC_UK_GILT_NOMINAL_SPOT_CURVE,
            benchmark_tenors=_BENCHMARK_TENORS,
            subject_id_fn=curve_point_subject_id,
            rights_profile_code="boe.yield-curve",
            curve_label="UK nominal gilt spot curve",
            citation_label="Bank of England — daily nominal gilt spot curve",
            citation_url="https://www.bankofengland.co.uk/statistics/yield-curves",
        )
    if _mentions_fx(query_text):
        return await _change_detection_single_reply(
            session,
            subject_id=fx_pair_subject_id("GBP", "USD"),
            metric_id=METRIC_FX_SPOT_RATE,
            rights_profile_code="frankfurter.fx",
            subject_label="GBP/USD exchange rate",
            display_field="rate",
            citation_label="Frankfurter — ECB-blended exchange rates",
            citation_url="https://www.frankfurter.app/",
        )
    if (macro_match := _mentioned_macro_series(query_text)) is not None:
        metric_id, country = macro_match
        series, _fact = await _macro_series_with_data(session, metric_id, country)
        return await _change_detection_single_reply(
            session,
            subject_id=series.subject_id,
            metric_id=metric_id,
            rights_profile_code="dbnomics.macro",
            subject_label=f"{_MACRO_COUNTRY_LABELS[country]} {series.indicator_label}",
            display_field="value",
            citation_label=series.citation_label,
            citation_url=series.citation_url,
        )
    return _default_reply(query_text)


async def _approved_spec_id(session: AsyncSession, code: str) -> uuid.UUID | None:
    spec = (
        await session.execute(
            select(CalculationSpecification).where(
                CalculationSpecification.code == code,
                CalculationSpecification.status == "APPROVED",
            )
        )
    ).scalar_one_or_none()
    return spec.id if spec is not None else None


async def _gilt_treasury_spread_reply(session: AsyncSession, query_text: str) -> ResearchAnswer:
    """Computed synchronously, inline — unlike the job-queued calc specs
    (model-implied price, risk metrics), a spread is a single subtraction
    of two already-published, already-reconciled numbers, cheap enough
    that there's no real latency reason to defer it to a background job.
    """
    tenor_years = _mentioned_spread_tenor(query_text)
    spec_id = await _approved_spec_id(session, "gilt_treasury_spread_v1")
    if spec_id is None:
        return _default_reply(f"UK gilt vs US Treasury {tenor_years}Y spread")

    result = await compute_and_persist_gilt_treasury_spread(
        session, tenor_years=tenor_years, calculation_specification_id=spec_id
    )
    if not isinstance(result, SpreadComputed):
        return ResearchAnswer(
            text=(
                f"I can't compute the {tenor_years}-year UK gilt vs US Treasury spread "
                f"yet: {result.reason}."
            ),
            facts=None, citations=[], note=None,
            allowed_output_type=AllowedOutputType.FACTUAL_EVIDENCE, evidence_bundle_id=None,
        )

    bundle = EvidenceBundle(
        purpose_type="FACTUAL_EXPLANATION", knowledge_time=dt.datetime.now(dt.UTC),
        status="ASSEMBLING",
    )
    session.add(bundle)
    await session.flush()
    session.add(
        EvidenceMember(
            evidence_bundle_id=bundle.id, kind="CALCULATION",
            calculation_result_id=result.calculation_result_id,
        )
    )

    same_date = result.uk_as_of == result.us_as_of
    dates_text = (
        f"both as of {result.uk_as_of.isoformat()}"
        if same_date
        else f"UK as of {result.uk_as_of.isoformat()}, US as of {result.us_as_of.isoformat()}"
    )
    # "higher/lower", not "wider/tighter": this compares two yields, it
    # is not a credit spread widening or tightening.
    direction = "higher" if result.spread_bp >= 0 else "lower"
    return ResearchAnswer(
        text=(
            f"The {tenor_years}-year UK gilt yield was {result.uk_yield_pct:.3f}% and the "
            f"{tenor_years}-year US Treasury yield {result.us_yield_pct:.3f}% ({dates_text}), "
            f"so the UK yield is {abs(result.spread_bp):.2f}bp {direction}."
        ),
        facts=FactTable(
            title=f"{tenor_years}-year UK gilt vs US Treasury spread",
            rows=[
                (f"UK gilt {tenor_years}-year yield", f"{result.uk_yield_pct:.3f}%"),
                (f"US Treasury {tenor_years}-year yield", f"{result.us_yield_pct:.3f}%"),
                ("Spread (percentage points)", f"{result.spread_pct:+.4f}"),
                ("Spread (basis points)", f"{result.spread_bp:+.2f}"),
                ("UK gilt curve as of", result.uk_as_of.isoformat()),
                ("US Treasury curve as of", result.us_as_of.isoformat()),
            ],
        ),
        citations=[
            Citation(
                label="Calculated by Talvrin — UK gilt curve minus US Treasury curve",
                meta="Talvrin's own cross-market comparison, not a published series",
                pill="SOURCE",
                kind="book",
            )
        ],
        note=(
            "A straightforward subtraction of two already-published, reconciled "
            "benchmark yields — no AI model is involved in this calculation. The UK "
            "figure is the Bank of England's zero-coupon (spot) rate and the US figure "
            "is the Treasury's par yield, so the two curves are built differently."
        ),
        allowed_output_type=AllowedOutputType.FACTUAL_EVIDENCE,
        evidence_bundle_id=bundle.id,
    )


async def _holding_period_return_reply(session: AsyncSession, query_text: str) -> ResearchAnswer:
    isin = _mentioned_isin(query_text)
    if isin is None:
        return ResearchAnswer(
            text=(
                "I can work out a holding-period return, but I need to know which gilt — "
                "include its ISIN (e.g. GB0032452392) along with the two dates."
            ),
            facts=None, citations=[], note=None,
            allowed_output_type=AllowedOutputType.NEUTRAL_EDUCATION, evidence_bundle_id=None,
        )

    date_range = _mentioned_date_range(query_text)
    assert date_range is not None  # _mentions_holding_period_return already checked this
    start_date, end_date = date_range

    if not await _display_allowed(session, "uk-dmo.gilts"):
        return _default_reply(f"holding-period return for {isin}")

    resolved = await resolve_instrument_by_isin(session, isin)
    if isinstance(resolved, UnresolvedIdentity):
        return ResearchAnswer(
            text=(
                f"I don't have {isin} in the platform's reference data, so I can't "
                "compute a holding-period return for it."
            ),
            facts=None, citations=[], note=None,
            allowed_output_type=AllowedOutputType.NEUTRAL_EDUCATION, evidence_bundle_id=None,
        )

    spec_id = await _approved_spec_id(session, "gilt_holding_period_return_v1")
    if spec_id is None:
        return _default_reply(f"holding-period return for {isin}")

    result = await compute_and_persist_holding_period_return(
        session, instrument_id=resolved.instrument_id, start_date=start_date, end_date=end_date,
        calculation_specification_id=spec_id,
    )
    if not isinstance(result, HoldingPeriodReturnComputed):
        return ResearchAnswer(
            text=(
                f"I can't compute a holding-period return for {isin} between "
                f"{start_date.isoformat()} and {end_date.isoformat()} yet: {result.reason}. "
                "This calculation only uses real market close prices, never a model estimate."
            ),
            facts=None, citations=[], note=None,
            allowed_output_type=AllowedOutputType.FACTUAL_EVIDENCE, evidence_bundle_id=None,
        )

    bundle = EvidenceBundle(
        purpose_type="FACTUAL_EXPLANATION", knowledge_time=dt.datetime.now(dt.UTC),
        status="ASSEMBLING",
    )
    session.add(bundle)
    await session.flush()
    session.add(
        EvidenceMember(
            evidence_bundle_id=bundle.id, kind="CALCULATION",
            calculation_result_id=result.calculation_result_id,
        )
    )

    return ResearchAnswer(
        text=(
            f"Holding {isin} from {start_date.isoformat()} to {end_date.isoformat()} "
            f"returned {result.holding_period_return_pct:+.2f}% — "
            f"{result.price_return:+.2f} price return plus {result.income_received:.2f} "
            f"in coupon income ({result.coupon_payments_received} payment"
            f"{'s' if result.coupon_payments_received != 1 else ''} received), "
            "on real Tradeweb market close prices at both dates."
        ),
        facts=FactTable(
            title=f"{isin} holding-period return, {start_date.isoformat()} to {end_date.isoformat()}",
            rows=[
                ("Coupon payments received", str(result.coupon_payments_received)),
                ("Income received", f"{result.income_received:.4f}"),
                ("Price return", f"{result.price_return:+.4f}"),
                ("Total return amount", f"{result.total_return_amount:+.4f}"),
                ("Holding-period return", f"{result.holding_period_return_pct:+.2f}%"),
            ],
        ),
        citations=[
            Citation(
                label="Calculated by Talvrin — standard holding-period-return formula",
                meta="Price return + coupon income, over starting dirty price",
                pill="SOURCE",
                kind="book",
            )
        ],
        note=(
            "Both boundary prices are real Tradeweb market close quotes, never a model "
            "estimate — no AI model is involved in this calculation."
        ),
        allowed_output_type=AllowedOutputType.FACTUAL_EVIDENCE,
        evidence_bundle_id=bundle.id,
    )


def _default_reply(query: str) -> ResearchAnswer:
    return ResearchAnswer(
        text=(
            f'You asked: "{query}"\n\n'
            "Talvrin only answers from accepted facts and deterministic "
            "calculations, and doesn't yet have reconciled data covering this "
            "question — currently live: UK gilt terms and model-estimated prices, "
            "the BoE yield curve, the US Treasury par yield curve, GBP/USD "
            "exchange rates, US equity prices, and UK/US macroeconomic indicators."
        ),
        facts=None,
        citations=[],
        note=None,
        allowed_output_type=AllowedOutputType.NEUTRAL_EDUCATION,
        evidence_bundle_id=None,
        fallback=True,
    )


async def _gilt_risk_results(
    session: AsyncSession, instrument_id: uuid.UUID
) -> tuple[CalculationResult | None, CalculationResult | None]:
    """(market-price risk metrics, model-estimate risk metrics) for a gilt,
    each None when its source may not be displayed or it doesn't exist.

    Duration/DV01 from an observed market price wins only when it is at
    least as recent as the model estimate - a months-old market-price
    figure is not better than today's model one (decided 2026-12-08: gilts
    show the labelled model estimate until a gilt price licence). When the
    market one loses, it comes back as None. One rule for the chat's gilt
    answer and the research-run calculate_metric step."""
    risk_metrics_result = None
    if await _display_allowed(session, "talvrin.gilt-risk-metrics"):
        risk_metrics_result = await latest_calculation_result(
            session, subject_id=instrument_id, metric_id=METRIC_GILT_RISK_METRICS
        )
    model_risk_result = None
    if await _display_allowed(session, "boe.yield-curve"):
        model_risk_result = await latest_calculation_result(
            session, subject_id=instrument_id, metric_id=METRIC_GILT_MODEL_RISK_METRICS
        )
    if (
        risk_metrics_result is not None
        and model_risk_result is not None
        and (
            model_risk_result.as_of_date > risk_metrics_result.as_of_date
            or risk_metrics_result.value["outputs"]["calculation_status"]
            not in ("OK", "EX_DIVIDEND")
        )
    ):
        risk_metrics_result = None
    return risk_metrics_result, model_risk_result


async def _display_allowed(session: AsyncSession, rights_profile_code: str) -> bool:
    profile_id = (
        await session.execute(
            select(RightsProfile.id).where(RightsProfile.code == rights_profile_code)
        )
    ).scalar_one_or_none()
    decision = await evaluate_action(session, "display", profile_id)
    return decision is RightsDecision.ALLOW


async def _gilts_maturing_in(
    session: AsyncSession, *, year: int, now: dt.datetime
) -> list[tuple[Instrument, AcceptedFact]]:
    """Every onboarded gilt (scripts.onboard_all_gilts) whose CURRENT
    GILT_REFERENCE_TERMS fact redeems in `year` - deterministic only
    (doctrine: no fuzzy identity matching), and can genuinely return more
    than one row: several real UK gilts often share a maturity year (e.g.
    four different gilts mature in 2027), so the caller must handle that
    as an honest disambiguation request, never pick one silently.
    """
    facts = (
        (
            await session.execute(
                select(AcceptedFact).where(
                    AcceptedFact.subject_type == "INSTRUMENT",
                    AcceptedFact.metric_id == METRIC_GILT_REFERENCE_TERMS,
                    AcceptedFact.status == "ACTIVE",
                    AcceptedFact.valid_range.contains(now),
                    AcceptedFact.value["redemption_date"].astext.startswith(f"{year}-"),
                )
            )
        )
        .scalars()
        .all()
    )
    out: list[tuple[Instrument, AcceptedFact]] = []
    for fact in facts:
        instrument = await session.get(Instrument, fact.subject_id)
        if instrument is not None:
            out.append((instrument, fact))
    return out


async def _isin_for_instrument(session: AsyncSession, instrument_id: uuid.UUID) -> str | None:
    alias = (
        await session.execute(
            select(InstrumentAlias).where(
                InstrumentAlias.instrument_id == instrument_id,
                InstrumentAlias.alias_type == "ISIN",
            )
        )
    ).scalar_one_or_none()
    return alias.alias_value if alias is not None else None


async def _gilt_facts_reply(session: AsyncSession, query_text: str) -> ResearchAnswer:
    if not await _display_allowed(session, "uk-dmo.gilts"):
        return _default_reply("gilt reference facts")

    now = dt.datetime.now(dt.UTC)
    mentioned_year = _mentioned_year(query_text)

    if mentioned_year is not None:
        # A year was named - resolve among every onboarded gilt, not just
        # the original seed instrument (scripts.onboard_all_gilts widened
        # coverage beyond the single 2036 gilt this branch used to assume
        # was the only one that could ever exist).
        matches = await _gilts_maturing_in(session, year=mentioned_year, now=now)
        if not matches:
            return ResearchAnswer(
                text=f"I don't have reconciled data for a gilt maturing in {mentioned_year}.",
                facts=None,
                citations=[],
                note=None,
                allowed_output_type=AllowedOutputType.NEUTRAL_EDUCATION,
                evidence_bundle_id=None,
            )
        if len(matches) > 1:
            isin_by_instrument_id = {
                inst.id: await _isin_for_instrument(session, inst.id) for inst, _ in matches
            }
            # A follow-up reply may repeat back one of the disambiguation
            # options verbatim (its exact instrument_name or ISIN, as shown
            # to the user) - a real bug found via live testing: asking about
            # "2027" then answering "4 1/8% Treasury Gilt 2027" (copied
            # straight from the options just offered) re-triggered the same
            # ambiguous list instead of resolving, because only the year was
            # ever extracted from the query. This is exact substring
            # containment against the canonical name/ISIN, never fuzzy
            # matching (DATA-002: deterministic identity resolution only) -
            # with both sides passed through _normalise_coupon_text first so
            # the three spellings of one coupon compare equal.
            query_normalised = _normalise_coupon_text(query_text)
            narrowed = []
            for inst, fact in matches:
                isin_for_inst = isin_by_instrument_id[inst.id]
                name_normalised = _normalise_coupon_text(str(fact.value["instrument_name"]))
                if name_normalised in query_normalised or (
                    isin_for_inst is not None and isin_for_inst.lower() in query_normalised
                ):
                    narrowed.append((inst, fact))
            if len(narrowed) == 1:
                instrument, reference_fact = narrowed[0]
            else:
                name_parts = [
                    f"{fact.value['instrument_name']} ({isin_by_instrument_id[inst.id]})"
                    for inst, fact in matches
                ]
                names = "; ".join(name_parts)
                return ResearchAnswer(
                    text=(
                        f"More than one gilt matures in {mentioned_year}: {names}. "
                        "Which one did you mean?"
                    ),
                    facts=None,
                    citations=[],
                    note=None,
                    allowed_output_type=AllowedOutputType.NEUTRAL_EDUCATION,
                    evidence_bundle_id=None,
                )
        else:
            instrument, reference_fact = matches[0]
    else:
        # No year named - default to the original seed instrument, the
        # same behavior this branch always had for a generic "tell me
        # about the gilt" ask with nothing to disambiguate by.
        seed_instrument = (
            await session.execute(
                select(Instrument)
                .join(InstrumentAlias, InstrumentAlias.instrument_id == Instrument.id)
                .where(
                    InstrumentAlias.alias_type == "ISIN",
                    InstrumentAlias.alias_value == SEED_GILT_ISIN,
                )
            )
        ).scalar_one_or_none()
        if seed_instrument is None:
            return _default_reply("gilt reference facts")
        seed_fact = await current_accepted_fact_at(
            session, subject_id=seed_instrument.id, metric_id=METRIC_GILT_REFERENCE_TERMS, at=now
        )
        if seed_fact is None:
            return _default_reply("gilt reference facts")
        instrument, reference_fact = seed_instrument, seed_fact

    return await _gilt_reference_reply(
        session, instrument=instrument, reference_fact=reference_fact, now=now
    )


async def _gilt_reference_reply(
    session: AsyncSession,
    *,
    instrument: Instrument,
    reference_fact: AcceptedFact,
    now: dt.datetime,
) -> ResearchAnswer:
    """Render one already-resolved gilt's canonical facts - the shared
    tail of _gilt_facts_reply (keyword/year resolution) and _isin_reply
    (exact ISIN resolution): reference terms always, plus the
    model-implied price, Tradeweb market close and risk metrics whenever
    their own rights profile allows. Identity resolution never happens
    here (DATA-002: it happens once, deterministically, in the caller).
    """
    isin = await _isin_for_instrument(session, instrument.id)
    rows: list[tuple[str, str]] = [
        ("Instrument", reference_fact.value["instrument_name"]),
        ("ISIN", isin or "unknown"),
        ("Coupon", f"{reference_fact.value['coupon_rate']}% semi-annual"),
        ("Maturity", reference_fact.value["redemption_date"]),
        ("Day count", "ACT/ACT (ICMA)"),
        ("Currency", "GBP"),
    ]
    assert reference_fact.knowledge_range.lower is not None  # our own rows always set this
    reference_knowledge_time = reference_fact.knowledge_range.lower
    citations = [
        Citation(
            label="UK DMO — Gilts in Issue",
            meta=f"Accepted fact, knowledge-time {reference_knowledge_time.isoformat()}",
            pill=compute_freshness(
                metric_id=METRIC_GILT_REFERENCE_TERMS,
                knowledge_time=reference_knowledge_time,
                now=now,
            ),
            kind="doc",
            url="https://www.dmo.gov.uk/data/pdfdatareport?reportCode=D1A",
        ),
    ]

    bundle = EvidenceBundle(
        purpose_type="FACTUAL_EXPLANATION", knowledge_time=now, status="ASSEMBLING"
    )
    session.add(bundle)
    await session.flush()
    session.add(
        EvidenceMember(
            evidence_bundle_id=bundle.id, kind="FACT", accepted_fact_id=reference_fact.id
        )
    )

    if await _display_allowed(session, "boe.yield-curve"):
        model_price = await latest_calculation_result(
            session, subject_id=instrument.id, metric_id=METRIC_MODEL_IMPLIED_CLEAN_PRICE
        )
        if model_price is not None:
            rows.append(
                (
                    "Model-implied clean price (estimate)",
                    f"{float(model_price.value['clean_price']):.2f}",
                )
            )
            citations.append(
                Citation(
                    label="Talvrin model estimate — BoE nominal gilt curve",
                    meta=f"As of {model_price.as_of_date.isoformat()} — not a market quote",
                    pill="SOURCE",
                    kind="link",
                    url="https://www.bankofengland.co.uk/statistics/yield-curves",
                )
            )
            session.add(
                EvidenceMember(
                    evidence_bundle_id=bundle.id,
                    kind="CALCULATION",
                    calculation_result_id=model_price.id,
                )
            )

    if await _display_allowed(session, "tradeweb.gilt-prices"):
        market_fact = await latest_accepted_fact(
            session, subject_id=instrument.id, metric_id=METRIC_GILT_MARKET_CLOSE_PRICE
        )
        if market_fact is not None:
            rows.append(
                (
                    "Market close price (Tradeweb — real quote)",
                    f"{float(market_fact.value['clean_price']):.2f}",
                )
            )
            assert market_fact.knowledge_range.lower is not None  # our own rows always set this
            market_knowledge_time = market_fact.knowledge_range.lower
            citations.append(
                Citation(
                    label="Tradeweb Market InSite — gilt closing prices",
                    meta=(
                        f"As of {market_knowledge_time.isoformat()} — a real market "
                        "quote, not a model estimate"
                    ),
                    pill=compute_freshness(
                        metric_id=METRIC_GILT_MARKET_CLOSE_PRICE,
                        knowledge_time=market_knowledge_time,
                        now=now,
                    ),
                    kind="doc",
                )
            )
            session.add(
                EvidenceMember(
                    evidence_bundle_id=bundle.id,
                    kind="FACT",
                    accepted_fact_id=market_fact.id,
                )
            )

    risk_metrics_result, model_risk_result = await _gilt_risk_results(session, instrument.id)
    if risk_metrics_result is None and model_risk_result is not None:
        model_outputs = model_risk_result.value["outputs"]
        rows.append(("Yield (model estimate)", f"{Decimal(model_outputs['yield_pct']):.3f}%"))
        rows.append(
            (
                "Modified duration (model estimate)",
                f"{Decimal(model_outputs['modified_duration']):.2f} yrs",
            )
        )
        rows.append(
            (
                "DV01 (model estimate)",
                f"£{Decimal(model_outputs['dv01']):.4f} per £100 nominal",
            )
        )
        rows.append(
            ("Convexity (model estimate)", f"{Decimal(model_outputs['convexity']):.2f} yr²")
        )
        citations.append(
            Citation(
                label="Talvrin model estimate — duration and DV01 from the BoE-curve model price",
                meta=(
                    f"As of {model_risk_result.as_of_date.isoformat()} — a model estimate, "
                    "not calculated from a market price"
                ),
                pill="SOURCE",
                kind="book",
            )
        )
        session.add(
            EvidenceMember(
                evidence_bundle_id=bundle.id,
                kind="CALCULATION",
                calculation_result_id=model_risk_result.id,
            )
        )
    if risk_metrics_result is not None:
        outputs = risk_metrics_result.value["outputs"]
        # Table 13's suppressed statuses (UNAVAILABLE_FINAL_SETTLEMENT,
        # CALCULATION_UNAVAILABLE) carry zeroed, not real, output
        # values - never display those as if they were genuine numbers.
        if outputs["calculation_status"] in ("OK", "EX_DIVIDEND"):
            rows.append(
                ("Modified duration", f"{Decimal(outputs['modified_duration_full']):.2f} yrs")
            )
            rows.append(("DV01", f"£{Decimal(outputs['dv01_full']):.4f} per £100 nominal"))
            rows.append(("Convexity", f"{Decimal(outputs['convexity_full']):.2f} yr²"))
            if outputs["calculation_status"] == "EX_DIVIDEND":
                rows.append(("Settlement status", "Ex-dividend"))
            citations.append(
                Citation(
                    label="Calculated by Talvrin — TAL-FI-GILT-001 v1.0",
                    meta=(
                        f"As of {risk_metrics_result.as_of_date.isoformat()} — "
                        "derived analytic, not a published market figure"
                    ),
                    pill="SOURCE",
                    kind="book",
                )
            )
            session.add(
                EvidenceMember(
                    evidence_bundle_id=bundle.id,
                    kind="CALCULATION",
                    calculation_result_id=risk_metrics_result.id,
                )
            )

    return ResearchAnswer(
        text=(
            f"Here are the canonical terms for {reference_fact.value['instrument_name']}, "
            "as accepted by the platform. Each value below resolves to a source "
            "observation — open Evidence to trace any of them."
        ),
        facts=FactTable(title="Instrument facts", rows=rows),
        citations=citations,
        note=None,
        allowed_output_type=AllowedOutputType.FACTUAL_EVIDENCE,
        evidence_bundle_id=bundle.id,
    )


#: Titles of the full-list answers (gilts, Treasuries, or both). These are
#: complete deterministic lists, so the AI step must leave them alone: a
#: model summarising a long table drops rows or states a wrong count.
_INVENTORY_TITLE_PREFIX = "Onboarded "


def is_inventory_answer(answer: ResearchAnswer) -> bool:
    return answer.facts is not None and answer.facts.title.startswith(_INVENTORY_TITLE_PREFIX)


def is_macro_answer(answer: ResearchAnswer) -> bool:
    """A macro indicator answer (_macro_reply). Its rule-based sentence
    names the indicator, its period and whether that period is the newest
    published. Composition got this wrong live 2026-12-17: it called the
    UK CPI 12-month rate an index value of 3.6, and dropped "2023 is the
    newest year published" from the US answer."""
    if answer.facts is None or len(answer.facts.rows) < 2:
        return False
    return answer.facts.rows[0][0] == "Country" and answer.facts.rows[1][0] == "Indicator"


def is_scenario_or_hypothesis_answer(answer: ResearchAnswer) -> bool:
    """A yield-shock scenario or a hypothesis outcome. Both are exact,
    conditional results whose sentence states the outcome; composition
    reversed their meaning live (2026-12-25 E2E: "4.98%, which is below the
    4.9% threshold" beside an INCONCLUSIVE outcome; the price change called
    the duration estimate) while the number checks still passed."""
    return any(
        c.label.endswith("(scenario)") or c.label.endswith("hypothesis_test_v1")
        for c in answer.citations
    )


#: Plural labels, in the order a reader expects (shortest term first).
_TREASURY_TYPE_LABELS: list[tuple[str, str]] = [
    ("Bill", "Bills"),
    ("Note", "Notes"),
    ("Bond", "Bonds"),
    ("TIPS", "TIPS (inflation-protected)"),
    ("FRN", "Floating-rate notes"),
]


_TREASURY_TYPE_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("Bill", re.compile(r"\bbills?\b", re.I)),
    ("TIPS", re.compile(r"\btips\b|\binflation[- ]protected\b", re.I)),
    ("FRN", re.compile(r"\bfrns?\b|\bfloating[- ]rate\b", re.I)),
    ("Note", re.compile(r"\bnotes?\b", re.I)),
    ("Bond", re.compile(r"\bbonds?\b", re.I)),
]

def _treasury_type_plural(code: str) -> str:
    """"bills", "notes", but "TIPS" kept as the acronym it is."""
    label = dict(_TREASURY_TYPE_LABELS).get(code, code)
    return label if code == "TIPS" else label.lower()


def _mentioned_treasury_type(text: str) -> str | None:
    for code, pattern in _TREASURY_TYPE_PATTERNS:
        if pattern.search(text):
            return code
    return None


def _maturity_status(maturity: object, today: str) -> str:
    """"outstanding" or "matured" for an ISO maturity/redemption date. A
    security stays in the reference data after it matures (its terms are
    still true), so every list row says which it is - found live 2026-12-14:
    the 0 3/8% 2026 gilt, redeemed 22 October, was listed with no marker."""
    return "outstanding" if str(maturity) >= today else "matured"


def _gilt_count_text(gilt_facts: list[AcceptedFact], today: str) -> str:
    count = len(gilt_facts)
    text = f"{count} UK {'gilt' if count == 1 else 'gilts'}"
    live = sum(
        1
        for fact in gilt_facts
        if _maturity_status(fact.value.get("redemption_date", ""), today) == "outstanding"
    )
    if live != count:
        text += f" ({live} still outstanding)"
    return text


async def _treasury_inventory_reply(session: AsyncSession, query_text: str) -> ResearchAnswer:
    """How many US Treasury securities Talvrin holds reference terms for,
    by type - or, when the question names a maturity year, each of that
    year's securities. With ~400 securities a full list would bury the
    answer, so the unfiltered reply is a count table. A question that also
    asks about gilts ("how many gilts and US treasuries") gets the gilt
    count too, so neither half goes unanswered.
    """
    if not await _display_allowed(session, "treasurydirect.securities"):
        return _default_reply("US Treasury securities")

    now = dt.datetime.now(dt.UTC)
    today = now.date().isoformat()
    mentioned_year = _mentioned_year(query_text)
    facts = list(
        (
            await session.execute(
                select(AcceptedFact).where(
                    AcceptedFact.metric_id == METRIC_TREASURY_SECURITY_REFERENCE_TERMS,
                    AcceptedFact.status == "ACTIVE",
                    AcceptedFact.valid_range.contains(now),
                )
            )
        )
        .scalars()
        .all()
    )
    if mentioned_year is not None:
        facts = [
            fact
            for fact in facts
            if str(fact.value.get("maturity_date", "")).startswith(f"{mentioned_year}-")
        ]
    security_type = _mentioned_treasury_type(query_text)
    type_label = _treasury_type_plural(security_type) if security_type else ""
    if security_type is not None:
        facts = [fact for fact in facts if fact.value.get("security_type") == security_type]

    gilt_facts: list[AcceptedFact] = []
    if _is_gilt_inventory_query(query_text) and await _display_allowed(session, "uk-dmo.gilts"):
        gilt_facts = list(
            (
                await session.execute(
                    select(AcceptedFact).where(
                        AcceptedFact.subject_type == "INSTRUMENT",
                        AcceptedFact.metric_id == METRIC_GILT_REFERENCE_TERMS,
                        AcceptedFact.status == "ACTIVE",
                        AcceptedFact.valid_range.contains(now),
                    )
                )
            )
            .scalars()
            .all()
        )

    scope = f"maturing in {mentioned_year}" if mentioned_year is not None else ""
    noun_plural = f"US Treasury {type_label}" if type_label else "US Treasuries"
    if not facts and not gilt_facts:
        return ResearchAnswer(
            text=(
                f"I don't have reconciled reference terms for {noun_plural}"
                f"{' ' + scope if scope else ''}."
            ),
            facts=None,
            citations=[],
            note=None,
            allowed_output_type=AllowedOutputType.NEUTRAL_EDUCATION,
            evidence_bundle_id=None,
        )

    facts.sort(key=lambda fact: str(fact.value.get("maturity_date", "")))
    outstanding = [f for f in facts if str(f.value.get("maturity_date", "")) >= today]

    bundle = EvidenceBundle(
        purpose_type="FACTUAL_EXPLANATION", knowledge_time=now, status="ASSEMBLING"
    )
    session.add(bundle)
    await session.flush()
    for fact in [*facts, *gilt_facts]:
        session.add(
            EvidenceMember(evidence_bundle_id=bundle.id, kind="FACT", accepted_fact_id=fact.id)
        )

    ids = [fact.subject_id for fact in [*facts, *gilt_facts]]
    alias_rows = (
        await session.execute(
            select(InstrumentAlias.instrument_id, InstrumentAlias.alias_value).where(
                InstrumentAlias.instrument_id.in_(ids),
                InstrumentAlias.alias_type.in_(["CUSIP", "ISIN"]),
            )
        )
    ).all()
    code_by_id = {row[0]: row[1] for row in alias_rows}

    # Every security, one row each (the full list was asked for, 2026-12-14):
    # gilts first, as the gilt list shows them, then Treasuries by maturity.
    rows: list[tuple[str, str]] = []
    for fact in sorted(gilt_facts, key=lambda f: str(f.value.get("redemption_date", ""))):
        rows.append(
            (
                str(fact.value.get("instrument_name", "UK gilt")),
                f"{fact.value.get('coupon_rate')}% · {fact.value.get('redemption_date')} · "
                f"ISIN {code_by_id.get(fact.subject_id, 'unknown')} · "
                f"{_maturity_status(fact.value.get('redemption_date', ''), today)}",
            )
        )
    for fact in facts:
        maturity = str(fact.value.get("maturity_date", ""))
        rows.append(
            (
                _treasury_security_name(fact.value),
                f"CUSIP {code_by_id.get(fact.subject_id, 'unknown')} · "
                f"{fact.value.get('security_term', '')} · "
                f"{_maturity_status(maturity, today)}",
            )
        )

    counts = []
    known = {code for code, _ in _TREASURY_TYPE_LABELS}
    for code, _label in _TREASURY_TYPE_LABELS:
        count = sum(1 for f in facts if f.value.get("security_type") == code)
        if count:
            plural = _treasury_type_plural(code)
            counts.append(f"{count} {plural if count != 1 or code == 'TIPS' else plural[:-1]}")
    other = sum(1 for f in facts if f.value.get("security_type") not in known)
    if other:
        counts.append(f"{other} other")

    noun = noun_plural if len(facts) != 1 or type_label else "US Treasury"
    treasury_text = (
        f"{len(facts)} {noun}{' ' + scope if scope else ''} "
        f"({len(outstanding)} still outstanding)"
    )
    if gilt_facts:
        text = (
            f"Talvrin holds accepted reference terms for "
            f"{_gilt_count_text(gilt_facts, today)} and {treasury_text}."
        )
        title = f"Onboarded UK gilts ({len(gilt_facts)}) and US Treasuries ({len(facts)})"
    else:
        text = f"Talvrin holds accepted reference terms for {treasury_text}."
        title = f"Onboarded {noun_plural} {scope}".strip() + f" ({len(facts)})"
    if security_type is None and len(counts) > 1:
        text += f" US Treasuries by type: {', '.join(counts)}."
    if facts:
        text += (
            f" Maturities run from {facts[0].value.get('maturity_date')} to "
            f"{facts[-1].value.get('maturity_date')}. The table lists every one; "
            "name one by CUSIP for its full terms and price."
        )

    citations = [
        Citation(
            label="TreasuryDirect — securities data",
            meta=f"Accepted reference terms, current at {today}",
            pill="SOURCE",
            kind="doc",
            url="https://www.treasurydirect.gov/auctions/auction-query/",
        )
    ]
    if gilt_facts:
        citations.append(
            Citation(
                label="UK DMO — Gilts in Issue",
                meta=f"Accepted reference terms, current at {today}",
                pill="SOURCE",
                kind="doc",
                url="https://www.dmo.gov.uk/data/pdfdatareport?reportCode=D1A",
            )
        )
    return ResearchAnswer(
        text=text,
        facts=FactTable(title=title, rows=rows),
        citations=citations,
        note=None,
        allowed_output_type=AllowedOutputType.FACTUAL_EVIDENCE,
        evidence_bundle_id=bundle.id,
    )


async def _gilt_inventory_reply(
    session: AsyncSession, query_text: str
) -> ResearchAnswer:
    """List the whole onboarded gilt universe (or one decade of it).

    The single-instrument seed fallback is correct only for a generic "tell
    me about the gilt" ask. Inventory questions ("show me all onboarded
    gilts", "list gilts with latest prices", "which gilts have data
    available") were reaching that fallback and then AI composition claimed
    the platform held "a single UK gilt" - false against the 70 gilts with
    accepted reference terms (2026-11-02, 205-query battery).
    """
    if not await _display_allowed(session, "uk-dmo.gilts"):
        return _default_reply("gilt reference facts")

    now = dt.datetime.now(dt.UTC)
    today = now.date().isoformat()
    decade = _mentioned_decade(query_text)
    mentioned_year = _mentioned_year(query_text)

    facts = (
        (
            await session.execute(
                select(AcceptedFact).where(
                    AcceptedFact.subject_type == "INSTRUMENT",
                    AcceptedFact.metric_id == METRIC_GILT_REFERENCE_TERMS,
                    AcceptedFact.status == "ACTIVE",
                    AcceptedFact.valid_range.contains(now),
                )
            )
        )
        .scalars()
        .all()
    )
    if decade is not None:
        start, end = decade
        facts = [
            fact
            for fact in facts
            if start <= int(str(fact.value["redemption_date"])[:4]) <= end
        ]
    elif mentioned_year is not None:
        facts = [
            fact
            for fact in facts
            if str(fact.value["redemption_date"]).startswith(f"{mentioned_year}-")
        ]
    if not facts:
        if mentioned_year is not None:
            scope = f"maturing in {mentioned_year}"
        elif decade is not None:
            scope = f"maturing in the {decade[0]}s"
        else:
            scope = "onboarded"
        return ResearchAnswer(
            text=f"I don't have reconciled reference terms for gilts {scope}.",
            facts=None,
            citations=[],
            note=None,
            allowed_output_type=AllowedOutputType.NEUTRAL_EDUCATION,
            evidence_bundle_id=None,
        )

    facts = sorted(
        facts,
        key=lambda fact: (
            str(fact.value["redemption_date"]),
            str(fact.value["instrument_name"]),
        ),
    )

    instrument_ids = [fact.subject_id for fact in facts]
    instruments = (
        (
            await session.execute(
                select(Instrument).where(Instrument.id.in_(instrument_ids))
            )
        )
        .scalars()
        .all()
    )
    instrument_by_id = {instrument.id: instrument for instrument in instruments}
    aliases = (
        (
            await session.execute(
                select(InstrumentAlias).where(
                    InstrumentAlias.instrument_id.in_(instrument_ids),
                    InstrumentAlias.alias_type == "ISIN",
                )
            )
        )
        .scalars()
        .all()
    )
    isin_by_id = {alias.instrument_id: alias.alias_value for alias in aliases}

    price_by_id: dict[uuid.UUID, AcceptedFact] = {}
    prices_allowed = await _display_allowed(session, "tradeweb.gilt-prices")
    if prices_allowed:
        price_facts = (
            (
                await session.execute(
                    select(AcceptedFact).where(
                        AcceptedFact.subject_type == "INSTRUMENT",
                        AcceptedFact.metric_id == METRIC_GILT_MARKET_CLOSE_PRICE,
                        AcceptedFact.status == "ACTIVE",
                    )
                )
            )
            .scalars()
            .all()
        )
        for price_fact in price_facts:
            previous = price_by_id.get(price_fact.subject_id)
            if previous is None:
                price_by_id[price_fact.subject_id] = price_fact
                continue
            previous_known = previous.knowledge_range.lower
            candidate_known = price_fact.knowledge_range.lower
            if candidate_known is not None and (
                previous_known is None or candidate_known > previous_known
            ):
                price_by_id[price_fact.subject_id] = price_fact

    bundle = EvidenceBundle(
        purpose_type="FACTUAL_EXPLANATION", knowledge_time=now, status="ASSEMBLING"
    )
    session.add(bundle)
    await session.flush()

    rows: list[tuple[str, str]] = []
    used_price_ids: set[uuid.UUID] = set()
    for fact in facts:
        if fact.subject_id not in instrument_by_id:
            continue
        isin = isin_by_id.get(fact.subject_id) or "unknown"
        value = fact.value
        price_text = ""
        matched_price_fact = price_by_id.get(fact.subject_id)
        if matched_price_fact is not None and matched_price_fact.id not in used_price_ids:
            price_text = f" · close {float(matched_price_fact.value['clean_price']):.2f}"
            used_price_ids.add(matched_price_fact.id)
            session.add(
                EvidenceMember(
                    evidence_bundle_id=bundle.id,
                    kind="FACT",
                    accepted_fact_id=matched_price_fact.id,
                )
            )
        rows.append(
            (
                str(value["instrument_name"]),
                f"{value['coupon_rate']}% · {value['redemption_date']} · {isin}{price_text}"
                f" · {_maturity_status(value['redemption_date'], today)}",
            )
        )
        session.add(
            EvidenceMember(
                evidence_bundle_id=bundle.id,
                kind="FACT",
                accepted_fact_id=fact.id,
            )
        )

    citations = [
        Citation(
            label="UK DMO — Gilts in Issue",
            meta=f"Accepted reference terms; knowledge-time window current at {now.date().isoformat()}",
            pill="SOURCE",
            kind="doc",
            url="https://www.dmo.gov.uk/data/pdfdatareport?reportCode=D1A",
        )
    ]
    if used_price_ids:
        citations.append(
            Citation(
                label="Tradeweb Market InSite — gilt closing prices",
                meta="Real market quotes where available",
                pill="SOURCE",
                kind="doc",
            )
        )

    if mentioned_year is not None:
        scope = f"maturing in {mentioned_year}"
    elif decade is not None:
        scope = f"maturing in the {decade[0]}s"
    else:
        scope = "onboarded"
    price_note = (
        "Market-close prices are included where the rights profile allows."
        if used_price_ids
        else "Market-close prices are not available for this profile."
    )
    listed = [fact for fact in facts if fact.subject_id in instrument_by_id]
    matured = sum(
        1 for fact in listed
        if _maturity_status(fact.value["redemption_date"], today) == "matured"
    )
    matured_text = (
        f" {len(rows) - matured} {'is' if len(rows) - matured == 1 else 'are'} still "
        f"outstanding and {matured} {'has' if matured == 1 else 'have'} matured."
        if matured
        else ""
    )
    return ResearchAnswer(
        text=(
            f"There {'is' if len(rows) == 1 else 'are'} {len(rows)} UK "
            f"{'gilt' if len(rows) == 1 else 'gilts'} {scope} with accepted "
            f"reference terms.{matured_text} The table lists each instrument, "
            f"coupon, maturity, ISIN and whether it is outstanding. {price_note}"
        ),
        facts=FactTable(title=f"Onboarded UK gilts ({len(rows)})", rows=rows),
        citations=citations,
        note=None,
        allowed_output_type=AllowedOutputType.FACTUAL_EVIDENCE,
        evidence_bundle_id=bundle.id,
    )


async def _isin_reply(
    session: AsyncSession, *, query_text: str, isin: str
) -> ResearchAnswer:
    """F2 (found live 2026-10-15): a bare ISIN mentioned no keyword any
    intent branch recognised, so "Tell me about GB0032452392" fell through
    to the document-search catch-all and "what is the price of
    GB00BNNGP668?" was answered from an unrelated corpus excerpt. An ISIN
    is already the exact identifier the platform resolves instruments by
    everywhere else (DATA-002), so it gets its own routing: exact alias
    lookup, then that gilt's facts. An unregistered ISIN gets an honest
    "not in our reference data" - never a fuzzy guess at which instrument
    was probably meant, and never the seed gilt's facts (the pre-F2
    behaviour for anything that did reach the gilt branch was to default
    to the seed gilt, which would have been plainly wrong here).
    """
    if not await _display_allowed(session, "uk-dmo.gilts"):
        return _default_reply("gilt reference facts")

    resolved = await resolve_instrument_by_isin(session, isin)
    if isinstance(resolved, UnresolvedIdentity):
        return ResearchAnswer(
            text=(
                f'You asked: "{query_text}"\n\n'
                f"I don't have {isin} in the platform's reference data, so I can't "
                "resolve it to an instrument — Talvrin only answers from exactly "
                "identified, reconciled data, never a guessed match. Reference "
                "coverage today is UK gilts: try a gilt's name, a maturity year, "
                "or ask me about the gilt curve instead."
            ),
            facts=None,
            citations=[],
            note=None,
            allowed_output_type=AllowedOutputType.NEUTRAL_EDUCATION,
            evidence_bundle_id=None,
        )
    assert isinstance(resolved, ResolvedIdentity)
    now = dt.datetime.now(dt.UTC)
    instrument = await session.get(Instrument, resolved.instrument_id)
    reference_fact = (
        await current_accepted_fact_at(
            session,
            subject_id=resolved.instrument_id,
            metric_id=METRIC_GILT_REFERENCE_TERMS,
            at=now,
        )
        if instrument is not None
        else None
    )
    if instrument is None or reference_fact is None:
        # Registered but not a gilt-with-terms (e.g. an equity's ISIN) -
        # still an honest gap, not a fallback to some other instrument.
        return ResearchAnswer(
            text=(
                f'You asked: "{query_text}"\n\n'
                f"{isin} is registered in the reference data but has no gilt "
                "reference terms recorded, so there are no reconciled facts I can "
                "show for it."
            ),
            facts=None,
            citations=[],
            note=None,
            allowed_output_type=AllowedOutputType.NEUTRAL_EDUCATION,
            evidence_bundle_id=None,
        )
    return await _gilt_reference_reply(
        session, instrument=instrument, reference_fact=reference_fact, now=now
    )


_BENCHMARK_TENORS: list[tuple[Decimal, str]] = [
    (Decimal("1"), "1Y"),
    (Decimal("2"), "2Y"),
    (Decimal("5"), "5Y"),
    (Decimal("10"), "10Y"),
    (Decimal("20"), "20Y"),
    (Decimal("30"), "30Y"),
]

# A specific maturity named in a curve question ("10-year", "10 year",
# "10Y", "10yr"). Live 2026-12-05, "What is the current UK 10-year gilt
# yield?" got the whole curve, and the prose never stated the 10-year point.
_TENOR_YEARS_PATTERN = re.compile(r"\b(\d{1,2})\s*-?\s*(?:years?|yrs?|y)\b", re.I)


def _requested_tenor_years(query_text: str) -> int | None:
    match = _TENOR_YEARS_PATTERN.search(query_text)
    return int(match.group(1)) if match else None


def _staleness_note(*, pill: str, recorded_at: dt.datetime, now: dt.datetime) -> str | None:
    """A visible warning for a market value that isn't CURRENT. It goes in
    ResearchAnswer.note, not the prose: AI composition only ever replaces
    .text (research.py's _try_ai_composed_text), so the note survives it.
    Live 2026-12-05, five-week-old prices were served with the citation
    pill, collapsed inside Evidence, as the only sign of their age.
    """
    if pill == STATE_CURRENT:
        return None
    age_days = max((now - recorded_at).days, 0)
    return (
        f"Not a current value: this is the latest Talvrin holds, recorded "
        f"{recorded_at.date().isoformat()} ({age_days} days ago, freshness {pill}). "
        "Market levels may have moved since."
    )


def _format_equity_price(raw: object) -> str:
    """Twelve Data sends closes with five decimal places and sometimes a
    float artifact ("49.79000", or "169.50999" for 169.51). A US share
    priced above $1 is quoted in cents, so two places is the real price;
    below $1, keep four (sub-penny quotes are allowed there).
    """
    try:
        value = Decimal(str(raw))
    except InvalidOperation:
        return str(raw)
    if not value.is_finite():
        return str(raw)
    quantum = Decimal("0.01") if abs(value) >= 1 else Decimal("0.0001")
    return str(value.quantize(quantum, rounding=ROUND_HALF_UP))


async def _latest_curve_date(session: AsyncSession) -> dt.datetime | None:
    return (
        await session.execute(
            select(func.lower(AcceptedFact.valid_range))
            .where(
                AcceptedFact.subject_type == SUBJECT_TYPE_YIELD_CURVE_POINT,
                AcceptedFact.metric_id == METRIC_UK_GILT_NOMINAL_SPOT_CURVE,
                AcceptedFact.status == "ACTIVE",
            )
            .order_by(func.lower(AcceptedFact.valid_range).desc())
            .limit(1)
        )
    ).scalar_one_or_none()


async def _curve_point_facts_at(session: AsyncSession, *, at: dt.datetime) -> list[AcceptedFact]:
    return list(
        (
            await session.execute(
                select(AcceptedFact).where(
                    AcceptedFact.subject_type == SUBJECT_TYPE_YIELD_CURVE_POINT,
                    AcceptedFact.metric_id == METRIC_UK_GILT_NOMINAL_SPOT_CURVE,
                    AcceptedFact.status == "ACTIVE",
                    AcceptedFact.valid_range.contains(at),
                )
            )
        )
        .scalars()
        .all()
    )


#: How far back a requested market date may fall to the closest earlier
#: published curve - covers weekends and bank holidays, never a long gap.
_MARKET_DATE_LOOKBACK = dt.timedelta(days=7)


async def _curve_date_on_or_before(
    session: AsyncSession, *, subject_type: str, metric_id: str, on_date: dt.date
) -> dt.datetime | None:
    end = dt.datetime.combine(on_date + dt.timedelta(days=1), dt.time.min, tzinfo=dt.UTC)
    found: dt.datetime | None = (
        await session.execute(
            select(func.max(func.lower(AcceptedFact.valid_range))).where(
                AcceptedFact.subject_type == subject_type,
                AcceptedFact.metric_id == metric_id,
                AcceptedFact.status == "ACTIVE",
                func.lower(AcceptedFact.valid_range) < end,
                func.lower(AcceptedFact.valid_range) >= end - _MARKET_DATE_LOOKBACK,
            )
        )
    ).scalar_one_or_none()
    return found


async def _curve_date_span(
    session: AsyncSession, *, subject_type: str, metric_id: str
) -> tuple[dt.datetime | None, dt.datetime | None]:
    row = (
        await session.execute(
            select(
                func.min(func.lower(AcceptedFact.valid_range)),
                func.max(func.lower(AcceptedFact.valid_range)),
            ).where(
                AcceptedFact.subject_type == subject_type,
                AcceptedFact.metric_id == metric_id,
                AcceptedFact.status == "ACTIVE",
            )
        )
    ).one()
    return row[0], row[1]


async def _curve_not_on_date_reply(
    session: AsyncSession,
    *,
    subject_type: str,
    metric_id: str,
    curve_name: str,
    on_date: dt.date,
) -> ResearchAnswer:
    """An honest "not for that date" - never the latest curve passed off as
    the one asked for."""
    first, last = await _curve_date_span(session, subject_type=subject_type, metric_id=metric_id)
    if first is None or last is None:
        return _default_reply(f"{curve_name} on {on_date.isoformat()}")
    held = f"{first.date().isoformat()} to {last.date().isoformat()}"
    if on_date > dt.datetime.now(dt.UTC).date():
        reason = f"that date is in the future. Talvrin holds this curve from {held}"
    elif on_date < first.date():
        reason = f"Talvrin's stored history of this curve starts on {first.date().isoformat()}"
    else:
        reason = (
            f"Talvrin has no stored curve for the week up to {on_date.isoformat()} "
            f"(it holds this curve from {held}, with some gaps)"
        )
    return ResearchAnswer(
        text=f"Talvrin can't show the {curve_name} for {on_date.isoformat()}: {reason}.",
        facts=None,
        citations=[],
        note=None,
        allowed_output_type=AllowedOutputType.NEUTRAL_EDUCATION,
        evidence_bundle_id=None,
        fallback=True,
    )


def _past_date_wording(curve_date: dt.datetime, on_date: dt.date) -> str:
    if curve_date.date() == on_date:
        return ""
    return (
        f" Nothing was published for {on_date.isoformat()} (a weekend or holiday), "
        f"so this is the closest earlier publication day."
    )


_PAST_DATE_NOTE = (
    "This is the curve for a past market date, as Talvrin holds it today "
    "(including any later corrections) - not a live quote."
)


async def _yield_curve_reply(
    session: AsyncSession, query_text: str = "", *, on_date: dt.date | None = None
) -> ResearchAnswer:
    """The curve's own points, not the gilt-facts branch's model-implied
    price derived FROM them — these are real, directly-published, reconciled
    facts (FACTUAL_EVIDENCE) in their own right, so a user asking about the
    curve gets the curve, not just the one derived number it feeds into
    elsewhere. A question naming one maturity ("10-year") also gets that
    point stated in the prose, worded as what it is: the BoE's spot rate
    for that maturity, not a specific gilt's yield.
    """
    if not await _display_allowed(session, "boe.yield-curve"):
        return _default_reply("UK yield curve")

    if on_date is None:
        on_date = _mentioned_market_date(query_text)
    if on_date is None:
        latest_date = await _latest_curve_date(session)
        if latest_date is None:
            return _default_reply("UK yield curve")
    else:
        latest_date = await _curve_date_on_or_before(
            session,
            subject_type=SUBJECT_TYPE_YIELD_CURVE_POINT,
            metric_id=METRIC_UK_GILT_NOMINAL_SPOT_CURVE,
            on_date=on_date,
        )
        if latest_date is None:
            return await _curve_not_on_date_reply(
                session,
                subject_type=SUBJECT_TYPE_YIELD_CURVE_POINT,
                metric_id=METRIC_UK_GILT_NOMINAL_SPOT_CURVE,
                curve_name="Bank of England UK nominal gilt spot curve",
                on_date=on_date,
            )

    curve_facts = await _curve_point_facts_at(session, at=latest_date)
    if not curve_facts:
        return _default_reply("UK yield curve")

    by_tenor = {Decimal(f.value["tenor_years"]): f for f in curve_facts}
    requested_years = _requested_tenor_years(query_text)
    requested_fact = (
        by_tenor.get(Decimal(requested_years)) if requested_years is not None else None
    )
    tenors = list(_BENCHMARK_TENORS)
    if requested_years is not None and requested_fact is not None and all(
        tenor != Decimal(requested_years) for tenor, _ in tenors
    ):
        # A stated point must be in the evidence bundle too, so a
        # non-benchmark maturity gets its own row.
        tenors.append((Decimal(requested_years), f"{requested_years}Y"))
        tenors.sort(key=lambda entry: entry[0])
    rows: list[tuple[str, str]] = []
    used_facts: list[AcceptedFact] = []
    for tenor, label in tenors:
        fact = by_tenor.get(tenor)
        if fact is None:
            continue
        rows.append((label, f"{fact.value['spot_rate_pct']}%"))
        used_facts.append(fact)

    if not rows:
        return _default_reply("UK yield curve")

    bundle = EvidenceBundle(
        purpose_type="FACTUAL_EXPLANATION",
        knowledge_time=dt.datetime.now(dt.UTC),
        status="ASSEMBLING",
    )
    session.add(bundle)
    await session.flush()
    for fact in used_facts:
        session.add(
            EvidenceMember(evidence_bundle_id=bundle.id, kind="FACT", accepted_fact_id=fact.id)
        )

    as_of = latest_date.date().isoformat()
    # The oldest knowledge-time among the points actually shown, not the
    # newest: a curve pill must never claim to be fresher than its
    # least-fresh contributing point.
    oldest_knowledge_time = min(
        fact.knowledge_range.lower for fact in used_facts if fact.knowledge_range.lower is not None
    )
    now = dt.datetime.now(dt.UTC)
    pill = compute_freshness(
        metric_id=METRIC_UK_GILT_NOMINAL_SPOT_CURVE,
        knowledge_time=oldest_knowledge_time,
        now=now,
    )
    if requested_fact is not None:
        text = (
            f"The {requested_years}-year point on the Bank of England's UK nominal gilt "
            f"spot curve was {requested_fact.value['spot_rate_pct']}% on {as_of} — the "
            "BoE's published zero-coupon (spot) rate for that maturity, not any specific "
            "gilt's yield. The full curve is below."
        )
    else:
        text = (
            f"Here is the Bank of England's UK nominal gilt spot curve as of {as_of} "
            "— the government's own published interest-rate curve, not any specific "
            "instrument's price."
        )
    if on_date is not None:
        text += _past_date_wording(latest_date, on_date)
    return ResearchAnswer(
        text=text,
        facts=FactTable(title="UK nominal gilt spot curve (Bank of England)", rows=rows),
        citations=[
            Citation(
                label="Bank of England — daily nominal gilt spot curve",
                meta=f"Published {as_of} — Open Government Licence v3.0",
                pill="SOURCE" if on_date is not None else pill,
                kind="doc",
                url="https://www.bankofengland.co.uk/statistics/yield-curves",
            )
        ],
        note=(
            _PAST_DATE_NOTE
            if on_date is not None
            else _staleness_note(pill=pill, recorded_at=oldest_knowledge_time, now=now)
        ),
        allowed_output_type=AllowedOutputType.FACTUAL_EVIDENCE,
        evidence_bundle_id=bundle.id,
    )


#: A subset of the ~14 published tenors, mirroring _BENCHMARK_TENORS'
#: own narrowing to the figures actually quoted in practice (industry
#: headlines cite "US10Y"/"US30Y", not the 4-month bill) - every published
#: tenor is still ingested as its own curve point, this list only controls
#: which ones render in a reply.
_TREASURY_BENCHMARK_TENORS: list[tuple[str, str]] = [
    ("BC_1MONTH", "1 Month"),
    ("BC_3MONTH", "3 Month"),
    ("BC_6MONTH", "6 Month"),
    ("BC_1YEAR", "1 Year"),
    ("BC_2YEAR", "2 Year"),
    ("BC_5YEAR", "5 Year"),
    ("BC_10YEAR", "10 Year"),
    ("BC_20YEAR", "20 Year"),
    ("BC_30YEAR", "30 Year"),
]


async def _latest_treasury_curve_date(session: AsyncSession) -> dt.datetime | None:
    return (
        await session.execute(
            select(func.lower(AcceptedFact.valid_range))
            .where(
                AcceptedFact.subject_type == SUBJECT_TYPE_TREASURY_CURVE_POINT,
                AcceptedFact.metric_id == METRIC_US_TREASURY_PAR_YIELD_CURVE,
                AcceptedFact.status == "ACTIVE",
            )
            .order_by(func.lower(AcceptedFact.valid_range).desc())
            .limit(1)
        )
    ).scalar_one_or_none()


async def _treasury_curve_point_facts_at(
    session: AsyncSession, *, at: dt.datetime
) -> list[AcceptedFact]:
    return list(
        (
            await session.execute(
                select(AcceptedFact).where(
                    AcceptedFact.subject_type == SUBJECT_TYPE_TREASURY_CURVE_POINT,
                    AcceptedFact.metric_id == METRIC_US_TREASURY_PAR_YIELD_CURVE,
                    AcceptedFact.status == "ACTIVE",
                    AcceptedFact.valid_range.contains(at),
                )
            )
        )
        .scalars()
        .all()
    )


def _treasury_tenor_months(field: str) -> int:
    match = re.fullmatch(r"BC_(\d+)(MONTH|YEAR)", field)
    if match is None:
        return 10_000  # unknown shape sorts last; never raised on
    count = int(match.group(1))
    return count if match.group(2) == "MONTH" else count * 12


async def _treasury_yield_curve_reply(
    session: AsyncSession, query_text: str = "", *, on_date: dt.date | None = None
) -> ResearchAnswer:
    """Mirrors _yield_curve_reply's own shape exactly: the published par
    yield curve itself, not a single headline number, since the feed
    directly names every tenor's own constant-maturity yield (see
    treasury_yield_curve/mapping.py's docstring for why tenor identity is
    the source's own field name, never a derived fractional-year number).
    A question naming one maturity ("10 year") also gets that point stated
    in the prose, same as the UK curve.
    """
    if not await _display_allowed(session, "treasury.yield-curve"):
        return _default_reply("US Treasury yield curve")

    if on_date is None:
        on_date = _mentioned_market_date(query_text)
    if on_date is None:
        latest_date = await _latest_treasury_curve_date(session)
        if latest_date is None:
            return _default_reply("US Treasury yield curve")
    else:
        latest_date = await _curve_date_on_or_before(
            session,
            subject_type=SUBJECT_TYPE_TREASURY_CURVE_POINT,
            metric_id=METRIC_US_TREASURY_PAR_YIELD_CURVE,
            on_date=on_date,
        )
        if latest_date is None:
            return await _curve_not_on_date_reply(
                session,
                subject_type=SUBJECT_TYPE_TREASURY_CURVE_POINT,
                metric_id=METRIC_US_TREASURY_PAR_YIELD_CURVE,
                curve_name="US Treasury par yield curve",
                on_date=on_date,
            )

    curve_facts = await _treasury_curve_point_facts_at(session, at=latest_date)
    if not curve_facts:
        return _default_reply("US Treasury yield curve")

    by_field = {f.value["tenor_field"]: f for f in curve_facts}
    requested_years = _requested_tenor_years(query_text)
    requested_field = f"BC_{requested_years}YEAR" if requested_years is not None else None
    requested_fact = by_field.get(requested_field) if requested_field is not None else None
    tenors = list(_TREASURY_BENCHMARK_TENORS)
    if requested_field is not None and requested_fact is not None and all(
        field != requested_field for field, _ in tenors
    ):
        # A stated point must be in the evidence bundle too, so a
        # non-benchmark maturity gets its own row.
        tenors.append((requested_field, f"{requested_years} Year"))
        tenors.sort(key=lambda entry: _treasury_tenor_months(entry[0]))
    rows: list[tuple[str, str]] = []
    used_facts: list[AcceptedFact] = []
    for field, label in tenors:
        fact = by_field.get(field)
        if fact is None:
            continue
        rows.append((label, f"{fact.value['par_yield_pct']}%"))
        used_facts.append(fact)

    if not rows:
        return _default_reply("US Treasury yield curve")

    bundle = EvidenceBundle(
        purpose_type="FACTUAL_EXPLANATION",
        knowledge_time=dt.datetime.now(dt.UTC),
        status="ASSEMBLING",
    )
    session.add(bundle)
    await session.flush()
    for fact in used_facts:
        session.add(
            EvidenceMember(evidence_bundle_id=bundle.id, kind="FACT", accepted_fact_id=fact.id)
        )

    as_of = latest_date.date().isoformat()
    # The oldest knowledge-time among the points actually shown, not the
    # newest - a curve pill must never claim to be fresher than its
    # least-fresh contributing point.
    oldest_knowledge_time = min(
        fact.knowledge_range.lower for fact in used_facts if fact.knowledge_range.lower is not None
    )
    now = dt.datetime.now(dt.UTC)
    pill = compute_freshness(
        metric_id=METRIC_US_TREASURY_PAR_YIELD_CURVE,
        knowledge_time=oldest_knowledge_time,
        now=now,
    )
    if requested_fact is not None:
        text = (
            f"The {requested_years}-year US Treasury par yield was "
            f"{requested_fact.value['par_yield_pct']}% on {as_of} — the Treasury's "
            "published constant-maturity yield for that maturity, not any specific "
            "security's traded price. The full curve is below."
        )
    else:
        text = (
            f"Here is the US Treasury's daily par yield curve as of {as_of} "
            "— the government's own published constant-maturity yields, not "
            "any specific security's traded price."
        )
    if on_date is not None:
        text += _past_date_wording(latest_date, on_date)
    return ResearchAnswer(
        text=text,
        facts=FactTable(title="US Treasury par yield curve", rows=rows),
        citations=[
            Citation(
                label="U.S. Department of the Treasury — Daily Par Yield Curve Rates",
                meta=f"Published {as_of}",
                pill="SOURCE" if on_date is not None else pill,
                kind="doc",
                url="https://home.treasury.gov/resource-center/data-chart-center/interest-rates/",
            )
        ],
        note=(
            _PAST_DATE_NOTE
            if on_date is not None
            else _staleness_note(pill=pill, recorded_at=oldest_knowledge_time, now=now)
        ),
        allowed_output_type=AllowedOutputType.FACTUAL_EVIDENCE,
        evidence_bundle_id=bundle.id,
    )


def _not_yet_connected_reply(query_text: str, *, asset_class: str) -> ResearchAnswer:
    """Honest stand-in for a whole family of functions removed 2026-10-21:
    each used to return hand-typed, fabricated prices/ratios/yields dressed
    up with fake citations to SEC EDGAR/Federal Reserve/AMFI/TradingView and
    a false "Bitemporal Fact State: CANONICAL (reconciled)" claim - none of
    it ever touched accepted_fact or a real connector. A live production
    query ("what is CPI" for India) was answered with a fabricated Apple
    equity-research report because one of these (_equity_deep_research_reply)
    had an unconditional else-branch defaulting to Apple for any unmatched
    query, reachable via `query_text.strip().startswith("[")` alone. This
    platform's entire premise is that it never answers without a real,
    traceable source (see policy.pdp, AI-001) - a fabricated answer is a
    worse failure mode than an honest "not yet connected" for an asset
    class this platform genuinely doesn't have a live source for yet.
    """
    return ResearchAnswer(
        text=(
            f'You asked about {asset_class}.\n\n'
            "Talvrin doesn't have a real, reconciled data source connected for "
            f"{asset_class} yet, so it won't answer with invented figures - it only "
            "ever answers from accepted facts and deterministic calculations that "
            "trace back to a verifiable source. Currently live: UK gilt terms and "
            "model-estimated prices, the BoE yield curve, the US Treasury par yield curve, GBP/USD "
            "exchange rates, US equity prices for a small pilot list, and UK/US "
            "macroeconomic indicators."
        ),
        facts=None,
        citations=[],
        note=None,
        allowed_output_type=AllowedOutputType.NEUTRAL_EDUCATION,
        evidence_bundle_id=None,
    )


#: Companies with more than one listed share class: ticker -> (company, the
#: other class's ticker).
_SHARE_CLASS_SIBLINGS: dict[str, tuple[str, str]] = {
    "GOOGL": ("Alphabet", "GOOG"),
    "GOOG": ("Alphabet", "GOOGL"),
}


async def _unsupported_ticker_reply(session: AsyncSession, symbol: str) -> ResearchAnswer:
    """E2 (2026-11-10 UAT gap analysis): names the specific ticker the user
    asked about, states plainly that it isn't covered, and lists what IS -
    rather than the fully generic _default_reply a bare, explicitly-named
    ticker used to fall through to with zero acknowledgment that a specific
    instrument had even been mentioned. Never fuzzy-matches `symbol` to a
    different, similarly-named instrument (DATA-002) - the covered list is
    read live from reference.instrument/instrument_alias joined to a real
    accepted_fact, never hardcoded, so it can't drift from what's actually
    onboarded AND priced. An onboarded-but-dataless instrument (e.g. one
    half of an unresolved ambiguous-ticker pair - _match_equity_instrument's
    own docstring describes this real dual-listing scenario) must never be
    recommended as "currently covered" just because a reference row exists.
    """
    rows = (
        await session.execute(
            select(InstrumentAlias.alias_value, Issuer.name)
            .join(Instrument, Instrument.id == InstrumentAlias.instrument_id)
            .join(Issuer, Issuer.id == Instrument.issuer_id)
            .join(
                AcceptedFact,
                (AcceptedFact.subject_id == Instrument.id)
                & (AcceptedFact.metric_id == METRIC_EQUITY_EOD_PRICE)
                & (AcceptedFact.status == "ACTIVE"),
            )
            .where(
                InstrumentAlias.alias_type == "TICKER",
                Instrument.instrument_type == "EQUITY_COMMON",
            )
            .distinct()
        )
    ).all()
    covered = sorted({f"{name} ({alias.split(':')[-1]})" for alias, name in rows})
    covered_text = "; ".join(covered) if covered else "no equities are onboarded yet"
    covered_symbols = {alias.split(":")[-1].upper() for alias, _ in rows}
    if (share_class := _SHARE_CLASS_SIBLINGS.get(symbol)) is not None:
        # Alphabet trades as two share classes; naming only the one the
        # word "Alphabet" maps to read as if the other were covered (live
        # 2026-12-17). Name both, and say so if the other one is covered.
        company, sibling = share_class
        sibling_text = (
            f"${sibling} is covered — ask for its price by that ticker."
            if sibling in covered_symbols
            else f"Neither ${symbol} nor ${sibling} is in Talvrin's current reconciled coverage."
        )
        lead = (
            f"{company} has two listed share classes, ${symbol} and ${sibling}. "
            f"{sibling_text} There's no accepted-fact price or financials to show "
            f"for ${symbol} yet."
        )
    else:
        lead = (
            f"${symbol} names a specific instrument, but it isn't in Talvrin's "
            f"current reconciled coverage — there's no accepted-fact price or "
            f"financials to show for ${symbol} yet."
        )
    return ResearchAnswer(
        text=f"{lead}\n\nCurrently covered equities: {covered_text}.",
        facts=None,
        citations=[],
        note=None,
        allowed_output_type=AllowedOutputType.NEUTRAL_EDUCATION,
        evidence_bundle_id=None,
    )


async def _confirming_source_count(session: AsyncSession, accepted_fact_id: uuid.UUID) -> int:
    """How many independently-rights-profiled sources actually back this
    fact - distinct rights_profile_id across its linked observations, since
    every real source in this codebase is seeded under its own RightsProfile
    (frankfurter.fx vs boe.fx-rates, never shared). FactObservationLink's
    own `role` column can't be used for this: reconcile.py writes every
    link as role="PRIMARY" unconditionally, whether the observation was the
    sole source or one of several agreeing ones in the same group, so role
    alone doesn't distinguish "the source" from "a confirming source".
    """
    observation_ids = (
        (
            await session.execute(
                select(FactObservationLink.source_observation_id).where(
                    FactObservationLink.accepted_fact_id == accepted_fact_id
                )
            )
        )
        .scalars()
        .all()
    )
    if not observation_ids:
        return 0
    rights_profile_ids = (
        (
            await session.execute(
                select(SourceObservation.rights_profile_id).where(
                    SourceObservation.id.in_(observation_ids)
                )
            )
        )
        .scalars()
        .all()
    )
    return len(set(rights_profile_ids))


async def _fact_provenance(
    session: AsyncSession, accepted_fact_id: uuid.UUID
) -> tuple[set[uuid.UUID], set[str]]:
    """Distinct rights_profile_ids AND publisher names backing one accepted
    fact, via the same FactObservationLink join _confirming_source_count
    already uses — extended one hop further (SourceArtifact -> Dataset ->
    Source) to resolve the actual publisher's name, not just count profiles.
    Empty sets for a fact with no linked observations at all (shouldn't
    happen for a real ingested fact, but never crashes over it).
    """
    rows = (
        await session.execute(
            select(SourceObservation.rights_profile_id, Source.name)
            .select_from(FactObservationLink)
            .join(
                SourceObservation,
                FactObservationLink.source_observation_id == SourceObservation.id,
            )
            .join(SourceArtifact, SourceObservation.source_artifact_id == SourceArtifact.id)
            .join(Dataset, SourceArtifact.dataset_id == Dataset.id)
            .join(Source, Dataset.source_id == Source.id)
            .where(FactObservationLink.accepted_fact_id == accepted_fact_id)
        )
    ).all()
    return {row[0] for row in rows}, {row[1] for row in rows}


#: Only the actions a user would actually recognise as describing further
#: use of a fact, not Talvrin's own internal plumbing (retrieve/store/cache
#: aren't meaningful to show, and display is trivial - anything reaching
#: this function is already being displayed, or the PDP would have blocked
#: it before evidence assembly ever started).
_SURFACED_RIGHTS_ACTIONS: tuple[RightsAction, ...] = ("export", "redistribute", "ai")
_RIGHTS_ACTION_LABELS: dict[str, str] = {
    "export": "Export",
    "redistribute": "Redistribution",
    "ai": "AI-composed use",
}


async def _permitted_use_summary(
    session: AsyncSession, rights_profile_ids: set[uuid.UUID]
) -> str | None:
    """A short, plain-language summary of what a user may do with a fact
    beyond viewing it - never the raw PDP decision trace, a rights-profile
    code, or any other internal policy detail (RIGHTS-001's own per-action
    doctrine means "permitted to display" says nothing about export or
    redistribution, so those are surfaced explicitly instead of implied).

    None when no governing rights profile can be resolved at all - an
    honest "unknown", never a fabricated default.

    Conservative across more than one governing source (a fact backed by
    several agreeing observations): ALL of them must allow a given action
    for the combined fact to be described as permitted for it - the most
    restrictive source's limitation applies to the whole fact, matching
    evaluate_action's own fail-closed doctrine.
    """
    if not rights_profile_ids:
        return None

    parts: list[str] = []
    for action in _SURFACED_RIGHTS_ACTIONS:
        decisions = [
            await evaluate_action(session, action, profile_id)
            for profile_id in rights_profile_ids
        ]
        allowed = all(decision == RightsDecision.ALLOW for decision in decisions)
        label = _RIGHTS_ACTION_LABELS[action]
        parts.append(f"{label}: {'permitted' if allowed else 'not permitted'}")
    return " · ".join(parts)


async def _fx_rate_reply(session: AsyncSession) -> ResearchAnswer:
    """GBP/USD only, deliberately - the one pair with a real second source
    (see _FX_PATTERN's own comment). Rights-gated on frankfurter.fx, the
    primary source in FX_SPOT_RATE_POLICY.ordered_source_codes - same
    "gate on the primary source" convention _gilt_facts_reply already uses
    for its own primary reference-terms row.
    """
    if not await _display_allowed(session, "frankfurter.fx"):
        return _default_reply("GBP/USD exchange rate")

    now = dt.datetime.now(dt.UTC)
    subject_id = fx_pair_subject_id("GBP", "USD")
    fact = await latest_accepted_fact(session, subject_id=subject_id, metric_id=METRIC_FX_SPOT_RATE)
    if fact is None:
        return _default_reply("GBP/USD exchange rate")

    assert fact.knowledge_range.lower is not None  # our own rows always set this
    knowledge_time = fact.knowledge_range.lower
    rate = Decimal(fact.value["rate"])
    source_count = await _confirming_source_count(session, fact.id) or 1

    rows = [
        ("Currency pair", f"{fact.value['base_currency']}/{fact.value['quote_currency']}"),
        ("Spot rate", f"{rate:.4f}"),
        ("Confirmed by", f"{source_count} independent source{'s' if source_count != 1 else ''}"),
    ]

    bundle = EvidenceBundle(
        purpose_type="FACTUAL_EXPLANATION", knowledge_time=now, status="ASSEMBLING"
    )
    session.add(bundle)
    await session.flush()
    session.add(EvidenceMember(evidence_bundle_id=bundle.id, kind="FACT", accepted_fact_id=fact.id))

    label = (
        "Frankfurter (ECB-blended) + Bank of England"
        if source_count > 1
        else "Frankfurter — ECB-blended exchange rates"
    )
    pill = compute_freshness(metric_id=METRIC_FX_SPOT_RATE, knowledge_time=knowledge_time, now=now)
    rate_date = fact.valid_range.lower
    on_date = f" on {rate_date.date().isoformat()}" if rate_date is not None else ""
    return ResearchAnswer(
        text=(
            f"GBP/USD spot rate{on_date}: {rate:.4f}, confirmed by {source_count} independent "
            f"source{'s' if source_count != 1 else ''}."
        ),
        facts=FactTable(title="GBP/USD exchange rate", rows=rows),
        citations=[
            Citation(
                label=label,
                meta=f"As of {knowledge_time.isoformat()}",
                pill=pill,
                kind="link",
                url="https://www.bankofengland.co.uk/boeapps/database/",
            )
        ],
        note=_staleness_note(pill=pill, recorded_at=knowledge_time, now=now),
        allowed_output_type=AllowedOutputType.FACTUAL_EVIDENCE,
        evidence_bundle_id=bundle.id,
    )


async def _match_equity_instrument(
    session: AsyncSession, query_text: str
) -> tuple[Instrument, str] | EquityResolution | None:
    """The equity a question names, via the resolver Markets, Watchlists
    and Compare also use (market/instrument_resolver.py, G02) - so a symbol
    means the same listing on every page. Returns the instrument and its
    exchange ticker, the AMBIGUOUS resolution when one mention matches
    several priced listings (the caller asks which one), or None.

    An ambiguous mention where no listing, or only one, has a price is not
    a question worth asking: the resolver already settles the one-priced
    case, and the no-price case falls through to the unsupported-ticker
    reply, as it always has (DATA-002: never guess).
    """
    resolution = await find_equity_in_text(session, query_text)
    if (candidate := resolution.resolved) is not None:
        return candidate.instrument, candidate.ticker
    if resolution.status == ResolutionStatus.AMBIGUOUS and len(resolution.priced_candidates) > 1:
        return resolution
    return None


def _clarify_equity_reply(resolution: EquityResolution) -> ResearchAnswer:
    """One mention, several listings with a price: ask, never pick (G02)."""
    options = resolution.priced_candidates
    listed = "; ".join(f"{c.instrument.name} ({c.ticker})" for c in options)
    example = options[0].ticker
    return ResearchAnswer(
        text=(
            f"“{resolution.mention}” matches more than one listing Talvrin "
            f"covers: {listed}. Which one do you mean? Ask again with the "
            f"exchange and ticker, for example “{example}”."
        ),
        facts=None,
        citations=[],
        note=None,
        allowed_output_type=AllowedOutputType.NEUTRAL_EDUCATION,
        evidence_bundle_id=None,
    )


def _ticker_words(text: str) -> list[str]:
    """Words a question uses as tickers: every cashtag, and in a plain price
    question every bare upper-case word that is not a common abbreviation
    (the same reading _mentioned_cashtag_ticker and _bare_price_ticker give
    a single one)."""
    words = [m.group(1).upper() for m in _CASHTAG_PATTERN.finditer(text)]
    if (
        text.upper() != text
        and not _FUNDAMENTALS_PATTERN.search(text)
        and _PRICE_WORDING.search(text)
    ):
        words += [
            m.group(1) for m in _BARE_TICKER_PATTERN.finditer(text)
            if m.group(1) not in _NOT_TICKERS
        ]
    return list(dict.fromkeys(words))


async def _equities_price_reply(
    session: AsyncSession, query_text: str
) -> ResearchAnswer | None:
    """A question naming more than one share ("AAPL and MSFT", "Apple and
    ZZZQ"). Each is decided by the resolver Markets uses, so each gets the
    decision Markets gives it: a covered share its latest close, an
    uncovered or unpriced one named as such, an ambiguous one a question -
    never dropped, never mistaken for another (V02; live 2026-12-27 "AAPL
    and MSFT" was told AAPL is not covered, and "AAPL and ZZZQ" answered
    AAPL with ZZZQ unmentioned). None when the question names one or none."""
    resolutions = await find_equities_in_text(session, query_text)
    named = {
        token.upper()
        for r in resolutions
        for c in r.candidates
        for token in (c.ticker.split(":")[-1], c.issuer_name.split()[0], c.ticker)
    }
    uncovered: list[str] = []
    for word in _ticker_words(query_text):
        if word.upper() in named:
            continue
        resolution = await resolve_equity_symbol(session, word)
        if resolution.status == ResolutionStatus.UNRESOLVED:
            uncovered.append(word)
    if len(resolutions) + len(uncovered) < 2:
        return None
    if not await _display_allowed(session, "twelve-data.equity"):
        return _default_reply("share prices")

    now = dt.datetime.now(dt.UTC)
    bundle: EvidenceBundle | None = None
    sentences: list[str] = []
    rows: list[tuple[str, str]] = []
    citations: list[Citation] = []
    notes: list[str] = []
    for resolution in resolutions:
        candidate = resolution.resolved
        if candidate is None and not resolution.priced_candidates:
            sentences.append(
                f"“{resolution.mention}” names listings Talvrin covers, but none has a "
                "price recorded yet."
            )
            continue
        if candidate is None:
            listed = "; ".join(f"{c.instrument.name} ({c.ticker})" for c in resolution.candidates)
            sentences.append(
                f"“{resolution.mention}” matches more than one listing ({listed}); ask again "
                "with the exchange and ticker to see its price."
            )
            continue
        fact = await latest_accepted_fact(
            session, subject_id=candidate.instrument.id, metric_id=METRIC_EQUITY_EOD_PRICE
        )
        if fact is None:
            sentences.append(
                f"{candidate.instrument.name} ({candidate.ticker}) is covered, but Talvrin "
                "has no price recorded for it yet."
            )
            continue
        assert fact.knowledge_range.lower is not None  # our own rows always set this
        knowledge_time = fact.knowledge_range.lower
        price = f"{_format_equity_price(fact.value['close_price'])} {fact.value['currency_code']}"
        trade_day = fact.valid_range.lower
        on_date = f" on {trade_day.date().isoformat()}" if trade_day is not None else ""
        sentences.append(f"{candidate.instrument.name} ({candidate.ticker}) closed at {price}{on_date}.")
        rows.append((f"{candidate.instrument.name} ({candidate.ticker})", f"{price}{on_date}"))
        if bundle is None:
            bundle = EvidenceBundle(
                purpose_type="FACTUAL_EXPLANATION", knowledge_time=now, status="ASSEMBLING"
            )
            session.add(bundle)
            await session.flush()
        session.add(
            EvidenceMember(evidence_bundle_id=bundle.id, kind="FACT", accepted_fact_id=fact.id)
        )
        pill = compute_freshness(
            metric_id=METRIC_EQUITY_EOD_PRICE, knowledge_time=knowledge_time, now=now
        )
        citations.append(
            Citation(
                label=f"Twelve Data — end-of-day price, {candidate.ticker}",
                meta=f"As of {knowledge_time.isoformat()}",
                pill=pill,
                kind="link",
                url="https://twelvedata.com/",
            )
        )
        if (note := _staleness_note(pill=pill, recorded_at=knowledge_time, now=now)) is not None:
            notes.append(f"{candidate.ticker}: {note}")
    for word in uncovered:
        sentences.append(
            f"{word} is not in Talvrin's covered equities, so no price is shown for it."
        )
    return ResearchAnswer(
        text=" ".join(sentences),
        facts=FactTable(title="End-of-day share prices", rows=rows) if rows else None,
        citations=citations,
        note=" ".join(notes) or None,
        allowed_output_type=(
            AllowedOutputType.FACTUAL_EVIDENCE if rows else AllowedOutputType.NEUTRAL_EDUCATION
        ),
        evidence_bundle_id=bundle.id if bundle is not None else None,
    )


# SEC filings (plan item 5.1, G18): annual figures a covered company filed.
# metric -> (words that ask for it, how it is named in an answer).
_FUNDAMENTALS: dict[str, tuple[re.Pattern[str], str]] = {
    "SEC_ANNUAL_REVENUE": (
        re.compile(r"\b(?:revenues?|sales|turnover)\b", re.IGNORECASE), "Revenue"
    ),
    "SEC_ANNUAL_NET_INCOME_TO_PARENT": (
        re.compile(r"\b(?:net\s+income|net\s+profit|profits?|net\s+earnings)\b", re.IGNORECASE),
        "Net income attributable to shareholders",
    ),
    # Basic and diluted are kept apart (TAL-DATA-REG-003 §5): "basic EPS"
    # is basic, "diluted EPS" diluted, and a plain "EPS" gets both, labelled.
    "SEC_ANNUAL_BASIC_EPS": (
        re.compile(
            r"\bbasic\s+(?:eps|earnings\s+per\s+share)\b"
            r"|(?<!diluted\s)\b(?:eps|earnings\s+per\s+share)\b(?!.*\bdiluted\b)",
            re.IGNORECASE,
        ),
        "Basic earnings per share",
    ),
    "SEC_ANNUAL_DILUTED_EPS": (
        re.compile(
            r"\bdiluted\s+(?:eps|earnings\s+per\s+share)\b"
            r"|(?<!basic\s)\b(?:eps|earnings\s+per\s+share)\b(?!.*\bbasic\b)",
            re.IGNORECASE,
        ),
        "Diluted earnings per share",
    ),
    "SEC_YEAR_END_TOTAL_ASSETS": (
        re.compile(r"\btotal\s+assets\b|\bassets\b", re.IGNORECASE), "Total assets"
    ),
}
_FISCAL_YEAR = re.compile(r"\b(?:fy|fiscal(?:\s+year)?|year)?\s*'?(20\d{2})\b", re.IGNORECASE)


def _fundamental_amount(value: str, unit: str) -> str:
    amount = Decimal(value)
    if "/" in unit:  # per share: as filed
        return f"{amount.normalize():f} {unit.split('/')[0]} per share"
    return f"{amount:,.0f} {unit}"


def _filing_url(cik: str, accession: str) -> str:
    return f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession.replace('-', '')}/"


async def _fundamentals_reply(session: AsyncSession, query_text: str) -> ResearchAnswer | None:
    """A covered company's annual figures as filed with the SEC. None
    (fall through) unless the question names a figure and exactly one
    covered company. The year is the fiscal year ending in it (the period's
    end date, stated in full); a year Talvrin holds no filing for is said
    so, never answered with another year's figure."""
    if session is None:
        return None
    asked = [m for m, (pattern, _) in _FUNDAMENTALS.items() if pattern.search(query_text)]
    if not asked:
        return None
    match = await _match_equity_instrument(session, query_text)
    if match is None:
        return None
    if isinstance(match, EquityResolution):
        return _clarify_equity_reply(match)
    instrument, alias_value = match
    if not await _display_allowed(session, "sec.edgar"):
        return _default_reply(f"{instrument.name} filed figures")
    year_match = _FISCAL_YEAR.search(query_text)
    year = int(year_match.group(1)) if year_match else None

    now = dt.datetime.now(dt.UTC)
    rows: list[tuple[str, str]] = [("Company", instrument.name), ("Ticker", alias_value)]
    sentences: list[str] = []
    missing: list[str] = []
    cited: list[AcceptedFact] = []
    for metric_id in asked:
        label = _FUNDAMENTALS[metric_id][1]
        facts = (
            await session.execute(
                select(AcceptedFact).where(
                    AcceptedFact.subject_id == instrument.id,
                    AcceptedFact.metric_id == metric_id,
                    AcceptedFact.status == "ACTIVE",
                )
            )
        ).scalars().all()
        chosen = [
            f for f in facts
            if year is None or dt.date.fromisoformat(f.value["period_end"]).year == year
        ]
        if not chosen:
            missing.append(label.lower())
            continue
        fact = max(chosen, key=lambda f: f.value["period_end"])
        v = fact.value
        amount = _fundamental_amount(v["value"], v["unit"])
        period = (
            f"the fiscal year {v['period_start']} to {v['period_end']}" if v["period_start"]
            else f"the year end {v['period_end']}"
        )
        sentences.append(
            f"{label} {'were' if label == 'Total assets' else 'was'} {amount} for {period}, "
            "as reported by the company in its "
            f"{v['form']} filed on {v['filed']}."
        )
        rows += [
            (label, amount),
            (f"{label} — period", f"{v['period_start'] or '—'} to {v['period_end']}"),
            (f"{label} — filing", f"{v['form']} {v['accession']}, filed {v['filed']}"),
            (f"{label} — reported as", f"{v['taxonomy']}:{v['concept']}"),
        ]
        cited.append(fact)

    if not cited:
        when = f" for fiscal {year}" if year else ""
        return ResearchAnswer(
            text=(
                f"Talvrin holds no SEC filing of {', '.join(missing)} for {instrument.name}"
                f"{when}, so no figure is shown."
            ),
            facts=None,
            citations=[],
            note=None,
            allowed_output_type=AllowedOutputType.NEUTRAL_EDUCATION,
            evidence_bundle_id=None,
        )

    bundle = EvidenceBundle(
        purpose_type="FACTUAL_EXPLANATION", knowledge_time=now, status="ASSEMBLING"
    )
    session.add(bundle)
    await session.flush()
    for fact in cited:
        session.add(
            EvidenceMember(evidence_bundle_id=bundle.id, kind="FACT", accepted_fact_id=fact.id)
        )
    text = f"{instrument.name} ({alias_value}): " + " ".join(sentences)
    if missing:
        when = f" for fiscal {year}" if year else ""
        text += f" Talvrin holds no SEC filing of {', '.join(missing)}{when}."
    newest = max(cited, key=lambda f: f.knowledge_range.lower or now)
    known = newest.knowledge_range.lower or now
    pill = compute_freshness(metric_id=newest.metric_id, knowledge_time=known, now=now)
    return ResearchAnswer(
        text=text,
        facts=FactTable(title=f"{instrument.name} — figures as filed with the SEC", rows=rows),
        citations=[
            Citation(
                label=f"SEC EDGAR — {f.value['form']} {f.value['accession']}",
                meta=(
                    f"Filed {f.value['filed']}"
                    + (f", accepted {f.value['accepted_at']}" if f.value.get("accepted_at") else "")
                    + "; figures as reported by the company"
                ),
                pill=pill,
                kind="link",
                url=f.value.get("source_url") or _filing_url(f.value["cik"], f.value["accession"]),
            )
            for f in {f.value["accession"]: f for f in cited}.values()
        ],
        note=None,
        allowed_output_type=AllowedOutputType.FACTUAL_EVIDENCE,
        evidence_bundle_id=bundle.id,
    )


async def _equity_price_reply(session: AsyncSession, query_text: str) -> ResearchAnswer | None:
    """Returns None (never a reply) when the query doesn't deterministically
    match exactly one onboarded equity - the caller falls through to the
    next intent branch rather than treating "no company mentioned" as a
    data gap worth a NEUTRAL_EDUCATION reply of its own.
    """
    if session is None:
        return None
    if (several := await _equities_price_reply(session, query_text)) is not None:
        return several
    match = await _match_equity_instrument(session, query_text)
    if match is None:
        return None
    if isinstance(match, EquityResolution):
        return _clarify_equity_reply(match)
    instrument, alias_value = match

    if not await _display_allowed(session, "twelve-data.equity"):
        return _default_reply(f"{instrument.name} share price")

    now = dt.datetime.now(dt.UTC)
    fact = await latest_accepted_fact(
        session, subject_id=instrument.id, metric_id=METRIC_EQUITY_EOD_PRICE
    )
    if fact is None:
        return _default_reply(f"{instrument.name} share price")

    assert fact.knowledge_range.lower is not None  # our own rows always set this
    knowledge_time = fact.knowledge_range.lower
    close_price = _format_equity_price(fact.value["close_price"])
    currency_code = fact.value["currency_code"]
    # equity_ingest sets valid_range to exactly the trading day this close
    # belongs to, which is what "closed at ... on" means - not the
    # knowledge time, which is when Talvrin fetched it (usually next day).
    trade_day = fact.valid_range.lower
    trade_date = trade_day.date().isoformat() if trade_day is not None else None

    rows = [
        ("Instrument", instrument.name),
        ("Ticker", alias_value),
        ("Close price", f"{close_price} {currency_code}"),
    ]
    if trade_date is not None:
        rows.append(("Trade date", trade_date))

    bundle = EvidenceBundle(
        purpose_type="FACTUAL_EXPLANATION", knowledge_time=now, status="ASSEMBLING"
    )
    session.add(bundle)
    await session.flush()
    session.add(EvidenceMember(evidence_bundle_id=bundle.id, kind="FACT", accepted_fact_id=fact.id))

    pill = compute_freshness(
        metric_id=METRIC_EQUITY_EOD_PRICE, knowledge_time=knowledge_time, now=now
    )
    on_date = f" on {trade_date}" if trade_date is not None else ""
    return ResearchAnswer(
        text=f"{instrument.name} ({alias_value}) closed at {close_price} {currency_code}{on_date}.",
        facts=FactTable(title=f"{instrument.name} — end-of-day price", rows=rows),
        citations=[
            Citation(
                label="Twelve Data — end-of-day equity price",
                meta=f"As of {knowledge_time.isoformat()}",
                pill=pill,
                kind="link",
                url="https://twelvedata.com/",
            )
        ],
        note=_staleness_note(pill=pill, recorded_at=knowledge_time, now=now),
        allowed_output_type=AllowedOutputType.FACTUAL_EVIDENCE,
        evidence_bundle_id=bundle.id,
    )


_MACRO_COUNTRY_LABELS: dict[str, str] = {"GBR": "United Kingdom", "USA": "United States"}


def _format_macro_value(metric_id: str, raw_value: str) -> str:
    value = Decimal(raw_value)
    if metric_id == "MACRO_CPI":
        return f"{value:.2f}%"
    return f"${value:,.0f}"


def _macro_period_text(series: _MacroSeries, period: str) -> str:
    """"October 2026" for a monthly "2026-10"; the year as given otherwise."""
    if series.monthly:
        try:
            return dt.datetime.strptime(period, "%Y-%m").strftime("%B %Y")
        except ValueError:
            return period
    return period


async def _macro_reply(session: AsyncSession, metric_id: str, country: str) -> ResearchAnswer:
    """The latest value of one indicator, from the best series that has
    data (see _MACRO_SERIES). A yearly figure says which year it is and
    that it is the newest year published, so a 2023 figure is never read
    as this year's (found live 2026-12-14)."""
    country_label = _MACRO_COUNTRY_LABELS[country]
    if not await _display_allowed(session, "dbnomics.macro"):
        best = _MACRO_SERIES[(metric_id, country)][0]
        return _default_reply(f"{best.indicator_label} — {country_label}")
    series, fact = await _macro_series_with_data(session, metric_id, country)
    if fact is None:
        return _default_reply(f"{series.indicator_label} — {country_label}")

    now = dt.datetime.now(dt.UTC)
    assert fact.knowledge_range.lower is not None  # our own rows always set this
    knowledge_time = fact.knowledge_range.lower
    formatted_value = _format_macro_value(metric_id, fact.value["value"])
    period = _macro_period_text(series, str(fact.value["period"]))

    rows = [
        ("Country", country_label),
        ("Indicator", series.indicator_label),
        ("Period", period),
        ("Value", formatted_value),
    ]

    bundle = EvidenceBundle(
        purpose_type="FACTUAL_EXPLANATION", knowledge_time=now, status="ASSEMBLING"
    )
    session.add(bundle)
    await session.flush()
    session.add(EvidenceMember(evidence_bundle_id=bundle.id, kind="FACT", accepted_fact_id=fact.id))

    text = f"{country_label} {series.indicator_label}, {period}: {formatted_value}."
    if series.monthly:
        text += f" This is the latest month published by the {series.citation_label.split(' —')[0]}."
    else:
        text += f" {period} is the newest year this yearly World Bank series has published."

    return ResearchAnswer(
        text=text,
        facts=FactTable(title=f"{country_label} — {series.indicator_label}", rows=rows),
        citations=[
            Citation(
                label=series.citation_label,
                meta=f"As of {knowledge_time.isoformat()}",
                pill=compute_freshness(metric_id=metric_id, knowledge_time=knowledge_time, now=now),
                kind="link",
                url=series.citation_url,
            )
        ],
        note=None,
        allowed_output_type=AllowedOutputType.FACTUAL_EVIDENCE,
        evidence_bundle_id=bundle.id,
    )


async def _pdp_permits(
    session: AsyncSession,
    *,
    principal_id: uuid.UUID | None,
    account_id: uuid.UUID | None,
    requested_output_type: AllowedOutputType,
) -> bool:
    ctx = PolicyContext(
        principal_id=principal_id,
        account_id=account_id,
        jurisdiction_code=DEV_JURISDICTION,
        capability_code=RESEARCH_CAPABILITY_CODE,
        requested_output_type=requested_output_type,
    )
    decision = await evaluate(session, ctx)
    return decision.is_permit


_POLICY_BLOCKED_REPLY = ResearchAnswer(
    text="This response is not currently permitted.",
    facts=None,
    citations=[],
    note="Blocked by policy — see the platform's policy decision log for the reason.",
    allowed_output_type=AllowedOutputType.NEUTRAL_EDUCATION,
    evidence_bundle_id=None,
)


#: The frontend prepends this wrapper to the wire query whenever the user has
#: an asset "tagged" in the compose box (App.tsx's `wireQuery`), on every
#: message sent while that tag is active - including ones with nothing to do
#: with the tagged asset. No backend code has ever intentionally parsed this
#: format (confirmed: nothing in this codebase references "Tagged Asset"), so
#: it was reaching the keyword classifiers below as untouched text - a tagged
#: Apple caused a live "what is CPI" question to be classified as an equity
#: query because the wrapper itself contains "Apple"/"AAPL". Stripped here so
#: classification and every downstream branch sees only the real question.
_TAGGED_ASSET_CONTEXT_PREFIX = re.compile(r"^\[Context: Tagged Asset [^\]]*\]\.\s*Query:\s*", re.I)

logger = logging.getLogger(__name__)


def strip_tagged_context(text: str) -> str:
    """The user's own words, without the frontend's tagged-asset prefix."""
    return _TAGGED_ASSET_CONTEXT_PREFIX.sub("", text, count=1)


_COMPARE_PATTERN = re.compile(r"\b(?:compare[sd]?|comparison|vs\.?|versus|against)\b", re.I)
#: Gilt names that contain "Treasury" ("4¼% Treasury Stock 2036") and so
#: must not count as a mention of US Treasuries.
_UK_TREASURY_NAME_PATTERN = re.compile(r"\btreasury\s+(?:stock|gilt)\b", re.I)


def _mentions_us_treasury_anywhere(text: str) -> bool:
    """_TREASURY_PATTERN without _mentions_treasury's "not if gilts are
    mentioned too" guard, which is what a two-market question needs. A bare
    "10Y" does not count here: beside a gilt it is the gilt's tenor ("UK 10Y
    gilt spot rate" was told its US side was missing, 2026-12-27)."""
    return bool(_US_TREASURY_ANYWHERE_PATTERN.search(_UK_TREASURY_NAME_PATTERN.sub(" ", text)))


_US_TREASURY_ANYWHERE_PATTERN = re.compile(
    r"\bus\s*treasur(?:y|ies)\b|\btreasury\s*(?:yield|note|bill|bond)s?\b"
    r"|\bus\s*10y\b|\bus\s*10[- ]?year\b|\bt-note\b|\bconstant maturity\b"
    r"|\btreasuries\b|\b\d{1,2}\s*-?\s*(?:y|years?)\s+treasury\b",
    re.I,
)


# "over 90 days", "over the last 3 months", "in the past 6 weeks". A
# comparison asked over a window used to get the single-day spread with the
# window silently dropped (2.8 holdout run, 2026-12-27).
_COMPARISON_WINDOW_PATTERN = re.compile(
    r"\b(?:over|in|during|for)\s+(?:the\s+)?(?:last\s+|past\s+|previous\s+)?"
    r"(\d{1,4})\s*(days?|weeks?|months?|years?)\b",
    re.I,
)


def _comparison_window_days(text: str, today: dt.date | None = None) -> int | None:
    """The window a comparison names, in calendar days back from today; None
    when it names none. Months and years count exact calendar days."""
    match = _COMPARISON_WINDOW_PATTERN.search(text)
    if match is None:
        return None
    count, unit = int(match.group(1)), match.group(2).lower()
    if count < 1:
        return None
    if unit.startswith("day"):
        return count
    if unit.startswith("week"):
        return count * 7
    today = today or dt.datetime.now(dt.UTC).date()
    months = count if unit.startswith("month") else count * 12
    year, month = divmod(today.year * 12 + today.month - 1 - months, 12)
    month += 1
    day = min(today.day, calendar.monthrange(year, month)[1])
    return (today - dt.date(year, month, day)).days


def comparison_window_days(text: str, today: dt.date | None = None) -> int | None:
    """Public form of _comparison_window_days, for the run planner's check
    that a proposed comparison uses the window the question states."""
    return _comparison_window_days(text, today)


# "the UK and US 5-year yields", "UK 10-year yield vs the US 10-year": the
# two markets named as countries, with no "gilt" or "Treasury" - that went
# to the UK curve alone and the US side went unmentioned (2026-12-27).
_UK_TERM = r"(?:uk|u\.k\.|british|britain)"
_US_TERM = r"(?:us|u\.s\.|american)"
_PAIR_JOIN = r"(?:and|vs\.?|versus|with|against|to|&)\s+(?:the\s+)?"
_UK_US_PAIR_PATTERN = re.compile(
    rf"\b{_UK_TERM}\b[^.?!]{{0,40}}\b{_PAIR_JOIN}{_US_TERM}\b"
    rf"|\b{_US_TERM}\b[^.?!]{{0,40}}\b{_PAIR_JOIN}{_UK_TERM}\b",
    re.I,
)
_RATE_WORD_PATTERN = re.compile(r"\b(?:yields?|rates?|curves?)\b", re.I)


def _names_uk_and_us_yields(text: str) -> bool:
    """Both the UK and US rate markets asked about: by gilt and Treasury, or
    by country with a yield/rate/curve word."""
    if _mentions_gilt(text) and _mentions_us_treasury_anywhere(text):
        return True
    return bool(_UK_US_PAIR_PATTERN.search(text)) and bool(_RATE_WORD_PATTERN.search(text))


def _is_uk_us_yield_comparison(text: str) -> bool:
    return bool(_COMPARE_PATTERN.search(text)) and _names_uk_and_us_yields(text)


# What a question can ask for that an answer may lack (TAL-GAP-001 G03/G06,
# plan item 1.4). Live 2026-12-08, each came back as a nearby answer with no
# word about the missing part: duration/DV01 (gilt terms only), a 50 bp
# shock (gilt terms only), Apple's P/E (the close price only).
_RISK_METRIC_TERMS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("modified duration", re.compile(r"\bmodified\s+duration\b", re.I)),
    ("Macaulay duration", re.compile(r"\bmacaulay\b", re.I)),
    ("duration", re.compile(r"(?<!modified )(?<!macaulay )\bduration\b", re.I)),
    ("DV01", re.compile(r"\b(?:dv01|pv01|dollar\s+duration)\b", re.I)),
    ("convexity", re.compile(r"\bconvexity\b", re.I)),
)
_SCENARIO_PATTERN = re.compile(
    r"\b(?:what\s+if|if|suppose|scenario|shock(?:ed|s)?|stress)\b"
    r".*?(?:[+-]?\d+(?:\.\d+)?\s*(?:bp|bps|basis\s+points?)\b|\bshock)",
    re.I | re.S,
)
_SCENARIO_SIZE_PATTERN = re.compile(r"[+-]?\d+(?:\.\d+)?\s*(?:bp|bps|basis\s+points?)\b", re.I)
# A yield shock stated in a question (plan item 2.2): "what if ... rose 50
# bp", "suppose yields fell by 0.25 percentage points", "if its yield were
# 6%", "what if yields doubled". Only the wording below counts; a coupon
# such as "4 1/4%" is never read as a yield.
_SHOCK_CUE = re.compile(
    r"\b(?:what\s+if|if|suppose|supposing|assum(?:e|ing)|scenario|shock(?:ed|s)?|stress)\b",
    re.I,
)
_RISE = r"rose|rises?|rising|risen|up|increase[sd]?|increasing|higher|climb(?:s|ed)?|jump(?:s|ed)?"
_FALL = (
    r"fell|falls?|falling|fallen|down|decrease[sd]?|decreasing|lower|drop(?:s|ped)?|"
    r"declin(?:e|es|ed)"
)
_SHOCK_UNIT = (
    r"(?P<unit>bps?|basis\s+points?|percentage\s+points?|pp|%|per\s*cent|percent)?"
)
_SHOCK_MOVE = re.compile(
    rf"\b(?P<dir>{_RISE}|{_FALL})\s+(?:by\s+)?(?:another\s+|a\s+further\s+)?"
    rf"(?P<num>\d+(?:\.\d+)?)\s*{_SHOCK_UNIT}(?![\w%])",
    re.I,
)
_SHOCK_SIGNED = re.compile(
    r"(?<![\w.])(?P<num>[+-]\d+(?:\.\d+)?)\s*(?P<unit>bps?|basis\s+points?|percentage\s+points?|pp)\b",
    re.I,
)
_SHOCK_SET = re.compile(
    r"\byields?\s+(?:of|at|to|were|was|is|became|hit|reach(?:ed|es)?|went\s+to|moved\s+to)\s+"
    r"(?P<num>\d+(?:\.\d+)?)\s*(?P<unit>%|per\s*cent|percent)?(?![\w%])",
    re.I,
)
_SHOCK_FACTOR = re.compile(
    r"\byields?\s+(?P<word>doubled?|halved?|tripled?)\b|"
    r"\b(?P<word2>doubl|halv|tripl)(?:e|es|ed|ing)\s+(?:the\s+|its\s+)?yields?\b",
    re.I,
)
_FACTORS = {"doubl": Decimal(2), "halv": Decimal("0.5"), "tripl": Decimal(3)}


def _shock_unit(raw: str | None, *, setting: bool) -> str | None:
    """bp / pct, or None when the unit is missing or ambiguous. A bare "%"
    on a move ("rose 1%") could mean a percentage point or 1% of the yield,
    so it is ambiguous; on a level ("a yield of 6%") it is plain."""
    unit = (raw or "").lower().replace(" ", "")
    if unit in ("bp", "bps", "basispoint", "basispoints"):
        return None if setting else gilt_yield_shock.UNIT_BP
    if unit in ("percentagepoint", "percentagepoints", "pp"):
        return None if setting else gilt_yield_shock.UNIT_PCT
    if unit in ("%", "percent"):
        return gilt_yield_shock.UNIT_PCT if setting else None
    return None


def parse_yield_shock(text: str) -> gilt_yield_shock.YieldShock | None:
    """The yield shock a question states, or None if it states none. A move
    with no unit, or a bare "%", comes back with unit None: the scenario
    then says it needs a unit, rather than guessing one."""
    if not _SHOCK_CUE.search(text):
        return None
    if (m := _SHOCK_SIGNED.search(text)) is not None:
        return gilt_yield_shock.YieldShock(
            gilt_yield_shock.OPERATION_ADD, Decimal(m["num"]),
            _shock_unit(m["unit"], setting=False),
        )
    if (m := _SHOCK_MOVE.search(text)) is not None and re.search(
        r"\byields?\b|\brates?\b", text, re.I
    ):
        size = Decimal(m["num"])
        falling = re.fullmatch(_FALL, m["dir"], re.I) is not None
        return gilt_yield_shock.YieldShock(
            gilt_yield_shock.OPERATION_ADD, -size if falling else size,
            _shock_unit(m["unit"], setting=False),
        )
    if (m := _SHOCK_SET.search(text)) is not None:
        return gilt_yield_shock.YieldShock(
            gilt_yield_shock.OPERATION_SET, Decimal(m["num"]),
            _shock_unit(m["unit"], setting=True),
        )
    if (m := _SHOCK_FACTOR.search(text)) is not None:
        word = (m["word"] or m["word2"]).lower()
        factor = next(v for k, v in _FACTORS.items() if word.startswith(k))
        return gilt_yield_shock.YieldShock(
            gilt_yield_shock.OPERATION_MULTIPLY, factor, gilt_yield_shock.UNIT_FACTOR
        )
    return None


_FUNDAMENTAL_TERMS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("P/E ratio", re.compile(r"\bp\s*/\s*e\b|\bpe\s+ratio\b|price[\s-]+to[\s-]+earnings", re.I)),
    ("earnings per share", re.compile(r"\beps\b|earnings\s+per\s+share", re.I)),
    # Not "sales": "UK retail sales" is a macro question.
    ("revenue", re.compile(r"\brevenues?\b", re.I)),
    ("market capitalisation", re.compile(r"\bmarket\s+cap(?:itali[sz]ation)?\b", re.I)),
    ("dividend yield", re.compile(r"\bdividend\s+yield\b", re.I)),
    ("margins", re.compile(r"\b(?:gross|operating|net|profit)\s+margins?\b", re.I)),
    ("EBITDA", re.compile(r"\bebitda\b", re.I)),
    ("free cash flow", re.compile(r"\bfree\s+cash\s+flow\b|\bfcf\b", re.I)),
    ("buybacks", re.compile(r"\bbuy\s*backs?\b|share\s+repurchases?", re.I)),
)


_FILED_FUNDAMENTALS = frozenset({"revenue", "earnings per share"})


def _join_terms(terms: list[str]) -> str:
    """"P/E ratio", "P/E ratio and revenue", "a, b and c" - with the first
    letter capitalised, since it starts a sentence."""
    joined = terms[0] if len(terms) == 1 else f"{', '.join(terms[:-1])} and {terms[-1]}"
    return joined[:1].upper() + joined[1:]


def _answer_mentions(answer: ResearchAnswer, needle: str) -> bool:
    haystack = " ".join(
        [answer.facts.title if answer.facts else ""]
        + [label for label, _ in (answer.facts.rows if answer.facts else [])]
        + [c.label for c in answer.citations]
    ).lower()
    return needle.lower() in haystack


def _unanswered_parts(query_text: str, answer: ResearchAnswer) -> tuple[str, ...]:
    """Sentences naming each part of the question the answer leaves out.
    Only for an answer with facts: a refusal or "not connected" reply
    already says it can't answer, and has nothing partial to qualify."""
    if answer.facts is None:
        return ()
    parts: list[str] = []

    risk = [
        name for name, pattern in _RISK_METRIC_TERMS
        if pattern.search(query_text) and not _answer_mentions(answer, name.split()[-1])
    ]
    if "modified duration" in risk or "Macaulay duration" in risk:
        risk = [r for r in risk if r != "duration"]
    if risk:
        parts.append(
            f"{_join_terms(risk)} {'is' if len(risk) == 1 else 'are'} not in this answer: "
            "Talvrin has no calculated risk metrics for this instrument yet."
        )

    if _SCENARIO_PATTERN.search(query_text) and not _answer_mentions(answer, "scenario"):
        size = _SCENARIO_SIZE_PATTERN.search(query_text)
        move = f"a {size.group(0).strip()} move" if size else "the scenario you describe"
        parts.append(
            f"The effect of {move} is not calculated here: Talvrin runs yield scenarios "
            "for a named UK gilt or US Treasury note or bond - for example \"what if the "
            "4 1/4% 2036 gilt's yield rose 50 bp?\" - so this answer shows current data only."
        )

    fundamentals = [
        name for name, pattern in _FUNDAMENTAL_TERMS
        if pattern.search(query_text) and not _answer_mentions(answer, name)
    ]
    # Revenue and diluted EPS are held as filed with the SEC (plan item 5.1)
    # for the covered shares; the rest are not held at all.
    filed = [name for name in fundamentals if name in _FILED_FUNDAMENTALS]
    unheld = [name for name in fundamentals if name not in _FILED_FUNDAMENTALS]
    if filed:
        parts.append(
            f"{_join_terms(filed)} {'is' if len(filed) == 1 else 'are'} not in this answer: "
            "ask for it on its own, for example \"Apple revenue for fiscal 2026\"."
        )
    if unheld:
        parts.append(
            f"{_join_terms(unheld)} {'is' if len(unheld) == 1 else 'are'} not available: "
            "Talvrin holds daily closing prices and, for the shares it covers, annual "
            "revenue, net income, basic and diluted earnings per share and total assets as filed "
            "with the SEC."
        )

    if _names_uk_and_us_yields(query_text):
        has_uk = _answer_mentions(answer, "gilt") or _answer_mentions(answer, "Bank of England")
        has_us = _answer_mentions(answer, "Treasury")
        if has_uk and not has_us:
            parts.append(
                "The US Treasury side is not in this answer, which covers the UK gilt "
                "curve only. Ask about the US Treasury curve separately."
            )
        elif has_us and not has_uk:
            parts.append(
                "The UK gilt side is not in this answer, which covers the US Treasury "
                "curve only. Ask about the UK gilt curve separately."
            )

    # "What is the US 10-year par yield and what is the GBP/USD exchange
    # rate?" is one part to the splitters (never at "and"), so one branch
    # answered and the other half went unmentioned (2026-12-25 E2E, D5).
    is_fx_answer = _answer_mentions(answer, "exchange rate")
    if _mentions_fx(query_text) and not is_fx_answer:
        parts.append(
            "The GBP/USD exchange rate is not in this answer. Ask about it separately."
        )
    elif is_fx_answer and (
        _mentions_treasury(query_text) or _mentions_gilt(query_text)
        or _mentions_yield_curve(query_text)
    ):
        parts.append(
            "Only the GBP/USD exchange rate is in this answer. Ask about the yields "
            "separately."
        )
    return tuple(parts)


_TREASURY_CUSIP_PATTERN = re.compile(r"\b(912[0-9A-Z]{6})\b")
_COUPON_PATTERN = re.compile(r"(\d{1,2})(?:\.(\d{1,4}))?\s*([¼½¾⅛⅜⅝⅞])?\s*(?:%|percent\b)", re.I)
_UNICODE_FRACTIONS = {
    "¼": Decimal("0.25"),
    "½": Decimal("0.5"),
    "¾": Decimal("0.75"),
    "⅛": Decimal("0.125"),
    "⅜": Decimal("0.375"),
    "⅝": Decimal("0.625"),
    "⅞": Decimal("0.875"),
}
_MATURITY_YEAR_PATTERN = re.compile(r"\b(20[2-9]\d)\b")
_MONTHS = (
    "january",
    "february",
    "march",
    "april",
    "may",
    "june",
    "july",
    "august",
    "september",
    "october",
    "november",
    "december",
)
_TREASURY_RISK_TYPES = frozenset({"Note", "Bond"})


def _mentioned_coupon(text: str) -> Decimal | None:
    match = _COUPON_PATTERN.search(text)
    if match is None:
        return None
    whole, decimals, fraction = match.groups()
    value = Decimal(f"{whole}.{decimals}" if decimals else whole)
    if fraction:
        value += _UNICODE_FRACTIONS[fraction]
    return value


def _mentioned_month(text: str) -> int | None:
    lower = text.lower()
    for index, name in enumerate(_MONTHS, start=1):
        if re.search(rf"\b{name[:3]}(?:{name[3:]})?\b", lower):
            return index
    return None


async def _treasury_security_matches(
    session: AsyncSession, query_text: str
) -> list[tuple[uuid.UUID, str, AcceptedFact]]:
    """(instrument_id, CUSIP, reference-terms fact) for every onboarded US
    Treasury the question names: by CUSIP, or by coupon plus maturity year
    (and month, when given). Deterministic exact matching only."""
    cusip_match = _TREASURY_CUSIP_PATTERN.search(query_text.upper())
    coupon = _mentioned_coupon(query_text)
    year_match = _MATURITY_YEAR_PATTERN.search(query_text)
    if cusip_match is None and not (
        _mentions_treasury(query_text) and coupon is not None and year_match is not None
    ):
        return []

    query = (
        select(InstrumentAlias.instrument_id, InstrumentAlias.alias_value, AcceptedFact)
        .join(AcceptedFact, AcceptedFact.subject_id == InstrumentAlias.instrument_id)
        .where(
            InstrumentAlias.alias_type == "CUSIP",
            AcceptedFact.metric_id == METRIC_TREASURY_SECURITY_REFERENCE_TERMS,
            AcceptedFact.status == "ACTIVE",
        )
    )
    if cusip_match is not None:
        query = query.where(InstrumentAlias.alias_value == cusip_match.group(1))
    rows = [(r[0], r[1], r[2]) for r in (await session.execute(query)).all()]
    if cusip_match is not None:
        return rows[:1]

    assert coupon is not None and year_match is not None
    month = _mentioned_month(query_text)
    found = []
    for instrument_id, cusip, fact in rows:
        try:
            fact_coupon = Decimal(str(fact.value.get("coupon_rate")))
        except InvalidOperation:
            continue
        maturity = str(fact.value.get("maturity_date", ""))
        if fact_coupon != coupon or not maturity.startswith(f"{year_match.group(1)}-"):
            continue
        if month is not None and int(maturity[5:7]) != month:
            continue
        found.append((instrument_id, cusip, fact))
    return sorted(found, key=lambda row: str(row[2].value.get("maturity_date")))


def _treasury_security_name(terms: dict[str, Any]) -> str:
    # Bills are discount securities: TreasuryDirect gives them no coupon
    # (asking about one by CUSIP used to crash on the missing key).
    if terms.get("coupon_rate") is None:
        term = terms.get("security_term")
        kind = f"{terms.get('security_type', 'security')}{f' ({term})' if term else ''}"
        return f"US Treasury {kind}, maturing {terms['maturity_date']}"
    return (
        f"{Decimal(str(terms['coupon_rate'])).normalize():f}% US Treasury "
        f"{terms.get('security_type', 'security')}, maturing {terms['maturity_date']}"
    )


def _treasury_coupon_text(terms: dict[str, Any]) -> str:
    if terms.get("coupon_rate") is None:
        rate = terms.get("high_rate")
        return f"None - discount bill{f' (auction high rate {rate}%)' if rate else ''}"
    return f"{Decimal(str(terms['coupon_rate'])).normalize():f}% semi-annual"


async def _treasury_security_reply(session: AsyncSession, query_text: str) -> ResearchAnswer | None:
    """One named US Treasury: its terms, FedInvest end-of-day price, and
    yield/duration/DV01 calculated from that price. None when the question
    names no specific onboarded Treasury, so the caller falls through to
    the curve answer."""
    if session is None:
        return None
    matches = await _treasury_security_matches(session, query_text)
    if not matches:
        return None
    if not await _display_allowed(session, "treasurydirect.securities"):
        return _default_reply("US Treasury security terms")
    if len(matches) > 1:
        listed = "; ".join(
            f"{_treasury_security_name(fact.value)} (CUSIP {cusip})"
            for _, cusip, fact in matches[:10]
        )
        return ResearchAnswer(
            text=(
                f"That matches {len(matches)} US Treasuries Talvrin covers: {listed}. "
                "Which one do you mean? Ask again with its CUSIP or maturity month."
            ),
            facts=None,
            citations=[],
            note=None,
            allowed_output_type=AllowedOutputType.NEUTRAL_EDUCATION,
            evidence_bundle_id=None,
        )

    instrument_id, cusip, terms = matches[0]
    now = dt.datetime.now(dt.UTC)
    security_type = str(terms.value.get("security_type"))
    rows: list[tuple[str, str]] = [
        ("Security", _treasury_security_name(terms.value)),
        ("CUSIP", cusip),
        ("Type", security_type),
        ("Original term", str(terms.value.get("security_term", "unknown"))),
        ("Coupon", _treasury_coupon_text(terms.value)),
        ("Maturity", str(terms.value["maturity_date"])),
        ("Day count", "Actual/Actual"),
        ("Currency", "USD"),
    ]
    assert terms.knowledge_range.lower is not None  # our own rows always set this
    citations = [
        Citation(
            label="TreasuryDirect — securities data",
            meta=f"Accepted fact, knowledge-time {terms.knowledge_range.lower.isoformat()}",
            pill=compute_freshness(
                metric_id=METRIC_TREASURY_SECURITY_REFERENCE_TERMS,
                knowledge_time=terms.knowledge_range.lower,
                now=now,
            ),
            kind="doc",
            url="https://www.treasurydirect.gov/auctions/auction-query/",
        )
    ]
    bundle = EvidenceBundle(
        purpose_type="FACTUAL_EXPLANATION", knowledge_time=now, status="ASSEMBLING"
    )
    session.add(bundle)
    await session.flush()
    session.add(
        EvidenceMember(evidence_bundle_id=bundle.id, kind="FACT", accepted_fact_id=terms.id)
    )

    note = None
    if await _display_allowed(session, "treasurydirect.fedinvest-prices"):
        price = await latest_accepted_fact(
            session, subject_id=instrument_id, metric_id=METRIC_TREASURY_EOD_PRICE
        )
        if price is not None:
            rows.append(
                (
                    "End-of-day price (FedInvest)",
                    f"{Decimal(str(price.value['clean_price'])):.6f} per $100 face",
                )
            )
            rows.append(("Price date", str(price.value.get("price_date"))))
            assert price.knowledge_range.lower is not None
            citations.append(
                Citation(
                    label="US Treasury end-of-day price (TreasuryDirect FedInvest)",
                    meta=(
                        f"Price date {price.value.get('price_date')} — the Treasury's own "
                        "end-of-day valuation, not an exchange close"
                    ),
                    pill=compute_freshness(
                        metric_id=METRIC_TREASURY_EOD_PRICE,
                        knowledge_time=price.knowledge_range.lower,
                        now=now,
                    ),
                    kind="link",
                    url="https://www.treasurydirect.gov/GA-FI/FedInvest/selectSecurityPriceDate",
                )
            )
            session.add(
                EvidenceMember(evidence_bundle_id=bundle.id, kind="FACT", accepted_fact_id=price.id)
            )
            risk = await latest_calculation_result(
                session, subject_id=instrument_id, metric_id=METRIC_TREASURY_RISK_METRICS
            )
            if risk is not None and risk.as_of_date.isoformat() == price.value.get("price_date"):
                outputs = risk.value["outputs"]
                rows.append(("Yield to maturity", f"{Decimal(outputs['yield_pct']):.3f}%"))
                rows.append(
                    ("Modified duration", f"{Decimal(outputs['modified_duration']):.2f} yrs")
                )
                rows.append(
                    ("Macaulay duration", f"{Decimal(outputs['macaulay_duration']):.2f} yrs")
                )
                rows.append(("DV01", f"${Decimal(outputs['dv01']):.4f} per $100 face"))
                rows.append(("Convexity", f"{Decimal(outputs['convexity']):.2f} yr²"))
                citations.append(
                    Citation(
                        label="Calculated by Talvrin — treasury_risk_metrics_v1",
                        meta=(
                            f"As of {risk.as_of_date.isoformat()} — from the FedInvest "
                            "price, Treasury price/yield formula (31 CFR 356 App. B)"
                        ),
                        pill="SOURCE",
                        kind="book",
                    )
                )
                session.add(
                    EvidenceMember(
                        evidence_bundle_id=bundle.id,
                        kind="CALCULATION",
                        calculation_result_id=risk.id,
                    )
                )
            elif security_type not in _TREASURY_RISK_TYPES:
                note = (
                    f"Yield, duration and DV01 are calculated for Treasury Notes and "
                    f"Bonds only, not {security_type}s."
                )

    return ResearchAnswer(
        text=(
            f"Here are the accepted terms for the {_treasury_security_name(terms.value)}"
            f" (CUSIP {cusip}). Each value below resolves to its source — open Evidence "
            "to trace any of them."
        ),
        facts=FactTable(title="US Treasury security", rows=rows),
        citations=citations,
        note=note,
        allowed_output_type=AllowedOutputType.FACTUAL_EVIDENCE,
        evidence_bundle_id=bundle.id,
    )


async def _dispatch_answer(
    session: AsyncSession, query_text: str, http: httpx.AsyncClient | None
) -> ResearchAnswer:
    """The big intent-classification chain, pulled out of
    assemble_research_answer so that function can wrap this call in a
    safety net - this part alone is where every keyword/regex branch and
    every per-branch DB query lives, i.e. the real surface area for an
    unanticipated bug in any one of them.
    """
    if _is_advice(query_text):
        answer = _advice_reply()
    elif _is_greeting(query_text):
        answer = _greeting_reply()
    elif _is_closing(query_text):
        answer = _closing_reply()
    elif _is_help_request(query_text):
        answer = _help_reply()
    elif _is_about_request(query_text):
        answer = _about_reply()
    elif (hypothesis := parse_hypothesis(query_text)) is not None:
        # A stated hypothesis with an explicit date range (plan item 2.4).
        # Checked before the historical and change branches: "did the
        # 10-year gilt yield rise every day from ... to ...?" names a date
        # and a series, and those branches would show one day's value or
        # the latest change instead of testing the proposition.
        answer = await _hypothesis_reply(session, hypothesis)
    elif (
        (mention := equity_hypothesis_mention(query_text)) is not None
        and (equity_answer := await _equity_hypothesis_reply(session, query_text, mention))
        is not None
    ):
        # The same, about one share's closing price: the share is resolved
        # to exactly one listing first, or the user is asked which.
        answer = equity_answer
    elif (relationship := untested_relationship(query_text)) is not None:
        # A cause or association over a date range, about no one series it
        # can test: say why, never show today's figures instead (D3).
        answer = _untested_relationship_reply(relationship)
    elif (historical_cutoff := _mentioned_historical_cutoff(query_text)) is not None:
        # Checked before every other keyword branch: a historical question
        # ("what did Talvrin know on 15 September 2026?") can still mention
        # "gilt"/"treasury"/"yield curve", and those branches only ever
        # reconstruct TODAY's current state - routing here first is what
        # lets _historical_reply re-apply the same subject keywords against
        # a genuine point-in-time reconstruction instead.
        answer = dataclasses.replace(
            await _historical_reply(session, query_text, historical_cutoff, http),
            fallback=False,
            historical_cutoff=historical_cutoff,
        )
    elif _mentions_change_query(query_text):
        # Checked before every other keyword branch, same reasoning as the
        # historical branch above: "what's changed in the gilt yield
        # curve?" still mentions "gilt"/"yield curve", and those branches
        # only ever show today's single current state, never a before/
        # after comparison.
        answer = await _change_detection_reply(session, query_text)
    elif _mentions_holding_period_return(query_text):
        # Checked before _mentions_isin/_mentions_gilt: a return question
        # ("what was my return on GB0032452392 from ... to ...?") still
        # names an ISIN and the word "gilt", and those branches only ever
        # show current reference facts, never a two-date return.
        answer = await _holding_period_return_reply(session, query_text)
    elif (shock := parse_yield_shock(query_text)) is not None and (
        _mentions_gilt(query_text) or _mentioned_isin(query_text) is not None
    ) and not _mentions_treasury(query_text):
        # A stated yield shock on a named gilt (plan item 2.2). Checked
        # before the gilt and ISIN branches, which only show current data.
        answer = await _chat_scenario_reply(session, query_text, shock)
    elif (shock := parse_yield_shock(query_text)) is not None and (
        _mentions_treasury(query_text)
        or _TREASURY_CUSIP_PATTERN.search(query_text.upper()) is not None
    ):
        # The same for a named US Treasury Note or Bond, before the Treasury
        # security branch, which only shows current data.
        answer = await _chat_treasury_scenario_reply(session, query_text, shock)
    elif (
        _is_uk_us_yield_comparison(query_text)
        and (window_days := _comparison_window_days(query_text)) is not None
        and window_days <= series_service.MAX_DAYS
        and (tenor := _requested_tenor_years(query_text)) is not None
        and f"UK {tenor}Y Gilt" in benchmark_service.BENCHMARKS_BY_SYMBOL
        and f"US {tenor}Y Treasury" in benchmark_service.BENCHMARKS_BY_SYMBOL
    ):
        # The two yields over the window the question names, not one day's
        # spread with the window dropped.
        answer = await series_comparison_reply(
            session, left=f"UK {tenor}Y Gilt", right=f"US {tenor}Y Treasury", days=window_days
        )
    elif _SPREAD_TRIGGER_PATTERN.search(query_text) and (
        _mentions_treasury(query_text) or _mentions_gilt(query_text)
    ):
        answer = await _gilt_treasury_spread_reply(session, query_text)
    elif _is_uk_us_yield_comparison(query_text):
        # "Compare the UK 10-year gilt yield with the US 10-year Treasury
        # yield" used to reach the UK curve branch and come back UK-only
        # (live 2026-12-08). The spread reply states both yields; if it
        # can't (spec not approved, a curve missing), the UK curve answer
        # it used to get is still better than nothing, and
        # _unanswered_parts then names the missing US side.
        answer = await _gilt_treasury_spread_reply(session, query_text)
        if answer.facts is None:
            answer = await _yield_curve_reply(session, query_text)
    elif _mentions_day_count(query_text):
        answer = await _day_count_reply(session)
    elif _mentions_ex_dividend(query_text):
        answer = await _ex_dividend_reply(session)
    elif _is_treasury_inventory_query(query_text):
        # "How many US Treasuries" used to reach the curve reply, and "how
        # many treasuries do you cover" the no-data reply (2026-12-14).
        # Checked before the gilt list branches so "how many gilts and US
        # treasuries" answers both counts instead of gilts alone.
        answer = await _treasury_inventory_reply(session, query_text)
    elif _is_gilt_year_list_query(query_text) and not _mentions_yield_curve(query_text):
        # "What gilts mature in 2026?" is a list request: show every match
        # in that year rather than the singular resolver's disambiguation
        # prompt (or a one-instrument answer that composition can turn into
        # an invented second instrument). _GILT_YEAR_LIST_PATTERN's own
        # "what/which/list ... gilts" alternative is loose enough to also
        # match "what's the yield curve for gilts?" - that's a curve
        # question that merely names gilts, not a list-of-gilts question,
        # and the yield-curve branch two cases below must win it instead
        # (found via test_yield_curve_query_takes_priority_over_gilt_facts,
        # which started failing the moment this gilt-inventory feature's
        # own checks began running ahead of the pre-existing yield-curve
        # one - a merge-order regression, not a new bug in either side).
        answer = await _gilt_inventory_reply(session, query_text)
    elif _mentioned_year(query_text) is None and not _mentions_yield_curve(query_text) and (
        _mentioned_decade(query_text) is not None
        or _is_gilt_inventory_query(query_text)
    ):
        # Inventory/list questions are checked before the single-instrument
        # gilt branch: "show me all onboarded gilts" names no year and would
        # otherwise fall through to the one-instrument seed fallback.
        answer = await _gilt_inventory_reply(session, query_text)
    elif _mentions_accrued(query_text):
        answer = await _document_backed_accrued_reply(session) or _accrued_reply()
    elif (treasury_security := await _treasury_security_reply(session, query_text)) is not None:
        # A named Treasury (CUSIP, or coupon + maturity year) gets its own
        # terms/price/duration answer; everything else Treasury-shaped
        # still reaches the curve reply below.
        answer = treasury_security
    elif _mentions_treasury(query_text):
        # Checked before _mentions_yield_curve: that pattern's generic
        # "<N> year ... yield" fallback (added for a UK gilt-tenor miss)
        # also matches "US 10 year treasury yield" - found live, 2026-10-22,
        # misrouting a genuine Treasury question to the UK curve reply.
        # Safe to check first because _mentions_treasury already excludes
        # anything gilt-related (its own "gilt"/"glit"/_mentions_gilt
        # guard), so nothing intended for the UK branch is stolen here.
        answer = await _treasury_yield_curve_reply(session, query_text)
    elif _mentions_yield_curve(query_text):
        answer = await _yield_curve_reply(session, query_text)
    elif _mentions_fx(query_text):
        answer = await _fx_rate_reply(session)
    elif (macro_match := _mentioned_macro_series(query_text)) is not None:
        answer = await _macro_reply(session, *macro_match)
    elif (fundamentals := await _fundamentals_reply(session, query_text)) is not None:
        # Before the price branch: "Apple revenue 2026" names a covered
        # share too, and must not be answered with a closing price.
        answer = fundamentals
    elif (equity_answer := await _equity_price_reply(session, query_text)) is not None:
        answer = equity_answer
    elif (isin := _mentioned_isin(query_text)) is not None:
        # F2: checked before the keyword branches so an ISIN resolves to
        # the instrument it names, whether or not the query also says
        # "gilt" - never the seed gilt (the gilt branch's no-year
        # default) and never the document catch-all.
        answer = await _isin_reply(session, query_text=query_text, isin=isin)
    elif _mentions_market_structure(query_text):
        # Checked before _mentions_gilt - see _MARKET_STRUCTURE_PATTERN's
        # own comment for the real "Gilt-Edged Market Maker" misroute
        # this guards against.
        answer = await _document_backed_market_structure_reply(
            session, query_text, http
        ) or _default_reply(query_text)
    elif _mentions_gilt(query_text):
        if _prefers_document_explanation(query_text):
            # F12: an explanation-framed question that merely mentions
            # "gilt" - the instrument-facts branch can only ever render
            # one gilt's data table, which is never an answer to
            # "how"/"why". Document corpus first; fall back to the gilt
            # facts when nothing there matches, so this is never worse
            # than the pre-F12 routing.
            answer = (
                await _document_backed_fallback_reply(session, query_text, http)
                or await _gilt_facts_reply(session, query_text)
            )
        else:
            answer = await _gilt_facts_reply(session, query_text)
    elif _mentions_etf(query_text):
        answer = _not_yet_connected_reply(query_text, asset_class="ETFs")
    elif _mentions_crypto(query_text):
        answer = _not_yet_connected_reply(query_text, asset_class="cryptocurrencies")
    elif _mentions_commodity(query_text):
        answer = _not_yet_connected_reply(query_text, asset_class="commodities")
    elif _mentions_ipo(query_text):
        answer = _not_yet_connected_reply(query_text, asset_class="IPOs")
    elif _mentions_mutual_fund(query_text):
        answer = _not_yet_connected_reply(query_text, asset_class="mutual funds")
    elif _mentions_global_index(query_text):
        answer = _not_yet_connected_reply(query_text, asset_class="global market indices")
    elif _mentions_deep_equity(query_text):
        if (symbol := _uncovered_price_symbol(query_text)) is not None:
            answer = await _unsupported_ticker_reply(session, symbol)
        else:
            answer = _not_yet_connected_reply(
                query_text, asset_class="equity fundamentals / deep research"
            )
    elif (cashtag := _mentioned_cashtag_ticker(query_text)) is not None:
        # E2 (2026-11-10 UAT gap analysis): checked last among the specific
        # branches - a cashtag surviving every earlier check (including the
        # real _equity_price_reply match above) is confirmed unsupported or
        # ambiguous, never "no instrument named at all".
        answer = await _unsupported_ticker_reply(session, cashtag)
    elif (bare_ticker := _bare_price_ticker(query_text)) is not None:
        answer = await _unsupported_ticker_reply(session, bare_ticker)
    else:
        document_answer = await _document_backed_fallback_reply(session, query_text, http)
        answer = (
            dataclasses.replace(document_answer, fallback=True)
            if document_answer is not None
            else _default_reply(query_text)
        )
    return answer


async def assemble_research_answer(
    session: AsyncSession,
    *,
    query_text: str,
    principal_id: uuid.UUID | None,
    account_id: uuid.UUID | None,
    http: httpx.AsyncClient | None = None,
) -> ResearchAnswer:
    """`http` is optional and only used by the catch-all document-search
    fallback (semantic search needs an outbound call to Gemini) - every
    other branch works identically without it, and passing None just
    means the fallback degrades to lexical-only search, never an error.
    """
    query_text = _TAGGED_ASSET_CONTEXT_PREFIX.sub("", query_text, count=1)
    try:
        answer = await _dispatch_answer(session, query_text, http)
    except Exception:
        # Defense in depth: an unanticipated bug in any single branch of
        # _dispatch_answer's classification chain must still produce the
        # platform's normal, honest "ask within these limits" reply, never
        # a raw internal error - found live, 2026-10-28: two real chat
        # queries surfaced "An internal error occurred" instead of this.
        # The real exception is still logged here, not silently discarded.
        logger.exception(
            "assemble_research_answer: dispatch failed for query %r", query_text
        )
        answer = _default_reply(query_text)

    permitted = await _pdp_permits(
        session,
        principal_id=principal_id,
        account_id=account_id,
        requested_output_type=answer.allowed_output_type,
    )
    if not permitted:
        return _POLICY_BLOCKED_REPLY

    unanswered = _unanswered_parts(query_text, answer)
    return dataclasses.replace(answer, unanswered=unanswered) if unanswered else answer


# ------------------------------------------------- research-run step answers
#
# Answers for research-run steps (research/runs/operators.py) that work on an
# already-resolved subject rather than free text. Built from the same facts
# and calculation results as the chat answers, with an evidence bundle, and
# gated through the PDP like assemble_research_answer.

#: Risk measures a calculate_metric step may ask for, and their labels.
RISK_MEASURES: dict[str, str] = {
    "yield": "Yield to maturity",
    "modified_duration": "Modified duration",
    "macaulay_duration": "Macaulay duration",
    "dv01": "DV01",
    "convexity": "Convexity",
}
_RISK_OUTPUT_KEYS = {
    "yield": "yield_pct",
    "modified_duration": "modified_duration",
    "macaulay_duration": "macaulay_duration",
    "dv01": "dv01",
    "convexity": "convexity",
}
#: The market-price gilt metrics (TAL-FI-GILT-001) name their outputs
#: "<measure>_full" and carry no yield.
_GILT_MARKET_OUTPUT_KEYS = {
    "modified_duration": "modified_duration_full",
    "macaulay_duration": "macaulay_duration_full",
    "dv01": "dv01_full",
    "convexity": "convexity_full",
}


def _format_measure(measure: str, value: Decimal, currency_code: str) -> str:
    if measure == "yield":
        return f"{value:.3f}%"
    if measure in ("modified_duration", "macaulay_duration"):
        return f"{value:.2f} yrs"
    if measure == "dv01":
        if currency_code == "GBP":
            return f"£{value:.4f} per £100 nominal"
        return f"${value:.4f} per $100 face"
    return f"{value:.2f} yr²"


async def _gated(
    session: AsyncSession,
    answer: ResearchAnswer,
    *,
    principal_id: uuid.UUID | None,
    account_id: uuid.UUID | None,
) -> ResearchAnswer:
    permitted = await _pdp_permits(
        session,
        principal_id=principal_id,
        account_id=account_id,
        requested_output_type=answer.allowed_output_type,
    )
    return answer if permitted else _POLICY_BLOCKED_REPLY


def _step_no_data(text: str) -> ResearchAnswer:
    return ResearchAnswer(
        text=text,
        facts=None,
        citations=[],
        note=None,
        allowed_output_type=AllowedOutputType.NEUTRAL_EDUCATION,
        evidence_bundle_id=None,
    )


async def instrument_measure_answer(
    session: AsyncSession,
    *,
    instrument_id: uuid.UUID,
    measure: str,
    principal_id: uuid.UUID | None,
    account_id: uuid.UUID | None,
) -> ResearchAnswer:
    """One risk measure (RISK_MEASURES) for one gilt or US Treasury, from
    its latest calculation result. Gilts follow the chat's rule
    (_gilt_risk_results): the market-price figure when it is current,
    otherwise the labelled model estimate. Nothing is computed here; a
    bond with no result says so."""
    label = RISK_MEASURES[measure]
    instrument = await session.get(Instrument, instrument_id)
    if instrument is None:
        return _step_no_data(f"No {label.lower()} is available: the instrument was not found.")
    name = instrument.name
    if not instrument.instrument_type.startswith("FI_SOVEREIGN"):
        return _step_no_data(
            f"No {label.lower()} is available for {name}: Talvrin calculates yield, "
            "duration and DV01 for gilts and US Treasury notes and bonds only."
        )

    now = dt.datetime.now(dt.UTC)
    chosen: CalculationResult | None = None
    value: str | None = None
    estimate = False
    citation: Citation | None = None
    if instrument.currency_code == "GBP":
        market, model = await _gilt_risk_results(session, instrument_id)
        if (
            market is not None
            and measure in _GILT_MARKET_OUTPUT_KEYS
            and market.value["outputs"]["calculation_status"] in ("OK", "EX_DIVIDEND")
        ):
            chosen, value = market, market.value["outputs"][_GILT_MARKET_OUTPUT_KEYS[measure]]
            citation = Citation(
                label="Calculated by Talvrin — TAL-FI-GILT-001 v1.0",
                meta=(
                    f"As of {market.as_of_date.isoformat()} — derived analytic, "
                    "not a published market figure"
                ),
                pill="SOURCE",
                kind="book",
            )
        elif model is not None:
            chosen, value, estimate = model, model.value["outputs"][_RISK_OUTPUT_KEYS[measure]], True
            citation = Citation(
                label="Talvrin model estimate — duration and DV01 from the BoE-curve model price",
                meta=(
                    f"As of {model.as_of_date.isoformat()} — a model estimate, "
                    "not calculated from a market price"
                ),
                pill="SOURCE",
                kind="book",
            )
    elif await _display_allowed(session, "treasurydirect.fedinvest-prices"):
        risk = await latest_calculation_result(
            session, subject_id=instrument_id, metric_id=METRIC_TREASURY_RISK_METRICS
        )
        if risk is not None:
            chosen, value = risk, risk.value["outputs"][_RISK_OUTPUT_KEYS[measure]]
            citation = Citation(
                label="Calculated by Talvrin — treasury_risk_metrics_v1",
                meta=(
                    f"As of {risk.as_of_date.isoformat()} — from the FedInvest price, "
                    "Treasury price/yield formula (31 CFR 356 App. B)"
                ),
                pill="SOURCE",
                kind="book",
            )
    if chosen is None or value is None or citation is None:
        return await _gated(
            session,
            _step_no_data(
                f"No {label.lower()} is available for {name}: Talvrin holds no current "
                "calculation for it."
            ),
            principal_id=principal_id,
            account_id=account_id,
        )

    formatted = _format_measure(measure, Decimal(str(value)), instrument.currency_code)
    shown_label = f"{label} (model estimate)" if estimate else label
    bundle = EvidenceBundle(
        purpose_type="FACTUAL_EXPLANATION", knowledge_time=now, status="ASSEMBLING"
    )
    session.add(bundle)
    await session.flush()
    session.add(
        EvidenceMember(
            evidence_bundle_id=bundle.id, kind="CALCULATION", calculation_result_id=chosen.id
        )
    )
    as_of = chosen.as_of_date.isoformat()
    answer = ResearchAnswer(
        # "DV01" keeps its capitals; "Modified duration" reads mid-sentence.
        text=(
            f"{name}: {shown_label if measure == 'dv01' else shown_label[0].lower() + shown_label[1:]}"
            f" {formatted}, as of {as_of}."
        ),
        facts=FactTable(
            title=f"{name} — {label}",
            rows=[("Instrument", name), (shown_label, formatted), ("As of", as_of)],
        ),
        citations=[citation],
        note=(
            "A model estimate from the Bank of England curve, not from a market price."
            if estimate
            else None
        ),
        allowed_output_type=AllowedOutputType.FACTUAL_EVIDENCE,
        evidence_bundle_id=bundle.id,
    )
    return await _gated(session, answer, principal_id=principal_id, account_id=account_id)


_SCENARIO_REFUSALS = {
    gilt_yield_shock_scenario.METHOD_UNAPPROVED: (
        "Scenarios are not available yet: the scenario method has not passed its approval "
        "checks."
    ),
    gilt_yield_shock_scenario.NO_BASELINE: (
        "Talvrin holds no current yield and price calculation for it to start from."
    ),
    gilt_yield_shock_scenario.BASELINE_INCONSISTENT: (
        "its stored calculation could not be reproduced exactly, so no scenario is run "
        "from it."
    ),
    gilt_yield_shock.UNIT_AMBIGUOUS: (
        "the change needs a unit - for example +50 bp, -0.25 percentage points, or "
        "\"a yield of 5%\"."
    ),
    gilt_yield_shock.INVALID_DOMAIN: (
        "that yield is outside what the bond price formula can price."
    ),
    gilt_yield_shock.OUT_OF_RANGE: (
        "scenarios cover a move of up to 500 bp, to a yield between -1% and 20%."
    ),
}


def shock_phrase(shock: gilt_yield_shock.YieldShock) -> str:
    """The shock in words: "rose by 50 bp", "were 6.5%", ..."""
    value = shock.value
    if shock.operation == gilt_yield_shock.OPERATION_ADD:
        verb = "rose" if value >= 0 else "fell"
        size = abs(value).normalize()
        if shock.unit == gilt_yield_shock.UNIT_BP:
            return f"{verb} by {size:f} bp"
        return f"{verb} by {size:f} percentage point{'' if size == 1 else 's'}"
    if shock.operation == gilt_yield_shock.OPERATION_SET:
        return f"were {value.normalize():f}%"
    return f"were {value.normalize():f} times its level"


async def _chat_scenario_reply(
    session: AsyncSession, query_text: str, shock: gilt_yield_shock.YieldShock
) -> ResearchAnswer:
    """A typed scenario question: the gilt it names (by ISIN, or by maturity
    year narrowed by its exact name - the gilt answer's own deterministic
    rule), then _scenario_reply. Never a guessed gilt."""
    def ask(text: str) -> ResearchAnswer:
        return _step_no_data(text)

    if not await _display_allowed(session, "uk-dmo.gilts"):
        return _default_reply("gilt reference facts")
    if (isin := _mentioned_isin(query_text)) is not None:
        resolved = await resolve_instrument_by_isin(session, isin)
        if isinstance(resolved, UnresolvedIdentity):
            return ask(f"I don't have {isin} in Talvrin's reference data, so I can't run a "
                       "scenario for it.")
        return await _scenario_reply(session, instrument_id=resolved.instrument_id, shock=shock)

    year = _mentioned_year(query_text)
    if year is None:
        return ask("Which gilt should the scenario use? Name it by ISIN or maturity year - "
                   "for example \"what if the 4 1/4% 2036 gilt's yield rose 50 bp?\"")
    matches = await _gilts_maturing_in(session, year=year, now=dt.datetime.now(dt.UTC))
    if not matches:
        return ask(f"I don't have reconciled data for a gilt maturing in {year}.")
    if len(matches) > 1:
        query_normalised = _normalise_coupon_text(query_text)
        narrowed = [
            (inst, fact) for inst, fact in matches
            if _normalise_coupon_text(str(fact.value["instrument_name"])) in query_normalised
        ]
        if len(narrowed) != 1:
            options = []
            for inst, fact in matches:
                isin_for_inst = await _isin_for_instrument(session, inst.id)
                options.append(f"{fact.value['instrument_name']} ({isin_for_inst})")
            names = "; ".join(options)
            return ask(f"More than one gilt matures in {year}: {names}. Which one should the "
                       "scenario use?")
        matches = narrowed
    return await _scenario_reply(session, instrument_id=matches[0][0].id, shock=shock)


async def _chat_treasury_scenario_reply(
    session: AsyncSession, query_text: str, shock: gilt_yield_shock.YieldShock
) -> ResearchAnswer:
    """A typed scenario question on a US Treasury: the one Treasury it names
    (by CUSIP, or by coupon and maturity - the Treasury answer's own exact
    rule), then _scenario_reply. Never a guessed Treasury."""
    if not await _display_allowed(session, "treasurydirect.securities"):
        return _default_reply("US Treasury security terms")
    # A stated yield level ("a yield of 5%") is not the coupon.
    named = _SHOCK_SET.sub(" ", query_text)
    matches = await _treasury_security_matches(session, named)
    if not matches:
        return _step_no_data(
            "Which Treasury should the scenario use? Name it by CUSIP, or by coupon and "
            "maturity - for example \"what if the 4.625% November 2028 Treasury note's "
            "yield rose 50 bp?\""
        )
    if len(matches) > 1:
        listed = "; ".join(
            f"{_treasury_security_name(fact.value)} (CUSIP {cusip})"
            for _, cusip, fact in matches[:10]
        )
        return _step_no_data(
            f"That matches {len(matches)} US Treasuries: {listed}. Which one should the "
            "scenario use? Ask again with its CUSIP or maturity month."
        )
    return await _scenario_reply(session, instrument_id=matches[0][0], shock=shock)


async def hypothesis_answer(
    session: AsyncSession,
    *,
    question: HypothesisQuestion,
    principal_id: uuid.UUID | None,
    account_id: uuid.UUID | None,
) -> ResearchAnswer:
    """_hypothesis_reply, gated through the PDP (for research-run steps; the
    chat gates every answer once, after dispatch)."""
    return await _gated(
        session,
        await _hypothesis_reply(session, question),
        principal_id=principal_id,
        account_id=account_id,
    )


async def scenario_answer(
    session: AsyncSession,
    *,
    instrument_id: uuid.UUID,
    shock: gilt_yield_shock.YieldShock,
    principal_id: uuid.UUID | None,
    account_id: uuid.UUID | None,
) -> ResearchAnswer:
    """_scenario_reply, gated through the PDP (for research-run steps; the
    chat gates every answer once, after dispatch)."""
    return await _gated(
        session,
        await _scenario_reply(session, instrument_id=instrument_id, shock=shock),
        principal_id=principal_id,
        account_id=account_id,
    )


async def _scenario_reply(
    session: AsyncSession, *, instrument_id: uuid.UUID, shock: gilt_yield_shock.YieldShock
) -> ResearchAnswer:
    """A yield-shock scenario for one conventional gilt (gilt_yield_shock_v1)
    or US Treasury Note or Bond (treasury_yield_shock_v1), plan item 2.2:
    the bond repriced at the shocked yield, beside the baseline it started
    from, with duration and convexity estimates labelled as approximations.
    A conditional calculation - never a forecast or a recommendation - and
    the baseline is never changed."""
    instrument = await session.get(Instrument, instrument_id)
    if instrument is None:
        return _step_no_data("No scenario is available: the instrument was not found.")
    name = instrument.name
    if not instrument.instrument_type.startswith("FI_SOVEREIGN") or (
        instrument.currency_code not in ("GBP", "USD")
    ):
        return _step_no_data(
            f"No scenario is available for {name}: yield scenarios cover UK gilts and US "
            "Treasury notes and bonds only."
        )
    if instrument.currency_code == "USD":
        return await _treasury_scenario_reply(
            session, instrument_id=instrument_id, name=name, shock=shock
        )

    # The baseline is the model estimate priced off the Bank of England curve
    # (its lineage holds only the gilt's terms; the curve is one hop further),
    # so the scenario is shown under the same check the model estimate itself
    # is (_gilt_risk_results) - and nothing is computed or stored without it.
    if not await _display_allowed(session, "boe.yield-curve"):
        return _step_no_data(
            f"No scenario is available for {name}: the curve data its starting price "
            "comes from may not be shown."
        )
    outcome = await gilt_yield_shock_scenario.run_gilt_yield_shock(
        session, instrument_id=instrument_id, shock=shock
    )
    if isinstance(outcome, gilt_yield_shock_scenario.ScenarioRefused):
        return _scenario_refusal(name, outcome)

    scenario = await session.get(CalculationResult, outcome.calculation_result_id)
    assert scenario is not None
    v = scenario.value
    out, base = v["outputs"], v["baseline"]
    y0, y1 = Decimal(base["yield_pct"]), Decimal(out["scenario_yield_pct"])
    p0, p1 = Decimal(out["baseline_dirty_price"]), Decimal(out["scenario_dirty_price"])
    change, rel = Decimal(out["absolute_change"]), Decimal(out["relative_change_pct"])
    first, second = Decimal(out["duration_estimate"]), Decimal(out["duration_convexity_estimate"])
    as_of = base["as_of_date"]
    estimate = bool(v.get("is_model_estimate"))
    phrase = shock_phrase(shock)
    direction = "rise" if change > 0 else "fall" if change < 0 else "stay"

    bundle = EvidenceBundle(
        purpose_type="FACTUAL_EXPLANATION", knowledge_time=dt.datetime.now(dt.UTC),
        status="ASSEMBLING",
    )
    session.add(bundle)
    await session.flush()
    session.add(
        EvidenceMember(
            evidence_bundle_id=bundle.id, kind="CALCULATION", calculation_result_id=scenario.id
        )
    )
    baseline_label = "Baseline (model estimate)" if estimate else "Baseline"
    isin = await _isin_for_instrument(session, instrument_id)
    answer = ResearchAnswer(
        text=(
            f"If {name}'s yield {phrase}, from {y0:.3f}% to {y1:.3f}%, its dirty price would "
            f"{direction} from £{p0:.2f} to £{p1:.2f} per £100 nominal "
            f"({change:+.2f}, {rel:+.2f}%), repriced with the DMO price/yield formula. "
            f"Duration alone would estimate {first:+.2f}; with convexity, {second:+.2f}."
        ),
        facts=FactTable(
            title=f"{name} — yield scenario",
            rows=[
                ("Instrument", name),
                *([("ISIN", isin)] if isin else []),
                (baseline_label, f"{y0:.3f}% yield, £{p0:.4f} dirty, as of {as_of}"),
                ("Scenario", f"yield {phrase}"),
                ("Scenario yield", f"{y1:.3f}%"),
                ("Scenario dirty price", f"£{p1:.4f}"),
                ("Change", f"{change:+.4f} ({rel:+.2f}%)"),
                ("Duration estimate (approximation)", f"{first:+.4f}"),
                ("Duration + convexity estimate (approximation)", f"{second:+.4f}"),
            ],
        ),
        citations=[
            Citation(
                label="Calculated by Talvrin — gilt_yield_shock_v1 (scenario)",
                meta=(
                    f"Conditional calculation from the {as_of} "
                    f"{'model estimate' if estimate else 'calculation'}; "
                    "DMO price/yield formula"
                ),
                pill="SOURCE",
                kind="book",
            )
        ],
        note=" ".join(v.get("limitations", [])),
        allowed_output_type=AllowedOutputType.CALCULATION_RESULT,
        evidence_bundle_id=bundle.id,
    )
    return answer


_HYPOTHESIS_REFUSALS = {
    "METHOD_UNAPPROVED": (
        "Hypothesis tests are not available yet: the test method has not passed its "
        "approval checks."
    ),
    hypothesis_test.NO_OBSERVATIONS: "Talvrin holds no values for it on those dates.",
    hypothesis_test.INVALID_RANGE: "the date range is not valid (the end is before the start, "
    "or it covers more than 400 dates).",
    hypothesis_test.UNKNOWN_SERIES: "Talvrin does not hold that series.",
}


async def _hypothesis_reply(
    session: AsyncSession, question: HypothesisQuestion
) -> ResearchAnswer:
    """Tests a stated hypothesis (plan item 2.4) and shows the outcome with
    the evidence on each side. Shown only while every source behind every
    value tested allows display; otherwise nothing about it is shown."""
    request = question.request
    outcome = await hypothesis_test.run_hypothesis_test(session, request)
    resolved = await hypothesis_test.resolve_series_in(session, request.series)
    label = resolved.label if resolved is not None else "that series"
    if isinstance(outcome, hypothesis_test.HypothesisRefused):
        reason = _HYPOTHESIS_REFUSALS.get(outcome.reason_code, "it could not be tested as stated.")
        if outcome.reason_code == "METHOD_UNAPPROVED":
            return _step_no_data(reason)
        return _step_no_data(f"Your hypothesis about the {label} cannot be tested: {reason}")

    result = await session.get(CalculationResult, outcome.calculation_result_id)
    assert result is not None
    bundle = EvidenceBundle(
        purpose_type="FACTUAL_EXPLANATION", knowledge_time=dt.datetime.now(dt.UTC),
        status="ASSEMBLING",
    )
    session.add(bundle)
    await session.flush()
    session.add(
        EvidenceMember(
            evidence_bundle_id=bundle.id, kind="CALCULATION", calculation_result_id=result.id
        )
    )
    await session.flush()
    if not (await bundles_permitting(session, bundle_ids=[bundle.id], action="display"))[
        bundle.id
    ]:
        return _step_no_data(
            f"Your hypothesis about the {label} cannot be shown: a source behind its values "
            "does not allow them to be displayed."
        )
    text, rows = describe_outcome(question.proposition, result.value)
    return ResearchAnswer(
        text=text,
        facts=FactTable(title=f"Hypothesis test - {label}", rows=rows),
        citations=[
            Citation(
                label="Tested by Talvrin - hypothesis_test_v1",
                meta=(
                    f"{result.value['observations']} {label} values Talvrin holds, "
                    f"{request.start.isoformat()} to {request.end.isoformat()}; exact "
                    "comparison, no values filled in"
                ),
                pill="SOURCE",
                kind="book",
            )
        ],
        note=(
            "A hypothesis outcome for the stated conditions: supported, contradicted or "
            "inconclusive. It is not a forecast, a rating or a recommendation."
        ),
        allowed_output_type=AllowedOutputType.CALCULATION_RESULT,
        evidence_bundle_id=bundle.id,
    )


def _untested_relationship_reply(reason: str) -> ResearchAnswer:
    return ResearchAnswer(
        text=(
            f"Inconclusive. {reason} To see how one series moved, name it and the dates, "
            'for example: "Did the 10-year gilt yield rise from 1 December 2026 to '
            '17 December 2026?"'
        ),
        facts=None,
        citations=[],
        note=None,
        allowed_output_type=AllowedOutputType.NEUTRAL_EDUCATION,
        evidence_bundle_id=None,
    )


async def _equity_hypothesis_reply(
    session: AsyncSession, query_text: str, mention: str
) -> ResearchAnswer | None:
    """A stated hypothesis about a share's closing price: the share must
    resolve to exactly one priced listing (the resolver every equity answer
    uses); several ask which one; none falls through (None)."""
    if session is None:
        return None
    match = await _match_equity_instrument(session, mention)
    if match is None:
        return None
    if isinstance(match, EquityResolution):
        return _clarify_equity_reply(match)
    _, ticker = match
    series = hypothesis_test.Series(hypothesis_test.SERIES_EQUITY, ticker)
    resolved = await hypothesis_test.resolve_series_in(session, series)
    if resolved is None:
        return None
    question = equity_hypothesis(
        query_text, ticker=ticker, label=resolved.label, unit=resolved.unit
    )
    return await _hypothesis_reply(session, question) if question is not None else None


def _scenario_refusal(
    name: str, outcome: gilt_yield_shock_scenario.ScenarioRefused
) -> ResearchAnswer:
    reason = _SCENARIO_REFUSALS.get(outcome.reason_code, "it could not be run.")
    if outcome.reason_code == gilt_yield_shock_scenario.METHOD_UNAPPROVED:
        return _step_no_data(reason)
    return _step_no_data(f"No scenario is available for {name}: {reason}")


async def _treasury_scenario_reply(
    session: AsyncSession,
    *,
    instrument_id: uuid.UUID,
    name: str,
    shock: gilt_yield_shock.YieldShock,
) -> ResearchAnswer:
    """_scenario_reply for a US Treasury Note or Bond: the baseline is the
    yield from the Treasury's own end-of-day price (FedInvest), so the
    scenario is shown under that price's display right - and nothing is
    computed or stored without it."""
    if not await _display_allowed(session, "treasurydirect.fedinvest-prices"):
        return _step_no_data(
            f"No scenario is available for {name}: the price its starting yield comes from "
            "may not be shown."
        )
    outcome = await treasury_yield_shock_scenario.run_treasury_yield_shock(
        session, instrument_id=instrument_id, shock=shock
    )
    if isinstance(outcome, treasury_yield_shock_scenario.ScenarioRefused):
        return _scenario_refusal(name, outcome)

    scenario = await session.get(CalculationResult, outcome.calculation_result_id)
    assert scenario is not None
    v = scenario.value
    out, base = v["outputs"], v["baseline"]
    y0, y1 = Decimal(base["yield_pct"]), Decimal(out["scenario_yield_pct"])
    p0, p1 = Decimal(out["baseline_dirty_price"]), Decimal(out["scenario_dirty_price"])
    change, rel = Decimal(out["absolute_change"]), Decimal(out["relative_change_pct"])
    first, second = Decimal(out["duration_estimate"]), Decimal(out["duration_convexity_estimate"])
    as_of = base["as_of_date"]
    phrase = shock_phrase(shock)
    direction = "rise" if change > 0 else "fall" if change < 0 else "stay"

    bundle = EvidenceBundle(
        purpose_type="FACTUAL_EXPLANATION", knowledge_time=dt.datetime.now(dt.UTC),
        status="ASSEMBLING",
    )
    session.add(bundle)
    await session.flush()
    session.add(
        EvidenceMember(
            evidence_bundle_id=bundle.id, kind="CALCULATION", calculation_result_id=scenario.id
        )
    )
    return ResearchAnswer(
        text=(
            f"If {name}'s yield {phrase}, from {y0:.3f}% to {y1:.3f}%, its dirty price would "
            f"{direction} from ${p0:.2f} to ${p1:.2f} per $100 face "
            f"({change:+.2f}, {rel:+.2f}%), repriced with the US Treasury price/yield formula. "
            f"Duration alone would estimate {first:+.2f}; with convexity, {second:+.2f}."
        ),
        facts=FactTable(
            title=f"{name} — yield scenario",
            rows=[
                ("Instrument", name),
                *([("CUSIP", str(v["inputs"]["cusip"]))] if v["inputs"].get("cusip") else []),
                ("Baseline", f"{y0:.3f}% yield, ${p0:.4f} dirty, as of {as_of}"),
                ("Scenario", f"yield {phrase}"),
                ("Scenario yield", f"{y1:.3f}%"),
                ("Scenario dirty price", f"${p1:.4f}"),
                ("Change", f"{change:+.4f} ({rel:+.2f}%)"),
                ("Duration estimate (approximation)", f"{first:+.4f}"),
                ("Duration + convexity estimate (approximation)", f"{second:+.4f}"),
            ],
        ),
        citations=[
            Citation(
                label="Calculated by Talvrin — treasury_yield_shock_v1 (scenario)",
                meta=(
                    f"Conditional calculation from the {as_of} US Treasury end-of-day price "
                    "(FedInvest); US Treasury price/yield formula (31 CFR 356 App. B)"
                ),
                pill="SOURCE",
                kind="book",
            )
        ],
        note=" ".join(v.get("limitations", [])),
        allowed_output_type=AllowedOutputType.CALCULATION_RESULT,
        evidence_bundle_id=bundle.id,
    )


def _series_value_text(value: Decimal, unit: str) -> str:
    if unit == series_service.UNIT_PRICE:
        return f"{value:.2f}"
    return format_benchmark_value(value, unit)


def _series_change_text(change: Decimal, unit: str) -> str:
    if unit == benchmark_service.UNIT_PERCENT:
        return f"{change:+.3f} percentage points"
    if unit == series_service.UNIT_PRICE:
        return f"{change:+.2f}"
    return f"{change:+.4f}"


async def series_comparison_answer(
    session: AsyncSession,
    *,
    left: str,
    right: str,
    days: int,
    principal_id: uuid.UUID | None,
    account_id: uuid.UUID | None,
) -> ResearchAnswer:
    """series_comparison_reply, gated (the run operator compare_series)."""
    answer = await series_comparison_reply(session, left=left, right=right, days=days)
    return await _gated(session, answer, principal_id=principal_id, account_id=account_id)


async def series_comparison_reply(
    session: AsyncSession, *, left: str, right: str, days: int
) -> ResearchAnswer:
    """Two series side by side over the last `days`: each one's latest
    value, its change over the window, and the gap between the two when
    they share a unit. Keys are what series_service accepts (a benchmark
    such as "UK 10Y Gilt", or an equity ticker). A series that is unknown,
    not displayable or empty in the window is named as unavailable."""
    series = await series_service.get_series(session, keys=[left, right], days=days)
    missing = [k for k in (left, right) if series.get(k) is None]
    if missing:
        return _step_no_data(
            "No comparison is available: no data for "
            + " or ".join(f'"{k}"' for k in missing)
            + f" in the last {days} days."
        )
    now = dt.datetime.now(dt.UTC)
    bundle = EvidenceBundle(
        purpose_type="FACTUAL_EXPLANATION", knowledge_time=now, status="ASSEMBLING"
    )
    session.add(bundle)
    await session.flush()

    rows: list[tuple[str, str]] = []
    citations: list[Citation] = []
    sentences: list[str] = []
    latest: dict[str, tuple[Decimal, str]] = {}
    for key in (left, right):
        s = series[key]
        assert s is not None
        first, last = s.points[0], s.points[-1]
        unit = s.unit
        latest[key] = (last.value, unit)
        value_text = _series_value_text(last.value, unit)
        if s.currency_code and unit == series_service.UNIT_PRICE:
            value_text = f"{value_text} {s.currency_code}"
        rows.append((f"{key} ({last.date.isoformat()})", value_text))
        change_text = _series_change_text(last.value - first.value, unit)
        rows.append((f"{key} change since {first.date.isoformat()}", change_text))
        sentences.append(
            f"{key} was {value_text} on {last.date.isoformat()} ({change_text} since "
            f"{first.date.isoformat()})."
        )
        for point in {first.fact_id, last.fact_id}:
            if point is not None:
                session.add(
                    EvidenceMember(evidence_bundle_id=bundle.id, kind="FACT", accepted_fact_id=point)
                )
        fact = await session.get(AcceptedFact, last.fact_id) if last.fact_id else None
        pill = (
            compute_freshness(
                metric_id=fact.metric_id, knowledge_time=fact.knowledge_range.lower, now=now
            )
            if fact is not None and fact.knowledge_range.lower is not None
            else "SOURCE"
        )
        citations.append(
            Citation(label=s.source, meta=f"Latest {last.date.isoformat()}", pill=pill, kind="link")
        )

    (_, lu), (_, ru) = latest[left], latest[right]
    if lu == ru and lu != series_service.UNIT_PRICE:
        # The gap is taken on one day both series have, never across two
        # different days (2.8 holdout run, 2026-12-27).
        left_s, right_s = series[left], series[right]
        assert left_s is not None and right_s is not None
        left_by_date = {p.date: p for p in left_s.points}
        right_by_date = {p.date: p for p in right_s.points}
        shared = left_by_date.keys() & right_by_date.keys()
        if shared:
            day = max(shared)
            left_p, right_p = left_by_date[day], right_by_date[day]
            gap = _series_change_text(left_p.value - right_p.value, lu).lstrip("+")
            cited = {
                p.fact_id
                for s in (left_s, right_s)
                for p in (s.points[0], s.points[-1])
            }
            for gap_point in (left_p, right_p):
                if gap_point.fact_id is not None and gap_point.fact_id not in cited:
                    session.add(
                        EvidenceMember(
                            evidence_bundle_id=bundle.id, kind="FACT",
                            accepted_fact_id=gap_point.fact_id,
                        )
                    )
            rows.append((f"{left} minus {right} ({day.isoformat()})", gap))
            sentences.append(
                f"On {day.isoformat()}, the latest date both have, {left} minus {right} "
                f"was {gap}."
            )
        else:
            sentences.append(
                f"{left} and {right} share no date in the last {days} days, so no gap "
                "between them is given."
            )

    answer = ResearchAnswer(
        text=f"Over the last {days} days: " + " ".join(sentences),
        facts=FactTable(title=f"{left} and {right}, last {days} days", rows=rows),
        citations=citations,
        note=None,
        allowed_output_type=AllowedOutputType.FACTUAL_EVIDENCE,
        evidence_bundle_id=bundle.id,
    )
    return answer


# ------------------------------------------------------------------ GET evidence


@dataclass(frozen=True)
class EvidenceItem:
    kind: str
    subject_type: str | None
    metric_id: str | None
    value: dict[str, object] | None
    basis: str | None
    # Knowledge/ingestion time ONLY - when Talvrin came to hold this exact
    # value, never the real-world date/period it describes (see
    # effective_time for that). Previously conflated for CALCULATION items
    # (as_of held the market-effective as_of_date, not a knowledge time at
    # all) - PRD P2's own traceability gap, fixed here: as_of is now always
    # "when Talvrin knew this", uniformly across every kind.
    as_of: str | None
    # Market-effective time - the real-world date/period this value
    # describes. Deliberately a SEPARATE field from as_of: the whole point
    # of showing both is that they can differ (an ingestion lag, or - for a
    # correction - the same effective date known at two different times).
    effective_time: str | None = None
    # Plain publisher/computation attribution (e.g. "Bank of England", or
    # "Talvrin calculation (gilt_price_yield_v1 v1)") - never a raw
    # rights-profile code or policy-engine identifier.
    source: str | None = None
    # A short, plain-language summary of what a user may do with this fact
    # beyond viewing it (export/redistribute/AI-composed use) - RIGHTS-001's
    # own per-action doctrine means "permitted to display" says nothing
    # about these, so they're surfaced explicitly rather than implied.
    # None when no governing rights profile can be resolved at all, never
    # a fabricated default (see _permitted_use_summary).
    permitted_use: str | None = None
    # DOCUMENT_SPAN only - a fact/calculation item is self-describing via
    # metric_id/value, but a document excerpt needs its own source title
    # and text to be renderable at all (see _resolve_bundle_items).
    document_title: str | None = None
    text: str | None = None
    # FACT only: a sentence saying which sources currently disagree about
    # this fact's period and what each says (market.conflicts) - None when
    # nothing disputes it.
    source_conflict: str | None = None


@dataclass(frozen=True)
class EvidenceDetail:
    evidence_bundle_id: uuid.UUID
    purpose_type: str
    status: str
    items: list[EvidenceItem]


async def is_message_visible(session: AsyncSession, *, message_id: uuid.UUID) -> bool:
    """True only if the message exists AND belongs to the caller's own
    account — RLS (applied per-request by identity.apply_rls_context)
    already filters out anyone else's rows, so a plain existence check is
    enough; there is no separate "exists but isn't yours" branch to write.
    """
    row = (
        await session.execute(
            text("SELECT 1 FROM research.message WHERE id = :id"), {"id": str(message_id)}
        )
    ).first()
    return row is not None


async def _resolve_document_span_item(
    session: AsyncSession, document_chunk_id: uuid.UUID
) -> EvidenceItem | None:
    """DOCUMENT_SPAN rendering - a document excerpt has no metric_id/value
    to be self-describing with, so its document title (+ page, when known)
    stands in for that, and the chunk's own text is what a reader (or an
    AI Gateway prompt) actually needs. Returns None if the chunk or its
    document chain can't be resolved - never a placeholder item, matching
    _assemble_chunk_evidence's own "degrade to no citation, never a
    guessed one" rule.
    """
    chunk = await session.get(DocumentChunk, document_chunk_id)
    if chunk is None:
        return None
    parsed = await session.get(ParsedDocumentVersion, chunk.parsed_document_version_id)
    version = await session.get(DocumentVersion, parsed.document_version_id) if parsed else None
    document = await session.get(Document, version.document_id) if version else None
    if document is None:
        return None

    title = f"{document.title}, page {chunk.page_start}" if chunk.page_start else document.title
    return EvidenceItem(
        kind="DOCUMENT_SPAN",
        subject_type=None,
        metric_id=None,
        value=None,
        basis=None,
        as_of=None,
        document_title=title,
        text=chunk.text_content,
    )


async def _resolve_bundle_items(session: AsyncSession, bundle_id: uuid.UUID) -> list[EvidenceItem]:
    """FACT/CALCULATION/DOCUMENT_SPAN rendering shared by every bundle
    reader - keyed on bundle_id, not research_message_id, so a bundle can
    be read before (or without ever) being attached to a persisted
    message.
    """
    members = (
        (
            await session.execute(
                select(EvidenceMember).where(EvidenceMember.evidence_bundle_id == bundle_id)
            )
        )
        .scalars()
        .all()
    )

    # Batched (WHERE id IN (...)) rather than one session.get() per member -
    # a bundle backing an AI-composed answer can have many members, and
    # this function is on the /research request path (via
    # get_evidence_bundle_items -> ai_gateway.evidence_path), not just a
    # script. Facts/results are looked up in a dict afterward so the
    # per-member loop below still emits items in the SAME order as
    # `members` - citation indices elsewhere are positional, so this must
    # never reorder.
    fact_ids = {
        m.accepted_fact_id for m in members if m.kind == "FACT" and m.accepted_fact_id is not None
    }
    result_ids = {
        m.calculation_result_id
        for m in members
        if m.kind == "CALCULATION" and m.calculation_result_id is not None
    }

    facts_by_id: dict[uuid.UUID, AcceptedFact] = {}
    if fact_ids:
        fact_rows = (
            (await session.execute(select(AcceptedFact).where(AcceptedFact.id.in_(fact_ids))))
            .scalars()
            .all()
        )
        facts_by_id = {fact.id: fact for fact in fact_rows}
    conflicts = await open_conflicts(session, list(fact_ids))

    results_by_id: dict[uuid.UUID, CalculationResult] = {}
    if result_ids:
        result_rows = (
            (
                await session.execute(
                    select(CalculationResult).where(CalculationResult.id.in_(result_ids))
                )
            )
            .scalars()
            .all()
        )
        results_by_id = {result.id: result for result in result_rows}

    items: list[EvidenceItem] = []
    for member in members:
        if member.kind == "FACT" and member.accepted_fact_id is not None:
            fact = facts_by_id.get(member.accepted_fact_id)
            if fact is not None:
                assert fact.knowledge_range.lower is not None  # our own rows always set this
                fact_rights_profile_ids, source_names = await _fact_provenance(session, fact.id)
                items.append(
                    EvidenceItem(
                        kind="FACT",
                        subject_type=fact.subject_type,
                        metric_id=fact.metric_id,
                        value=fact.value,
                        basis=None,
                        as_of=fact.knowledge_range.lower.isoformat(),
                        effective_time=(
                            fact.valid_range.lower.isoformat()
                            if fact.valid_range.lower is not None
                            else None
                        ),
                        source=", ".join(sorted(source_names)) if source_names else None,
                        permitted_use=await _permitted_use_summary(
                            session, fact_rights_profile_ids
                        ),
                        source_conflict=(
                            describe_conflict(conflicts[fact.id]) if fact.id in conflicts else None
                        ),
                    )
                )
        elif member.kind == "CALCULATION" and member.calculation_result_id is not None:
            result = results_by_id.get(member.calculation_result_id)
            if result is not None:
                input_fact_ids = (
                    (
                        await session.execute(
                            select(CalculationInput.accepted_fact_id).where(
                                CalculationInput.calculation_result_id == result.id
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                calc_rights_profile_ids: set[uuid.UUID] = set()
                for input_fact_id in input_fact_ids:
                    input_rights_ids, _ = await _fact_provenance(session, input_fact_id)
                    calc_rights_profile_ids |= input_rights_ids

                spec = await session.get(
                    CalculationSpecification, result.calculation_specification_id
                )
                spec_label = f"{spec.code} v{spec.version}" if spec is not None else "unknown spec"
                items.append(
                    EvidenceItem(
                        kind="CALCULATION",
                        subject_type=result.subject_type,
                        metric_id=result.metric_id,
                        value=result.value,
                        basis=result.basis,
                        # Knowledge time for a CALCULATION is when Talvrin
                        # computed it, NOT the market-effective date the
                        # calculation is for (that's effective_time, below)
                        # - previously conflated here, part of the gap this
                        # feature exists to close.
                        as_of=result.created_at.isoformat(),
                        effective_time=result.as_of_date.isoformat(),
                        source=f"Talvrin calculation ({spec_label})",
                        permitted_use=await _permitted_use_summary(
                            session, calc_rights_profile_ids
                        ),
                    )
                )
        elif member.kind == "DOCUMENT_SPAN" and member.document_chunk_id is not None:
            item = await _resolve_document_span_item(session, member.document_chunk_id)
            if item is not None:
                items.append(item)
    return items


async def get_evidence_bundle_items(
    session: AsyncSession, *, bundle_id: uuid.UUID
) -> list[EvidenceItem] | None:
    """Public read accessor for other modules (ai_gateway A1's grounding
    path) that need a bundle's resolved items directly by bundle_id - a
    bundle can be Gateway input before, or without ever, being linked to a
    persisted research message. None means no such bundle exists; an empty
    list means it exists but has no renderable items - callers must treat
    those differently (the latter is a real bundle with nothing usable in
    it, the former is a bad reference).
    """
    bundle = await session.get(EvidenceBundle, bundle_id)
    if bundle is None:
        return None
    return await _resolve_bundle_items(session, bundle_id)


async def source_conflict_notices(session: AsyncSession, *, bundle_id: uuid.UUID) -> list[str]:
    """Each open disagreement between sources behind a fact in the bundle,
    once (market.conflicts, TAL-GAP-001 G07). Empty when nothing is
    disputed."""
    items = await get_evidence_bundle_items(session, bundle_id=bundle_id)
    return list(dict.fromkeys(i.source_conflict for i in items or [] if i.source_conflict))


async def link_bundle_to_message(
    session: AsyncSession, *, bundle_id: uuid.UUID, message_id: uuid.UUID
) -> None:
    """Ties an answer's evidence bundle to the stored assistant message that
    shows it, so GET /research/{message_id}/evidence and the export check
    find it, and marks the bundle READY."""
    bundle = await session.get(EvidenceBundle, bundle_id)
    if bundle is not None:
        bundle.research_message_id = message_id
        bundle.status = "READY"


@dataclass(frozen=True)
class MessageHypothesis:
    calculation_result_id: uuid.UUID
    evidence_bundle_id: uuid.UUID


async def message_calculation_ids(
    session: AsyncSession, *, message_id: uuid.UUID
) -> set[uuid.UUID]:
    """The calculation results a stored chat answer cited (its evidence
    bundles' CALCULATION members). The caller has already established the
    message is the user's own."""
    return {
        result_id
        for result_id in (
            await session.execute(
                select(EvidenceMember.calculation_result_id)
                .join(EvidenceBundle, EvidenceBundle.id == EvidenceMember.evidence_bundle_id)
                .where(
                    EvidenceBundle.research_message_id == message_id,
                    EvidenceMember.kind == "CALCULATION",
                    EvidenceMember.calculation_result_id.is_not(None),
                )
            )
        ).scalars()
        if result_id is not None
    }


async def hypothesis_for_message(
    session: AsyncSession, *, message_id: uuid.UUID
) -> MessageHypothesis | None:
    """The hypothesis test a stored chat answer showed, with the evidence
    bundle it cited, or None if the answer was not one (plan item 2.4).
    The caller has already established the message is the user's own."""
    row = (
        await session.execute(
            select(EvidenceMember.calculation_result_id, EvidenceBundle.id)
            .join(EvidenceBundle, EvidenceBundle.id == EvidenceMember.evidence_bundle_id)
            .join(
                CalculationResult,
                CalculationResult.id == EvidenceMember.calculation_result_id,
            )
            .where(
                EvidenceBundle.research_message_id == message_id,
                EvidenceMember.kind == "CALCULATION",
                CalculationResult.metric_id == hypothesis_test.METRIC_HYPOTHESIS_TEST,
            )
            .limit(1)
        )
    ).first()
    if row is None or row[0] is None:
        return None
    return MessageHypothesis(calculation_result_id=row[0], evidence_bundle_id=row[1])


async def bundle_for_calculation(
    session: AsyncSession, *, calculation_result_id: uuid.UUID
) -> uuid.UUID:
    """A READY evidence bundle citing one calculation result, so its rights
    are checked like any answer's (a re-tested saved hypothesis)."""
    bundle = EvidenceBundle(
        purpose_type="FACTUAL_EXPLANATION", knowledge_time=dt.datetime.now(dt.UTC),
        status="ASSEMBLING",
    )
    session.add(bundle)
    await session.flush()
    session.add(
        EvidenceMember(
            evidence_bundle_id=bundle.id, kind="CALCULATION",
            calculation_result_id=calculation_result_id,
        )
    )
    await session.flush()
    # Sealed only once its member is in (migration 0056 refuses a member
    # added to a READY bundle).
    bundle.status = "READY"
    await session.flush()
    return bundle.id


async def get_evidence_for_message(
    session: AsyncSession, *, message_id: uuid.UUID
) -> EvidenceDetail | None:
    """None means this message genuinely has no evidence bundle - a normal
    case (e.g. an advice-redirect reply never assembles one), not an error.
    Callers must check is_message_visible() separately for the 404 case;
    this function assumes visibility has already been established.
    """
    bundle = (
        await session.execute(
            select(EvidenceBundle).where(EvidenceBundle.research_message_id == message_id)
        )
    ).scalar_one_or_none()
    if bundle is None:
        return None

    items = await _resolve_bundle_items(session, bundle.id)

    return EvidenceDetail(
        evidence_bundle_id=bundle.id,
        purpose_type=bundle.purpose_type,
        status=bundle.status,
        items=items,
    )


async def _bundles_rights_profile_ids(
    session: AsyncSession, bundle_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, tuple[set[uuid.UUID], bool]]:
    """For each bundle: every rights profile behind its members, and whether
    any member's governing profile could not be resolved at all (a fact with
    no linked observation, a calculation with no input facts, a document
    chunk whose version is gone) - the caller treats that as a deny.

    Four queries however many bundles and members: a shared chat is checked
    on every open, and one answer can cite dozens of facts.
    """
    if not bundle_ids:
        return {}
    ids = list(bundle_ids)
    member_rows = (
        await session.execute(
            select(EvidenceMember.evidence_bundle_id, EvidenceMember.id).where(
                EvidenceMember.evidence_bundle_id.in_(ids)
            )
        )
    ).all()
    per_member: dict[uuid.UUID, set[uuid.UUID]] = {row[1]: set() for row in member_rows}
    bundle_of = {row[1]: row[0] for row in member_rows}

    fact_rows = (
        await session.execute(
            select(EvidenceMember.id, SourceObservation.rights_profile_id)
            .join(
                FactObservationLink,
                FactObservationLink.accepted_fact_id == EvidenceMember.accepted_fact_id,
            )
            .join(
                SourceObservation,
                SourceObservation.id == FactObservationLink.source_observation_id,
            )
            .where(EvidenceMember.evidence_bundle_id.in_(ids), EvidenceMember.kind == "FACT")
        )
    ).all()
    calculation_rows = (
        await session.execute(
            select(EvidenceMember.id, SourceObservation.rights_profile_id)
            .join(
                CalculationInput,
                CalculationInput.calculation_result_id == EvidenceMember.calculation_result_id,
            )
            .join(
                FactObservationLink,
                FactObservationLink.accepted_fact_id == CalculationInput.accepted_fact_id,
            )
            .join(
                SourceObservation,
                SourceObservation.id == FactObservationLink.source_observation_id,
            )
            .where(
                EvidenceMember.evidence_bundle_id.in_(ids),
                EvidenceMember.kind == "CALCULATION",
            )
        )
    ).all()
    document_rows = (
        await session.execute(
            select(EvidenceMember.id, DocumentVersion.rights_profile_id)
            .join(DocumentChunk, DocumentChunk.id == EvidenceMember.document_chunk_id)
            .join(
                ParsedDocumentVersion,
                ParsedDocumentVersion.id == DocumentChunk.parsed_document_version_id,
            )
            .join(DocumentVersion, DocumentVersion.id == ParsedDocumentVersion.document_version_id)
            .where(
                EvidenceMember.evidence_bundle_id.in_(ids),
                EvidenceMember.kind == "DOCUMENT_SPAN",
            )
        )
    ).all()
    for member_id, profile_id in (*fact_rows, *calculation_rows, *document_rows):
        if profile_id is not None:
            per_member[member_id].add(profile_id)

    out: dict[uuid.UUID, tuple[set[uuid.UUID], bool]] = {
        bundle_id: (set(), False) for bundle_id in ids
    }
    for member_id, profiles in per_member.items():
        bundle_profiles, unresolved = out[bundle_of[member_id]]
        out[bundle_of[member_id]] = (bundle_profiles | profiles, unresolved or not profiles)
    return out


# V26 (item 1.11): shown in place of a stored answer whose source no longer
# allows display - the chat, a finished research job, a replayed request and
# the evidence panel all recheck at read time, never trusting what was
# allowed when the answer was first composed.
WITHHELD_FROM_DISPLAY = (
    "This answer is no longer shown: a source it cites has withdrawn permission "
    "to display its data in Talvrin."
)


async def messages_permitting(
    session: AsyncSession, *, message_ids: Sequence[uuid.UUID], action: RightsAction
) -> dict[uuid.UUID, bool]:
    """Whether each message may be used for `action` right now ("export" for
    a dossier, "redistribute" for a public share link), rechecked on every
    call so a source whose rights are withdrawn stops being exported or
    shared from then on (G13, item 1.8).

    A message is permitted only if every source behind every member of its
    evidence bundle allows the action - the most restrictive source governs
    the whole answer, and a member whose source cannot be resolved denies
    (evaluate_action's own fail-closed rule). A message with no evidence
    bundle (a question, a greeting, a refusal) carries no source data and is
    permitted. Visibility is the caller's job: this reads evidence tables,
    which have no row-level security.
    """
    if not message_ids:
        return {}
    bundles = (
        await session.execute(
            select(EvidenceBundle.research_message_id, EvidenceBundle.id).where(
                EvidenceBundle.research_message_id.in_(list(message_ids))
            )
        )
    ).all()
    bundle_by_message = {row[0]: row[1] for row in bundles}
    by_bundle = await bundles_permitting(
        session, bundle_ids=list(bundle_by_message.values()), action=action
    )
    return {
        message_id: (
            by_bundle[bundle_by_message[message_id]] if message_id in bundle_by_message else True
        )
        for message_id in message_ids
    }


async def bundles_permitting(
    session: AsyncSession, *, bundle_ids: Sequence[uuid.UUID], action: RightsAction
) -> dict[uuid.UUID, bool]:
    """messages_permitting's rule applied to evidence bundles directly: a
    bundle is permitted only if every source behind every member allows
    `action` now, and a member whose source cannot be resolved denies. Used
    where a bundle has no chat message, such as a research run's steps. A
    bundle id that does not exist denies.
    """
    if not bundle_ids:
        return {}
    existing = set(
        (
            await session.execute(
                select(EvidenceBundle.id).where(EvidenceBundle.id.in_(list(bundle_ids)))
            )
        ).scalars()
    )
    rights_by_bundle = await _bundles_rights_profile_ids(session, list(bundle_ids))
    decision_cache: dict[uuid.UUID, bool] = {}
    out: dict[uuid.UUID, bool] = {}
    for bundle_id in bundle_ids:
        profile_ids, unresolved = rights_by_bundle[bundle_id]
        if bundle_id not in existing or unresolved:
            out[bundle_id] = False
            continue
        allowed = True
        for profile_id in profile_ids:
            if profile_id not in decision_cache:
                decision_cache[profile_id] = (
                    await evaluate_action(session, action, profile_id) == RightsDecision.ALLOW
                )
            allowed = allowed and decision_cache[profile_id]
        out[bundle_id] = allowed
    return out
