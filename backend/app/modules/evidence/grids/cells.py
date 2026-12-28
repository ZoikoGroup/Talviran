"""Reading one printed table cell and one table's stated scale, exactly.

Rules (INT-03.2 "Required financial parsing controls"):
- the scale comes from the table's own header ("$ in Millions", "USD millions",
  "£000", "£m"); a per-share, percentage or pure figure is never scaled, and a
  table that states a separate share scale ("shares in Thousands") uses it;
- "(25)" is negative 25; a leading minus sign is too;
- a blank or a dash is no value, never zero;
- a footnote mark ("[1]", "*", " (a)") is split off and kept, never dropped;
- a character that only looks like a digit (l, I, O, S, B...) is never
  corrected: the cell is reported as ambiguous with the reading it would give,
  for a person to decide.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

from app.modules.evidence.grids.model import UnitKind

_WORD_MULTIPLIER = {
    "thousand": Decimal(1_000),
    "thousands": Decimal(1_000),
    "million": Decimal(1_000_000),
    "millions": Decimal(1_000_000),
    "billion": Decimal(1_000_000_000),
    "billions": Decimal(1_000_000_000),
}

_CURRENCY_WORDS = {"usd": "USD", "gbp": "GBP", "eur": "EUR"}
_CURRENCY_SYMBOLS = {"$": "USD", "£": "GBP", "€": "EUR"}

_SCALE_WORD = r"(thousands?|millions?|billions?)"
_MONEY_SCALE_PATTERNS = (
    # "$ in Millions", "£ in thousands"
    re.compile(r"[$£€]\s*in\s+" + _SCALE_WORD, re.I),
    # "USD millions", "GBP thousands", "in USD millions"
    re.compile(r"\b(?:usd|gbp|eur)\s+" + _SCALE_WORD, re.I),
    # "In Millions, except Per Share data" - a scale not tied to shares
    re.compile(r"(?<!shares )\bin\s+" + _SCALE_WORD, re.I),
)
_SHARE_SCALE = re.compile(r"\bshares\s+in\s+" + _SCALE_WORD, re.I)
_UK_SHORT_SCALE = (
    (re.compile(r"£\s*'?000\b"), Decimal(1_000), "£000"),
    (re.compile(r"£\s*m\b", re.I), Decimal(1_000_000), "£m"),
    (re.compile(r"£\s*bn\b", re.I), Decimal(1_000_000_000), "£bn"),
)
_EXCEPT = re.compile(r"\bexcept\b(.*)", re.I)
# "except Share data" exempts share counts; "except Per Share data" exempts only
# per-share figures, which are never scaled anyway.
_SHARE_COUNT = re.compile(r"(?<!per )\bshares?\b", re.I)


def _share_counts_excepted(text: str) -> bool:
    m = _EXCEPT.search(text)
    return bool(m and _SHARE_COUNT.search(m.group(1)))


@dataclass(frozen=True)
class TableScale:
    currency: str | None
    currency_ambiguous: bool
    money_multiplier: Decimal
    share_multiplier: Decimal
    label: str | None  # the scale words as printed, kept with every cell

    def multiplier_for(self, unit_kind: UnitKind) -> Decimal:
        if unit_kind is UnitKind.MONETARY:
            return self.money_multiplier
        if unit_kind is UnitKind.SHARES:
            return self.share_multiplier
        return Decimal(1)

    def unit_for(self, unit_kind: UnitKind) -> str | None:
        if unit_kind is UnitKind.MONETARY:
            return self.currency
        if unit_kind is UnitKind.PER_SHARE:
            return f"{self.currency}/share" if self.currency else None
        if unit_kind is UnitKind.SHARES:
            return "shares"
        if unit_kind is UnitKind.PERCENT:
            return "%"
        return "pure"


def read_scale(header_text: str) -> TableScale:
    text = " ".join(header_text.split())
    currencies = {
        code for word, code in _CURRENCY_WORDS.items() if re.search(rf"\b{word}\b", text, re.I)
    }
    currencies |= {code for sym, code in _CURRENCY_SYMBOLS.items() if sym in text}

    money: Decimal | None = None
    label: str | None = None
    generic = False  # a bare "In Millions", tied to neither currency nor shares
    for pattern, multiplier, short in _UK_SHORT_SCALE:
        m = pattern.search(text)
        if m:
            money, label = multiplier, short
            break
    if money is None:
        for i, pattern in enumerate(_MONEY_SCALE_PATTERNS):
            m = pattern.search(text)
            if m:
                money, label = _WORD_MULTIPLIER[m.group(1).lower()], m.group(0)
                generic = i == len(_MONEY_SCALE_PATTERNS) - 1
                break

    shares_m = _SHARE_SCALE.search(text)
    if shares_m:
        shares = _WORD_MULTIPLIER[shares_m.group(1).lower()]
        label = f"{shares_m.group(0)}, {label}" if label else shares_m.group(0)
    elif money is not None and generic and not _share_counts_excepted(text):
        # A bare "In Millions" with no share exception scales share counts too.
        shares = money
    else:
        shares = Decimal(1)

    return TableScale(
        currency=next(iter(currencies)) if len(currencies) == 1 else None,
        currency_ambiguous=len(currencies) > 1,
        money_multiplier=money if money is not None else Decimal(1),
        share_multiplier=shares,
        label=label,
    )


class ReadKind(StrEnum):
    NUMBER = "NUMBER"
    EMPTY = "EMPTY"
    AMBIGUOUS = "AMBIGUOUS"  # looks numeric only if a look-alike character is read as a digit
    UNREADABLE = "UNREADABLE"


@dataclass(frozen=True)
class CellReading:
    kind: ReadKind
    magnitude: Decimal | None
    negative: bool
    footnote_marks: tuple[str, ...]
    currency_symbol: str | None
    percent: bool
    possible_reading: str | None = None  # for AMBIGUOUS: what it would read as, never applied


_DASHES = {"-", "\u2013", "\u2014", "\u2212", "n/a", "N/A", "na", "NA"}
_FOOTNOTE_TRAILING = re.compile(r"(?:\s*\[(\w{1,3})\]|\s*(\*+)|\s+\(([a-z])\))$")
_GROUPED = re.compile(r"^\d{1,3}(?:,\d{3})+(?:\.\d+)?$")
_PLAIN = re.compile(r"^\d+(?:\.\d+)?$")
_LOOKALIKES = str.maketrans({"l": "1", "I": "1", "|": "1", "O": "0", "o": "0", "S": "5", "B": "8"})


def _numeric(token: str) -> Decimal | None:
    if _GROUPED.match(token) or _PLAIN.match(token):
        return Decimal(token.replace(",", ""))
    return None


def split_marks(text: str) -> tuple[str, tuple[str, ...]]:
    """Split trailing footnote marks off a printed cell or row label:
    "1,250 [1]" -> ("1,250", ("1",)). The marks are kept, never dropped."""
    s = text.replace("\xa0", " ").strip()
    marks: list[str] = []
    while True:
        m = _FOOTNOTE_TRAILING.search(s)
        if not m or m.start() == 0:
            break
        marks.insert(0, next(g for g in m.groups() if g))
        s = s[: m.start()].rstrip()
    return s, tuple(marks)


def read_cell(text: str | None) -> CellReading:
    s, marks = split_marks(text or "")

    if s == "" or s in _DASHES:
        return CellReading(ReadKind.EMPTY, None, False, marks, None, False)

    negative = False
    if s.startswith("(") and s.endswith(")"):
        negative, s = True, s[1:-1].strip()
    currency = next((sym for sym in _CURRENCY_SYMBOLS if s.startswith(sym)), None)
    if currency:
        s = s[1:].strip()
    if s[:1] in {"-", "\u2212", "\u2013"} and len(s) > 1:
        negative, s = not negative, s[1:].strip()
    if s.startswith("(") and s.endswith(")"):  # "$(25)"
        negative, s = not negative, s[1:-1].strip()
    if currency is None:
        currency = next((sym for sym in _CURRENCY_SYMBOLS if s.startswith(sym)), None)
        if currency:
            s = s[1:].strip()
    percent = s.endswith("%")
    if percent:
        s = s[:-1].strip()

    magnitude = _numeric(s)
    if magnitude is not None:
        return CellReading(ReadKind.NUMBER, magnitude, negative, marks, currency, percent)

    if any(ch.isdigit() for ch in s):
        candidate = s.translate(_LOOKALIKES)
        if candidate != s and _numeric(candidate) is not None:
            return CellReading(
                ReadKind.AMBIGUOUS,
                None,
                negative,
                marks,
                currency,
                percent,
                possible_reading=candidate,
            )
    return CellReading(ReadKind.UNREADABLE, None, negative, marks, currency, percent)
