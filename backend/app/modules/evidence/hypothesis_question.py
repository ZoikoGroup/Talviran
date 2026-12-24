"""Recognises a hypothesis in a chat question (plan item 2.4, TAL-GAP-002
§6: "Normalize the proposition into testable conditions").

    Did the 10-year gilt yield rise every day from 1 Dec 2026 to 5 Dec 2026?
    Did the US 10-year Treasury yield stay above 4% between 2 January 2026
        and 30 January 2026?
    Did GBP/USD fall from 25 November 2026 to 9 December 2026?
    Did the 10-year Treasury yield rise because of the jobs report, from ...?

Deterministic and narrow on purpose: a question is a hypothesis only when
it starts like a yes/no question about the past ("did", "has", "was it
true that", "test"), names one series Talvrin holds, says how it moved,
and gives an explicit date range. Anything less falls through to the
ordinary answers - never a guessed series, condition or date. Dates need
a month name or ISO form (DD/MM against MM/DD is ambiguous); only the
first date may leave out its year, which it then takes from the second.

"because", "caused by", "due to", "driven by" make it a causal question,
and "correlated", "associated", "moved with" an association question: the
spec answers both inconclusive, and says why.
"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from app.modules.calculation.pipeline import hypothesis_test as ht
from app.modules.calculation.specs.hypothesis_test_v1 import implementation as spec


@dataclass(frozen=True)
class HypothesisQuestion:
    request: ht.HypothesisRequest
    #: The proposition in plain words, attributed to the user.
    proposition: str


_MONTHS = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
    "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}

_OPENING = re.compile(
    r"^\s*(?:did|has|have|was it (?:true|the case) that|is it (?:true|the case) that"
    r"|test(?: the hypothesis)?(?: that)?|check(?: whether| if| that)?|hypothesis:?)\b",
    re.I,
)
_RANGE = re.compile(
    r"\b(?:from|between)\s+(?P<a>.+?)\s+(?:to|and|until|through)\s+(?P<b>.+?)\s*(?:[?.!]|$)",
    re.I,
)
_ISO = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_DAY_MONTH = re.compile(r"^(\d{1,2})(?:st|nd|rd|th)?\s+([A-Za-z]+)(?:\s+(\d{4}))?$")
_MONTH_DAY = re.compile(r"^([A-Za-z]+)\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(\d{4}))?$")

_CAUSAL = re.compile(
    r"\bbecause\b|\bcaused\b|\bdue to\b|\bdriven by\b|\bas a result of\b|\bthanks to\b", re.I
)
_ASSOCIATION = re.compile(
    r"\bcorrelat\w*|\bassociated with\b|\bmoved? (?:with|in line with)\b|\btrack(?:ed|s)?\b", re.I
)

_EVERY = r"(?:every|each)\s+(?:single\s+)?(?:day|trading day|business day|weekday|period|time)"
_UP = r"(?:rise|rose|risen|increase|increased|go up|went up|gone up|climb|climbed)"
_DOWN = r"(?:fall|fell|fallen|decrease|decreased|decline|declined|go down|went down|drop|dropped)"
_STAY = r"(?:stay|stayed|remain|remained|hold|held|trade|traded|be|been|was|were|keep|kept)"
_NUMBER = r"(?P<x>\d+(?:\.\d+)?)\s*%?"

_CONDITIONS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(rf"\b{_UP}\s+{_EVERY}\b", re.I), spec.RISES_EVERY_PERIOD),
    (re.compile(rf"\b{_DOWN}\s+{_EVERY}\b", re.I), spec.FALLS_EVERY_PERIOD),
    (re.compile(rf"\b(?:{_STAY}\s+)?(?:always\s+)?(?:above|over|higher than)\s+{_NUMBER}", re.I),
     spec.ALWAYS_ABOVE),
    (re.compile(rf"\b(?:{_STAY}\s+)?(?:always\s+)?(?:below|under|lower than)\s+{_NUMBER}", re.I),
     spec.ALWAYS_BELOW),
    (re.compile(rf"\b{_UP}\b|\bend(?:ed)? higher\b", re.I), spec.NET_RISE),
    (re.compile(rf"\b{_DOWN}\b|\bend(?:ed)? lower\b", re.I), spec.NET_FALL),
]

_TENOR = re.compile(r"\b(\d{1,2}(?:\.5)?)[\s-]?(?:years?|yr|y)\b", re.I)
_MONTH_TENOR = re.compile(r"\b(1|2|3|4|6)[\s-]?months?\b", re.I)
_FX = re.compile(r"\b(GBP|USD|EUR)\s*/?\s*(GBP|USD|EUR)\b", re.I)

_PHRASES = {
    spec.RISES_EVERY_PERIOD: "rose every day",
    spec.FALLS_EVERY_PERIOD: "fell every day",
    spec.NET_RISE: "was higher at the end than at the start",
    spec.NET_FALL: "was lower at the end than at the start",
    spec.ALWAYS_ABOVE: "stayed above {t}",
    spec.ALWAYS_BELOW: "stayed below {t}",
}


def _date(text: str, default_year: int | None) -> dt.date | None:
    text = text.strip().rstrip(",").strip()
    text = re.sub(r"^(?:the\s+)", "", text, flags=re.I)
    try:
        if (m := _ISO.match(text)) is not None:
            return dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        if (m := _DAY_MONTH.match(text)) is not None:
            month, day, year = _MONTHS.get(m.group(2).lower()), int(m.group(1)), m.group(3)
        elif (m := _MONTH_DAY.match(text)) is not None:
            month, day, year = _MONTHS.get(m.group(1).lower()), int(m.group(2)), m.group(3)
        else:
            return None
        resolved_year = int(year) if year else default_year
        if month is None or resolved_year is None:
            return None
        return dt.date(resolved_year, month, day)
    except ValueError:
        return None


def _series(text: str) -> ht.Series | None:
    fx = _FX.search(text)
    if fx is not None and fx.group(1).upper() != fx.group(2).upper():
        return ht.Series(ht.SERIES_FX, f"{fx.group(1).upper()}/{fx.group(2).upper()}")
    gilt = re.search(r"\bgilts?\b", text, re.I) is not None
    treasury = re.search(r"\btreasur(?:y|ies)\b|\bT-?notes?\b|\bUST\b", text, re.I) is not None
    if gilt == treasury:
        return None  # neither, or both - not one series
    if not re.search(r"\byields?\b|\brates?\b", text, re.I):
        return None
    tenor = _TENOR.search(text)
    if gilt:
        return ht.Series(ht.SERIES_GILT_SPOT, tenor.group(1)) if tenor else None
    if tenor is not None and "." not in tenor.group(1):
        return ht.Series(ht.SERIES_UST_PAR, f"BC_{int(tenor.group(1))}YEAR")
    month = _MONTH_TENOR.search(text)
    if month is not None:
        return ht.Series(ht.SERIES_UST_PAR, f"BC_{int(month.group(1))}MONTH")
    return None


def parse_hypothesis(text: str) -> HypothesisQuestion | None:
    """The hypothesis the question states, or None if it does not state
    one completely (module docstring)."""
    if _OPENING.search(text) is None:
        return None
    match = _RANGE.search(text)
    if match is None:
        return None
    end = _date(match.group("b"), None)
    if end is None:
        return None
    start = _date(match.group("a"), end.year)
    if start is None:
        return None
    before_range = text[: match.start()]
    condition, threshold = None, None
    for pattern, name in _CONDITIONS:
        found = pattern.search(before_range)
        if found is not None:
            condition = name
            if "x" in pattern.groupindex:
                try:
                    threshold = Decimal(found.group("x"))
                except InvalidOperation:
                    return None
            break
    if condition is None:
        return None
    series = _series(before_range)
    if series is None or ht.resolve_series(series) is None:
        return None
    analysis = (
        spec.CAUSAL if _CAUSAL.search(text)
        else spec.ASSOCIATION if _ASSOCIATION.search(text)
        else spec.DESCRIPTIVE
    )
    request = ht.HypothesisRequest(
        series=series, condition=condition, start=start, end=end,
        threshold=threshold, analysis_type=analysis,
    )
    return HypothesisQuestion(request=request, proposition=proposition_text(request))


def proposition_text(request: ht.HypothesisRequest) -> str:
    """The proposition in plain words, as the user is shown it."""
    resolved = ht.resolve_series(request.series)
    label = resolved.label if resolved is not None else "series"
    threshold = request.threshold
    t = (
        f"{threshold}%" if threshold is not None and resolved is not None and resolved.unit == "%"
        else str(threshold) if threshold is not None else ""
    )
    phrase = _PHRASES.get(request.condition, request.condition.lower()).format(t=t)
    text = f"The {label} {phrase} from {request.start:%d %b %Y} to {request.end:%d %b %Y}"
    if request.analysis_type == spec.CAUSAL:
        text += ", and a named cause explains it"
    elif request.analysis_type == spec.ASSOCIATION:
        text += ", in step with something else"
    return text + "."


# ------------------------------------------------------------------ answer

_RESULT_TITLES = {
    spec.SUPPORTED: "Supported, for the stated conditions",
    spec.CONTRADICTED: "Contradicted, for the stated conditions",
    spec.INCONCLUSIVE: "Inconclusive",
}
_LIMITATION_TEXT = {
    spec.MISSING_PERIODS: (
        "Talvrin holds no value for {missing} (a market holiday or a gap in its data), so "
        "those dates cannot be tested; nothing is filled in for them."
    ),
    spec.COMPARABILITY_BREAK: (
        "The values for {breaks} are on a different definition, and no approved bridge "
        "exists, so they are not compared."
    ),
    spec.NO_APPROVED_CAUSAL_METHOD: (
        "Talvrin has no approved method for testing a cause. It can show how the series "
        "moved, not why: two things moving together does not show that one caused the other."
    ),
    spec.NO_APPROVED_ASSOCIATION_METHOD: (
        "Talvrin has no approved statistical method for testing an association, so it does "
        "not judge one."
    ),
}
def _v(value: str, unit: str) -> str:
    return f"{value}%" if unit == "%" else value


def _finding(f: dict[str, Any], unit: str) -> str:
    periods = list(f["periods"])
    values = [_v(str(x), unit) for x in f["values"]]
    if f["kind"] == spec.LEVEL:
        return f"{periods[0]}: {values[0]}"
    text = f"{periods[0]} {values[0]} → {periods[1]} {values[1]}"
    return text + " (across dates with no value)" if f["kind"] == spec.GAP_STEP else text


_ROWS_SHOWN = 10


def _evidence_rows(count_label: str, item_label: str, items: list[str]) -> list[tuple[str, str]]:
    """A count row, then one row per piece of evidence (at most _ROWS_SHOWN,
    then an "and N more" row), so each reads on its own line."""
    rows = [(count_label, str(len(items)))]
    rows += [(item_label, item) for item in items[:_ROWS_SHOWN]]
    if len(items) > _ROWS_SHOWN:
        rows.append((item_label, f"and {len(items) - _ROWS_SHOWN} more"))
    return rows


def _dates(items: list[str]) -> str:
    return ", ".join(items[:6]) + (f" and {len(items) - 6} more" if len(items) > 6 else "")


def describe_outcome(
    proposition: str, value: dict[str, Any]
) -> tuple[str, list[tuple[str, str]]]:
    """The answer text and fact-table rows for a stored hypothesis_test_v1
    result. Every number is read from the result; nothing is recomputed."""
    unit = str(value["unit"])
    outcome = str(value["outcome"])
    supporting = list(value["supporting"])
    opposing = list(value["opposing"])
    missing = [str(p) for p in value["missing_periods"]]
    breaks = [str(p) for p in value["comparability_breaks"]]
    limitations = [str(x) for x in value["limitations"]]
    net = value["net_change"]
    net_text = (
        f"{net} percentage points" if net is not None and unit == "%"
        else str(net) if net is not None else None
    )
    request = value["request"]
    assert isinstance(request, dict)

    sentences = [f"{_RESULT_TITLES[outcome]}."]
    if outcome == spec.CONTRADICTED:
        sentences.append(
            f"{len(opposing)} of the {len(supporting) + len(opposing)} checks go against it - "
            f"first, {_finding(opposing[0], unit)}."
        )
        if (
            request["condition"] in (spec.RISES_EVERY_PERIOD, spec.FALLS_EVERY_PERIOD)
            and net_text is not None
        ):
            sentences.append(
                f"Over the whole range it moved {net_text}; an overall move is not a move on "
                "every day."
            )
    elif outcome == spec.SUPPORTED:
        sentences.append(
            f"All {len(supporting)} checks agree with it"
            + (f"; over the whole range it moved {net_text}." if net_text else ".")
        )
    sentences += [
        _LIMITATION_TEXT[code].format(missing=_dates(missing), breaks=_dates(breaks))
        for code in limitations
    ]
    sentences.append(
        "This tests the stated conditions on the values Talvrin holds; it is not an "
        "investment view."
    )

    rows: list[tuple[str, str]] = [
        ("Your hypothesis", proposition),
        ("Series", str(value["series_label"])),
        (
            "Dates",
            f"{request['start']} to {request['end']}: {value['periods']} dates, "
            f"{value['observations']} values held",
        ),
        ("Test", str(value["falsification_rule"])),
        ("Result", _RESULT_TITLES[outcome]),
    ]
    if net_text is not None:
        rows.append(("Overall change", net_text))
    rows += _evidence_rows("Evidence for", "For", [_finding(f, unit) for f in supporting])
    rows += _evidence_rows(
        "Evidence against", "Against", [_finding(f, unit) for f in opposing]
    )
    if missing:
        rows.append(("No value held", _dates(missing)))
    if breaks:
        rows.append(("Different definition", _dates(breaks)))
    return " ".join(sentences), rows
