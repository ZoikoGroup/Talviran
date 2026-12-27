"""The one equity resolver behind chat, Markets, Watchlists and Compare
(TAL-GAP-001 G02, completion plan item 1.5).

Before this, chat matched a question against its own rules in
evidence/service.py and the frontend kept its own symbol -> exchange map
(LIVE_QUOTE_BACKEND_TICKERS), so the same symbol could mean different
things on different pages. Both now come here.

Deterministic only, same doctrine as pipeline/identity_resolution.py: an
exact ticker, exchange-qualified ticker, ISIN or issuer-name word matches,
or nothing does. Never a similarity match, never a guess.

When one mention matches more than one listing (VOD on LSE and NASDAQ,
GOOGL and GOOG), the listings with an accepted price decide it if exactly
one has one - that is a fact about data, not a guess about identity.
Otherwise the result is AMBIGUOUS and the caller must ask which one, never
pick.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from enum import StrEnum

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.market.models import AcceptedFact
from app.modules.market.pipeline.equity_ingest import METRIC_EQUITY_EOD_PRICE
from app.modules.reference.models import Instrument, InstrumentAlias, Issuer


class ResolutionStatus(StrEnum):
    RESOLVED = "resolved"
    AMBIGUOUS = "ambiguous"
    #: More than one different instrument named in one text ("AAPL vs
    #: MSFT") - not an identity question, so nothing to clarify.
    MULTIPLE = "multiple"
    UNRESOLVED = "unresolved"


@dataclass(frozen=True)
class EquityCandidate:
    instrument: Instrument
    #: The exchange-qualified alias, e.g. "NASDAQ:VOD".
    ticker: str
    issuer_name: str
    has_price: bool

    @property
    def instrument_id(self) -> uuid.UUID:
        return self.instrument.id


@dataclass(frozen=True)
class EquityResolution:
    status: ResolutionStatus
    candidates: tuple[EquityCandidate, ...] = ()
    #: The text that matched more than one listing, for a clarifying question.
    mention: str | None = None

    @property
    def resolved(self) -> EquityCandidate | None:
        return self.candidates[0] if self.status == ResolutionStatus.RESOLVED else None

    @property
    def priced_candidates(self) -> tuple[EquityCandidate, ...]:
        return tuple(c for c in self.candidates if c.has_price)


@dataclass(frozen=True)
class _Row:
    instrument: Instrument
    ticker: str
    issuer_name: str
    isins: frozenset[str]

    @property
    def symbol(self) -> str:
        return self.ticker.split(":")[-1]


async def _equity_rows(session: AsyncSession) -> list[_Row]:
    ticker_rows = (
        await session.execute(
            select(Instrument, InstrumentAlias.alias_value, Issuer.name)
            .join(InstrumentAlias, InstrumentAlias.instrument_id == Instrument.id)
            .join(Issuer, Issuer.id == Instrument.issuer_id)
            .where(
                InstrumentAlias.alias_type == "TICKER",
                Instrument.instrument_type == "EQUITY_COMMON",
            )
            .order_by(InstrumentAlias.alias_value)
        )
    ).all()
    isin_rows = (
        await session.execute(
            select(InstrumentAlias.instrument_id, InstrumentAlias.alias_value).where(
                InstrumentAlias.alias_type == "ISIN",
                InstrumentAlias.instrument_id.in_([row[0].id for row in ticker_rows]),
            )
        )
    ).all()
    isins: dict[uuid.UUID, set[str]] = {}
    for instrument_id, isin in isin_rows:
        isins.setdefault(instrument_id, set()).add(isin.upper())
    return [
        _Row(
            instrument=instrument,
            ticker=alias_value,
            issuer_name=issuer_name,
            isins=frozenset(isins.get(instrument.id, set())),
        )
        for instrument, alias_value, issuer_name in ticker_rows
    ]


async def _priced_ids(session: AsyncSession, ids: list[uuid.UUID]) -> set[uuid.UUID]:
    if not ids:
        return set()
    rows = (
        await session.execute(
            select(AcceptedFact.subject_id)
            .where(
                AcceptedFact.subject_id.in_(ids),
                AcceptedFact.metric_id == METRIC_EQUITY_EOD_PRICE,
                AcceptedFact.status == "ACTIVE",
            )
            .distinct()
        )
    ).scalars()
    return set(rows)


async def _decide(session: AsyncSession, matched: list[_Row], mention: str) -> EquityResolution:
    """One mention, the listings it matched: resolved, ambiguous or none."""
    by_id = {row.instrument.id: row for row in matched}
    if not by_id:
        return EquityResolution(ResolutionStatus.UNRESOLVED)
    priced = await _priced_ids(session, list(by_id))
    candidates = tuple(
        EquityCandidate(
            instrument=row.instrument,
            ticker=row.ticker,
            issuer_name=row.issuer_name,
            has_price=row.instrument.id in priced,
        )
        for row in by_id.values()
    )
    if len(candidates) == 1:
        return EquityResolution(ResolutionStatus.RESOLVED, candidates)
    with_price = tuple(c for c in candidates if c.has_price)
    if len(with_price) == 1:
        return EquityResolution(ResolutionStatus.RESOLVED, with_price)
    return EquityResolution(ResolutionStatus.AMBIGUOUS, candidates, mention=mention)


def _normalize(raw: str) -> str:
    text = raw.strip()
    if text.startswith("$"):
        text = text[1:]
    return text.upper()


async def resolve_equity_symbol(session: AsyncSession, raw: str) -> EquityResolution:
    """An already-isolated symbol - what Markets, Watchlists and Compare
    send. Accepts "AAPL", "$AAPL", "nasdaq:aapl" or an ISIN; an exchange-
    qualified ticker only ever matches that listing."""
    key = _normalize(raw)
    if not key:
        return EquityResolution(ResolutionStatus.UNRESOLVED)
    rows = await _equity_rows(session)
    if ":" in key:
        matched = [row for row in rows if row.ticker.upper() == key]
    else:
        matched = [row for row in rows if row.symbol.upper() == key or key in row.isins]
    return await _decide(session, matched, mention=raw.strip())


def _issuer_word(row: _Row) -> str:
    return row.issuer_name.split()[0]


def _mentions(row: _Row, text: str) -> set[str]:
    """Every token in `text` that names this listing, uppercased.

    The ticker is matched case-sensitively: "bp" in "10 bp" is basis
    points, not BP p.l.c. An issuer word stays case-insensitive unless it
    is the ticker itself ("BP p.l.c."), for the same reason."""
    found: set[str] = set()
    if re.search(rf"\b{re.escape(row.symbol)}\b", text):
        found.add(row.symbol.upper())
    word = _issuer_word(row)
    flags = 0 if word.upper() == row.symbol.upper() else re.I
    if re.search(rf"\b{re.escape(word)}\b", text, flags):
        found.add(word.upper())
    for isin in row.isins:
        if re.search(rf"\b{re.escape(isin)}\b", text, re.I):
            found.add(isin)
    return found


async def find_equity_in_text(session: AsyncSession, text: str) -> EquityResolution:
    """A free-text chat question. An exchange-qualified ticker in the text
    ("NASDAQ:VOD") names that listing only - it is how a user answers a
    clarifying question."""
    rows = await _equity_rows(session)

    qualified = [row for row in rows if re.search(rf"\b{re.escape(row.ticker)}\b", text, re.I)]
    if qualified:
        if len({row.instrument.id for row in qualified}) > 1:
            return EquityResolution(ResolutionStatus.MULTIPLE)
        return await _decide(session, qualified, mention=qualified[0].ticker)

    tokens_by_id: dict[uuid.UUID, set[str]] = {}
    matched: list[_Row] = []
    for row in rows:
        tokens = _mentions(row, text)
        if tokens:
            tokens_by_id.setdefault(row.instrument.id, set()).update(tokens)
            matched.append(row)
    if not matched:
        return EquityResolution(ResolutionStatus.UNRESOLVED)

    # One mention, or several different companies? If every matched listing
    # shares a token ("VOD"), it is one mention; otherwise the question names
    # several companies, which is not an identity question at all.
    shared = set.intersection(*tokens_by_id.values())
    if not shared:
        return EquityResolution(ResolutionStatus.MULTIPLE)
    mention = sorted(shared)[0]
    return await _decide(session, matched, mention=mention)


async def find_equities_in_text(session: AsyncSession, text: str) -> list[EquityResolution]:
    """Every company a free-text question names ("AAPL and MSFT", "Apple vs
    BP"), one resolution each, in the order they first appear. Listings that
    share a mention ("VOD" on two exchanges, or "Apple" and "AAPL" for one
    listing) are one company, decided as find_equity_in_text decides one:
    resolved, or ambiguous with its candidates. Used where a question names
    several (V02: each gets the decision Markets would give it)."""
    rows = await _equity_rows(session)
    # An exchange-qualified ticker names that listing only; the rest of the
    # text is read as usual, minus those qualified mentions ("BP vs
    # LSE:VOD" is BP, decided as usual, and LSE:VOD).
    qualified = [row for row in rows if re.search(rf"\b{re.escape(row.ticker)}\b", text, re.I)]
    groups: list[tuple[list[_Row], str]] = [([row], row.ticker) for row in qualified]
    rest = text
    for row in qualified:
        rest = re.sub(rf"\b{re.escape(row.ticker)}\b", " ", rest, flags=re.I)
    qualified_symbols = {row.symbol.upper() for row in qualified}
    by_tokens: list[tuple[list[_Row], set[str]]] = []
    for row in rows:
        if row.symbol.upper() in qualified_symbols:
            continue
        tokens = _mentions(row, rest)
        if not tokens:
            continue
        merged = [g for g in by_tokens if g[1] & tokens]
        group_rows = [row] + [r for g in merged for r in g[0]]
        group_tokens = tokens.union(*(g[1] for g in merged))
        by_tokens = [g for g in by_tokens if g not in merged] + [(group_rows, group_tokens)]
    groups += [(group_rows, sorted(tokens)[0]) for group_rows, tokens in by_tokens]

    def first_seen(group: tuple[list[_Row], str]) -> int:
        positions = [
            m.start()
            for row in group[0]
            for token in (row.ticker, row.symbol, _issuer_word(row))
            if (m := re.search(rf"\b{re.escape(token)}\b", text, re.I)) is not None
        ]
        return min(positions, default=len(text))

    ordered = sorted(groups, key=first_seen)
    return [await _decide(session, g_rows, mention=mention) for g_rows, mention in ordered]


@dataclass(frozen=True)
class IdentifiedInstrument:
    instrument_id: uuid.UUID
    name: str
    instrument_type: str
    currency_code: str
    #: How it was matched, e.g. "ISIN GB0032452392" or "NASDAQ:AAPL".
    matched_on: str


@dataclass(frozen=True)
class IdentifierResolution:
    status: ResolutionStatus
    instrument: IdentifiedInstrument | None = None
    #: Names of the listings an ambiguous identifier matched.
    candidates: tuple[str, ...] = ()


async def resolve_identifier(session: AsyncSession, raw: str) -> IdentifierResolution:
    """Any one instrument from an exact identifier: an ISIN or CUSIP, an
    equity ticker (as resolve_equity_symbol reads it), or the instrument's
    exact name ("4¼% Treasury Stock 2036", case and spacing aside). Used
    by research-run steps, which receive an identifier rather than a
    sentence. Never fuzzy: anything else is UNRESOLVED, and one identifier
    matching two instruments is AMBIGUOUS, never a guess."""
    key = _normalize(raw)
    if not key:
        return IdentifierResolution(ResolutionStatus.UNRESOLVED)

    rows = (
        await session.execute(
            select(Instrument, InstrumentAlias.alias_type, InstrumentAlias.alias_value)
            .join(InstrumentAlias, InstrumentAlias.instrument_id == Instrument.id)
            .where(
                InstrumentAlias.alias_type.in_(("ISIN", "CUSIP")),
                InstrumentAlias.alias_value == key,
            )
        )
    ).all()
    by_id = {row[0].id: row for row in rows}
    if len(by_id) == 1:
        instrument, alias_type, alias_value = next(iter(by_id.values()))
        return _identified(instrument, f"{alias_type} {alias_value}")
    if len(by_id) > 1:
        return IdentifierResolution(
            ResolutionStatus.AMBIGUOUS, candidates=tuple(r[0].name for r in by_id.values())
        )

    equity = await resolve_equity_symbol(session, raw)
    if equity.resolved is not None:
        return _identified(equity.resolved.instrument, equity.resolved.ticker)
    if equity.status == ResolutionStatus.AMBIGUOUS:
        return IdentifierResolution(
            ResolutionStatus.AMBIGUOUS, candidates=tuple(c.ticker for c in equity.candidates)
        )

    wanted = " ".join(raw.split()).lower()
    named = [
        i
        for i in (await session.execute(select(Instrument))).scalars()
        if " ".join(i.name.split()).lower() == wanted
    ]
    if len(named) == 1:
        return _identified(named[0], "name")
    if len(named) > 1:
        return IdentifierResolution(
            ResolutionStatus.AMBIGUOUS, candidates=tuple(i.name for i in named)
        )
    return IdentifierResolution(ResolutionStatus.UNRESOLVED)


def _identified(instrument: Instrument, matched_on: str) -> IdentifierResolution:
    return IdentifierResolution(
        ResolutionStatus.RESOLVED,
        IdentifiedInstrument(
            instrument_id=instrument.id,
            name=instrument.name,
            instrument_type=instrument.instrument_type,
            currency_code=instrument.currency_code,
            matched_on=matched_on,
        ),
    )
