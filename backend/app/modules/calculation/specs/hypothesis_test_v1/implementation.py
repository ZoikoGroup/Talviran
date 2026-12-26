"""hypothesis_test_v1, production implementation (plan item 2.4,
TAL-GAP-002 §6 INT-03.1).

A user's proposition about one series - "the 10-year gilt yield rose every
day from 1 to 5 December", "UK CPI inflation stayed above 3% this year" -
tested against dated observations. The result is SUPPORTED, CONTRADICTED
or INCONCLUSIVE for the stated conditions, with the observations on each
side. It is a hypothesis outcome, never an investment rating.

Rules, all exact (Decimal) and all stated to the user as the falsification
rule:

- RISES_EVERY_PERIOD / FALLS_EVERY_PERIOD: each period strictly above /
  below the one before. Equal is not a rise. Contradicted by any pair of
  comparable observations in the wrong order - adjacent, or either side of
  a gap (a fall from 12 to 11 across a missing month means some month
  fell).
- NET_RISE / NET_FALL: the last period strictly above / below the first.
  Says nothing about the path: +1 overall is not "rose every year"
  (TAL-GAP-002's fixture, 10% / 12% / 11%).
- ALWAYS_ABOVE / ALWAYS_BELOW a threshold: every period strictly above /
  below it.

Comparability: an observation counts only if its definition (series,
scope, unit) is the proposition's. A different one is a comparability
break; nothing is normalised across it. A missing period is reported as
missing, never treated as zero or interpolated. Either one makes an
otherwise uncontradicted result INCONCLUSIVE.

Only DESCRIPTIVE tests are decided. ASSOCIATION and CAUSAL questions get
the same descriptive findings but are always INCONCLUSIVE: no approved
statistical or causal method exists, and a causal link is never inferred
from two series moving together.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

RISES_EVERY_PERIOD = "RISES_EVERY_PERIOD"
FALLS_EVERY_PERIOD = "FALLS_EVERY_PERIOD"
NET_RISE = "NET_RISE"
NET_FALL = "NET_FALL"
ALWAYS_ABOVE = "ALWAYS_ABOVE"
ALWAYS_BELOW = "ALWAYS_BELOW"
CONDITIONS = (
    RISES_EVERY_PERIOD, FALLS_EVERY_PERIOD, NET_RISE, NET_FALL, ALWAYS_ABOVE, ALWAYS_BELOW
)
_THRESHOLD_CONDITIONS = (ALWAYS_ABOVE, ALWAYS_BELOW)

DESCRIPTIVE = "DESCRIPTIVE"
ASSOCIATION = "ASSOCIATION"
CAUSAL = "CAUSAL"
ANALYSIS_TYPES = (DESCRIPTIVE, ASSOCIATION, CAUSAL)

SUPPORTED = "SUPPORTED"
CONTRADICTED = "CONTRADICTED"
INCONCLUSIVE = "INCONCLUSIVE"

# Limitations, in this order when several apply.
MISSING_PERIODS = "MISSING_PERIODS"
COMPARABILITY_BREAK = "COMPARABILITY_BREAK"
NO_APPROVED_ASSOCIATION_METHOD = "NO_APPROVED_ASSOCIATION_METHOD"
NO_APPROVED_CAUSAL_METHOD = "NO_APPROVED_CAUSAL_METHOD"

# Findings.
STEP = "STEP"  # two consecutive comparable periods
GAP_STEP = "GAP_STEP"  # two comparable periods with missing or broken ones between
NET = "NET"  # first and last period
LEVEL = "LEVEL"  # one period against the threshold

FALSIFICATION_RULES = {
    RISES_EVERY_PERIOD: "Contradicted if any period is not strictly higher than the one before.",
    FALLS_EVERY_PERIOD: "Contradicted if any period is not strictly lower than the one before.",
    NET_RISE: "Contradicted if the last period is not strictly higher than the first.",
    NET_FALL: "Contradicted if the last period is not strictly lower than the first.",
    ALWAYS_ABOVE: "Contradicted if any period is not strictly above the threshold.",
    ALWAYS_BELOW: "Contradicted if any period is not strictly below the threshold.",
}


class HypothesisRejected(ValueError):
    """The proposition cannot be tested as stated; nothing is evaluated."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class Proposition:
    condition: str
    #: The periods the claim covers, in order (ISO dates or other strictly
    #: increasing labels).
    periods: tuple[str, ...]
    #: The series definition the claim is about; only observations with
    #: this exact definition are comparable.
    definition: str
    analysis_type: str = DESCRIPTIVE
    threshold: Decimal | None = None


@dataclass(frozen=True)
class Observation:
    period: str
    #: None: the source has the period but no value (missing, not zero).
    value: Decimal | None
    definition: str
    #: The accepted fact (or fixture) this value came from.
    ref: str


@dataclass(frozen=True)
class Finding:
    kind: str
    periods: tuple[str, ...]
    values: tuple[Decimal, ...]
    refs: tuple[str, ...]


@dataclass(frozen=True)
class Outcome:
    outcome: str
    falsification_rule: str
    #: Last minus first, when both are comparable; None otherwise.
    net_change: Decimal | None
    supporting: tuple[Finding, ...]
    opposing: tuple[Finding, ...]
    missing_periods: tuple[str, ...]
    comparability_breaks: tuple[str, ...]
    limitations: tuple[str, ...]


def _validate(proposition: Proposition, observations: list[Observation]) -> None:
    if proposition.condition not in CONDITIONS:
        raise HypothesisRejected("UNKNOWN_CONDITION", proposition.condition)
    if proposition.analysis_type not in ANALYSIS_TYPES:
        raise HypothesisRejected("UNKNOWN_ANALYSIS_TYPE", proposition.analysis_type)
    needs_threshold = proposition.condition in _THRESHOLD_CONDITIONS
    if needs_threshold and proposition.threshold is None:
        raise HypothesisRejected("THRESHOLD_REQUIRED", proposition.condition)
    if not needs_threshold and proposition.threshold is not None:
        raise HypothesisRejected("THRESHOLD_NOT_ALLOWED", proposition.condition)
    minimum = 1 if needs_threshold else 2
    if len(proposition.periods) < minimum:
        raise HypothesisRejected(
            "TOO_FEW_PERIODS", f"{proposition.condition} needs at least {minimum}"
        )
    if any(a >= b for a, b in zip(proposition.periods, proposition.periods[1:], strict=False)):
        raise HypothesisRejected("PERIODS_NOT_ORDERED", "periods must strictly increase")
    seen: set[str] = set()
    for obs in observations:
        if obs.period not in proposition.periods:
            raise HypothesisRejected("OBSERVATION_OUTSIDE_PERIODS", obs.period)
        if obs.period in seen:
            raise HypothesisRejected("DUPLICATE_OBSERVATION", obs.period)
        seen.add(obs.period)


def _holds(condition: str, earlier: Decimal, later: Decimal) -> bool:
    if condition in (RISES_EVERY_PERIOD, NET_RISE):
        return later > earlier
    return later < earlier


def evaluate(proposition: Proposition, observations: list[Observation]) -> Outcome:
    """Tests the proposition against the observations (module docstring)."""
    _validate(proposition, observations)
    by_period = {obs.period: obs for obs in observations}
    comparable: dict[str, Observation] = {}
    missing: list[str] = []
    breaks: list[str] = []
    for period in proposition.periods:
        obs = by_period.get(period)
        if obs is None or obs.value is None:
            missing.append(period)
        elif obs.definition != proposition.definition:
            breaks.append(period)
        else:
            comparable[period] = obs

    supporting: list[Finding] = []
    opposing: list[Finding] = []

    def finding(kind: str, periods: list[str]) -> Finding:
        chosen = [comparable[p] for p in periods]
        return Finding(
            kind=kind,
            periods=tuple(periods),
            values=tuple(o.value for o in chosen if o.value is not None),
            refs=tuple(o.ref for o in chosen),
        )

    condition = proposition.condition
    if condition in (RISES_EVERY_PERIOD, FALLS_EVERY_PERIOD):
        previous: str | None = None
        adjacent = True
        for period in proposition.periods:
            if period not in comparable:
                adjacent = False
                continue
            if previous is not None:
                earlier = comparable[previous].value
                later = comparable[period].value
                assert earlier is not None and later is not None
                ok = _holds(condition, earlier, later)
                if adjacent:
                    (supporting if ok else opposing).append(finding(STEP, [previous, period]))
                elif not ok:
                    # Some period in between must have moved the wrong way.
                    opposing.append(finding(GAP_STEP, [previous, period]))
            previous, adjacent = period, True
    elif condition in (NET_RISE, NET_FALL):
        first, last = proposition.periods[0], proposition.periods[-1]
        if first in comparable and last in comparable:
            earlier, later = comparable[first].value, comparable[last].value
            assert earlier is not None and later is not None
            ok = _holds(condition, earlier, later)
            (supporting if ok else opposing).append(finding(NET, [first, last]))
    else:
        threshold = proposition.threshold
        assert threshold is not None
        for period in proposition.periods:
            if period in comparable:
                value = comparable[period].value
                assert value is not None
                ok = value > threshold if condition == ALWAYS_ABOVE else value < threshold
                (supporting if ok else opposing).append(finding(LEVEL, [period]))

    # For a net condition only the two end periods matter.
    relevant = (
        {proposition.periods[0], proposition.periods[-1]}
        if condition in (NET_RISE, NET_FALL)
        else set(proposition.periods)
    )
    missing_relevant = tuple(p for p in missing if p in relevant)
    breaks_relevant = tuple(p for p in breaks if p in relevant)
    limitations: list[str] = []
    if missing_relevant:
        limitations.append(MISSING_PERIODS)
    if breaks_relevant:
        limitations.append(COMPARABILITY_BREAK)
    if proposition.analysis_type == ASSOCIATION:
        limitations.append(NO_APPROVED_ASSOCIATION_METHOD)
    elif proposition.analysis_type == CAUSAL:
        limitations.append(NO_APPROVED_CAUSAL_METHOD)

    if proposition.analysis_type != DESCRIPTIVE:
        outcome = INCONCLUSIVE
    elif opposing:
        outcome = CONTRADICTED
    elif missing_relevant or breaks_relevant or not supporting:
        outcome = INCONCLUSIVE
    else:
        outcome = SUPPORTED

    first, last = proposition.periods[0], proposition.periods[-1]
    net_change = None
    if first in comparable and last in comparable and first != last:
        start, end = comparable[first].value, comparable[last].value
        assert start is not None and end is not None
        net_change = end - start

    return Outcome(
        outcome=outcome,
        falsification_rule=FALSIFICATION_RULES[condition],
        net_change=net_change,
        supporting=tuple(supporting),
        opposing=tuple(opposing),
        missing_periods=tuple(missing),
        comparability_breaks=tuple(breaks),
        limitations=tuple(limitations),
    )
