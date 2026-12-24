"""hypothesis_test_v1, shadow implementation (FIN-001 dual-implementation
gate). Written separately from implementation.py, by a different route:

- "every period" conditions check every ordered pair of comparable
  observations (i < j), not consecutive ones. A strictly monotonic series
  has no pair in the wrong order and any wrong-order pair proves a wrong
  step somewhere, so both routes must give the same outcome;
- coverage is counted, not walked: the claim is decidable only when the
  comparable periods are exactly the relevant ones.

It returns only what both implementations must agree on: the outcome,
the net change, the missing and broken periods and the limitations. The
findings shown to a user are production's, frozen in the corpus.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from itertools import combinations

from app.modules.calculation.specs.hypothesis_test_v1.implementation import (
    HypothesisRejected,
    Observation,
    Proposition,
)


@dataclass(frozen=True)
class ShadowOutcome:
    outcome: str
    net_change: Decimal | None
    missing_periods: tuple[str, ...]
    comparability_breaks: tuple[str, ...]
    limitations: tuple[str, ...]


_UP = {"RISES_EVERY_PERIOD", "NET_RISE"}
_EVERY = {"RISES_EVERY_PERIOD", "FALLS_EVERY_PERIOD"}
_NET = {"NET_RISE", "NET_FALL"}
_LEVEL = {"ALWAYS_ABOVE", "ALWAYS_BELOW"}


def evaluate(proposition: Proposition, observations: list[Observation]) -> ShadowOutcome:
    condition = proposition.condition
    if condition not in _EVERY | _NET | _LEVEL:
        raise HypothesisRejected("UNKNOWN_CONDITION", condition)
    if proposition.analysis_type not in {"DESCRIPTIVE", "ASSOCIATION", "CAUSAL"}:
        raise HypothesisRejected("UNKNOWN_ANALYSIS_TYPE", proposition.analysis_type)
    if (condition in _LEVEL) != (proposition.threshold is not None):
        raise HypothesisRejected(
            "THRESHOLD_REQUIRED" if condition in _LEVEL else "THRESHOLD_NOT_ALLOWED", condition
        )
    periods = list(proposition.periods)
    if len(periods) < (1 if condition in _LEVEL else 2):
        raise HypothesisRejected("TOO_FEW_PERIODS", condition)
    if sorted(set(periods)) != periods:
        raise HypothesisRejected("PERIODS_NOT_ORDERED", "periods must strictly increase")
    observed = [o.period for o in observations]
    for period in observed:
        if period not in periods:
            raise HypothesisRejected("OBSERVATION_OUTSIDE_PERIODS", period)
    if len(set(observed)) != len(observed):
        raise HypothesisRejected("DUPLICATE_OBSERVATION", "a period appears twice")

    values: dict[str, Decimal] = {}
    missing, breaks = [], []
    lookup = {o.period: o for o in observations}
    for period in periods:
        o = lookup.get(period)
        if o is None or o.value is None:
            missing.append(period)
        elif o.definition == proposition.definition:
            values[period] = o.value
        else:
            breaks.append(period)

    relevant = [periods[0], periods[-1]] if condition in _NET else periods
    up = condition in _UP

    def wrong(a: Decimal, b: Decimal) -> bool:  # b, later, fails the claim
        return b <= a if up else b >= a

    if condition in _EVERY:
        ordered = [values[p] for p in periods if p in values]
        contradicted = any(wrong(a, b) for a, b in combinations(ordered, 2))
    elif condition in _NET:
        start, end = values.get(periods[0]), values.get(periods[-1])
        contradicted = start is not None and end is not None and wrong(start, end)
    else:
        threshold = proposition.threshold
        assert threshold is not None
        contradicted = any(
            (v <= threshold) if condition == "ALWAYS_ABOVE" else (v >= threshold)
            for v in values.values()
        )
    decidable = all(p in values for p in relevant)

    limitations = []
    if any(p in missing for p in relevant):
        limitations.append("MISSING_PERIODS")
    if any(p in breaks for p in relevant):
        limitations.append("COMPARABILITY_BREAK")
    extra = {
        "ASSOCIATION": "NO_APPROVED_ASSOCIATION_METHOD",
        "CAUSAL": "NO_APPROVED_CAUSAL_METHOD",
    }.get(proposition.analysis_type)
    if extra:
        limitations.append(extra)

    if proposition.analysis_type != "DESCRIPTIVE":
        outcome = "INCONCLUSIVE"
    elif contradicted:
        outcome = "CONTRADICTED"
    elif decidable:
        outcome = "SUPPORTED"
    else:
        outcome = "INCONCLUSIVE"

    first, last = periods[0], periods[-1]
    net = (
        values[last] - values[first]
        if first != last and first in values and last in values
        else None
    )
    return ShadowOutcome(outcome, net, tuple(missing), tuple(breaks), tuple(limitations))
