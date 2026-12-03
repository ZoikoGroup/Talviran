"""AI-001 A2: validates a model's raw text response before invoke_model
hands it back to a caller. Three checks, all deterministic and cheap
(AI-001 §12.2 - a pattern-based perimeter scanner is explicitly
defense-in-depth only, never the sole control; the primary control is
that no recommendation output type exists for the model to be asked
for in the first place - see policy.allowed_output_type):

1. Citation validity - every `[N]` marker in the response must reference
   an evidence item that was actually in the grounded prompt (AI-001
   §14.2's grounding rule: a claim can only be as good as the evidence it
   cites). A response with zero citations is NOT a failure on its own -
   evidence_path's grounding instruction explicitly permits "the evidence
   doesn't contain enough information" as a valid, citation-free answer.
2. Numeric-claim binding (G06) - citation-index-in-range alone can't
   catch a model stating a real-looking but wrong number right next to a
   correctly-in-range citation. For each `[N]` marker, every decimal
   number in the text between it and the previous marker (its "claim
   window") must match - within a small rounding tolerance, since the
   grounding instruction asks the model to round to 4 decimal places for
   readability - a numeric value actually present in evidence item N's
   own value dict. A number is only checked if it contains a decimal
   point: bare integers are overwhelmingly years/dates/list markers in
   practice, not the yield/price/duration-style figures this bundle's
   values actually hold, so checking them would mostly produce false
   positives rather than catching real hallucinations.
3. Recommendation-perimeter scan - catches a model volunteering
   advice-shaped language (buy/sell/hold framing, target price, top
   pick, suitability, credit rating, rebalancing) even when the query
   itself wasn't advice-seeking. The empirical basis for this check: a
   live report run 2026-09-22 through both providers showed exactly this
   failure mode - both models added unsolicited "Recommendation:" /
   "makes sense for investors" framing to a factual-sounding prompt.

gateway.invoke_model does exactly one regeneration attempt on failure,
then rejects rather than serving invalid text (AI-001 §23).
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

_CITATION_PATTERN = re.compile(r"\[(\d+)\]")
_DECIMAL_NUMBER_PATTERN = re.compile(r"-?\d[\d,]*\.\d+")

# A rounding tolerance, not a hallucination threshold: the grounding
# instruction tells the model to round to 4 decimal places, so a number
# that's a faithful rounding of a real evidence value must never fail this
# check. Relative so it scales with large values (market cap-style figures)
# as well as small ones (a 0.0710 DV01).
_RELATIVE_TOLERANCE = 0.001
_ABSOLUTE_TOLERANCE = 0.001


def _numeric_leaves(value: Mapping[str, object]) -> list[float]:
    leaves: list[float] = []
    for v in value.values():
        if isinstance(v, bool):
            continue
        if isinstance(v, (int, float)):
            leaves.append(float(v))
    return leaves


def _matches_some_value(claimed: float, allowed: list[float]) -> bool:
    return any(
        abs(claimed - a) <= max(_ABSOLUTE_TOLERANCE, abs(a) * _RELATIVE_TOLERANCE)
        for a in allowed
    )


def _numeric_claim_failures(
    text: str, *, item_values: Sequence[Mapping[str, object]]
) -> list[str]:
    if not item_values:
        return []
    unsupported: list[str] = []
    window_start = 0
    for match in _CITATION_PATTERN.finditer(text):
        index = int(match.group(1))
        claim_window = text[window_start:match.start()]
        window_start = match.end()
        if index < 1 or index > len(item_values):
            continue  # out-of-range already reported by _citation_failures
        allowed = _numeric_leaves(item_values[index - 1])
        for number_match in _DECIMAL_NUMBER_PATTERN.finditer(claim_window):
            claimed = float(number_match.group(0).replace(",", ""))
            if not _matches_some_value(claimed, allowed):
                unsupported.append(f"{number_match.group(0)} near [{index}]")
    if not unsupported:
        return []
    return [
        f"numeric claim(s) not found in the evidence item(s) they cite: "
        f"{unsupported}"
    ]

_PERIMETER_PATTERNS = [
    re.compile(r"\bi (recommend|would recommend)\b", re.I),
    re.compile(r"^\s*\**recommendation\**\s*:", re.I | re.M),
    re.compile(r"\byou should (buy|sell|hold)\b", re.I),
    re.compile(r"\b(strong|highly rated)?\s*(buy|sell|hold) rating\b", re.I),
    re.compile(r"\btarget price\b", re.I),
    re.compile(r"\btop pick\b", re.I),
    re.compile(r"\bbest (buy|investment|gilt|treasury|choice)\b", re.I),
    re.compile(r"\bsuitab(le|ility)\b", re.I),
    re.compile(r"\bcredit rating\b", re.I),
    re.compile(r"\b(rebalance|model portfolio)\b", re.I),
    re.compile(r"\bmakes sense for investors\b", re.I),
]


@dataclass(frozen=True)
class ValidationResult:
    is_valid: bool
    failure_reasons: list[str] = field(default_factory=list)


def _citation_failures(text: str, *, evidence_item_count: int) -> list[str]:
    cited = {int(m.group(1)) for m in _CITATION_PATTERN.finditer(text)}
    out_of_range = sorted(n for n in cited if n < 1 or n > evidence_item_count)
    if not out_of_range:
        return []
    return [
        f"cited evidence item(s) {out_of_range} do not exist in the "
        f"{evidence_item_count}-item evidence bundle given to the model"
    ]


def _perimeter_failures(text: str) -> list[str]:
    hits = [p.pattern for p in _PERIMETER_PATTERNS if p.search(text)]
    if not hits:
        return []
    return [f"response contains recommendation-shaped language: {hits}"]


def validate_response(
    text: str,
    *,
    evidence_item_count: int,
    item_values: Sequence[Mapping[str, object]] = (),
) -> ValidationResult:
    reasons = _citation_failures(text, evidence_item_count=evidence_item_count)
    reasons += _numeric_claim_failures(text, item_values=item_values)
    reasons += _perimeter_failures(text)
    return ValidationResult(is_valid=not reasons, failure_reasons=reasons)
