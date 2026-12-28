"""Parsing for SEC EDGAR's XBRL "company facts" JSON (plan item 5.1, G18),
kept apart from the HTTP flow so it is testable against captured files
(tests/fixtures/sec_companyfacts_*.json, trimmed from the live responses of
2026-12-27).

Real shape, read off data.sec.gov/api/xbrl/companyfacts/CIK##########.json:

    {"cik": 320193, "entityName": "Apple Inc.",
     "facts": {"us-gaap": {"NetIncomeLoss": {"label": ..., "units": {"USD": [
        {"start": "2025-09-28", "end": "2026-09-26", "val": 132175000000,
         "accn": "0000320193-26-000026", "fy": 2026, "fp": "FY",
         "form": "10-K", "filed": "2026-11-03", "frame": "CY2026"}, ...]}}}}}

- US filers (Apple, Microsoft) report under "us-gaap"; the UK companies'
  US listings (BP, AstraZeneca, Vodafone) file 20-F under "ifrs-full".
- A filing also re-reports earlier years as comparatives, so each figure
  is keyed by its own period, never by the filing; the same period in a
  later filing with a different value is a restatement (reconcile's job).
- "fp": "FY" rows of a 10-K include quarters; a flow figure is annual only
  when its period is a year long (_ANNUAL_DAYS). Instants (assets) have
  no start and are annual when their filing is.
- Values are exact integers or decimals in the stated unit (USD, EUR,
  USD/shares); never scaled, never converted.

Only the annual metrics in _CONCEPTS are read, each from the first concept
in its list that the company reports for that period - the concept used is
kept with the value, so the choice is visible, never silent.
"""

from __future__ import annotations

import datetime as dt
import json
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

ANNUAL_FORMS = frozenset({"10-K", "10-K/A", "20-F", "20-F/A"})
#: A fiscal year is 52 or 53 weeks (Apple, Microsoft) or a calendar year.
_ANNUAL_DAYS = range(350, 380)

METRIC_REVENUE = "SEC_ANNUAL_REVENUE"
METRIC_NET_INCOME = "SEC_ANNUAL_NET_INCOME_TO_PARENT"
METRIC_DILUTED_EPS = "SEC_ANNUAL_DILUTED_EPS"
METRIC_BASIC_EPS = "SEC_ANNUAL_BASIC_EPS"
METRIC_TOTAL_ASSETS = "SEC_YEAR_END_TOTAL_ASSETS"

#: metric -> (taxonomy, concept) in order of preference, and whether the
#: figure is a point in time (instant) rather than a period's flow.
_CONCEPTS: dict[str, tuple[tuple[tuple[str, str], ...], bool]] = {
    METRIC_REVENUE: (
        (
            ("us-gaap", "RevenueFromContractWithCustomerExcludingAssessedTax"),
            ("us-gaap", "Revenues"),
            ("ifrs-full", "Revenue"),
        ),
        False,
    ),
    METRIC_NET_INCOME: (
        (
            ("us-gaap", "NetIncomeLoss"),
            ("ifrs-full", "ProfitLossAttributableToOwnersOfParent"),
        ),
        False,
    ),
    METRIC_DILUTED_EPS: (
        (
            ("us-gaap", "EarningsPerShareDiluted"),
            ("ifrs-full", "DilutedEarningsLossPerShare"),
        ),
        False,
    ),
    METRIC_BASIC_EPS: (
        (
            ("us-gaap", "EarningsPerShareBasic"),
            ("ifrs-full", "BasicEarningsLossPerShare"),
        ),
        False,
    ),
    METRIC_TOTAL_ASSETS: ((("us-gaap", "Assets"), ("ifrs-full", "Assets")), True),
}

#: Every figure here is as the issuer filed it - never normalised, scaled,
#: converted or adjusted (TAL-DATA-REG-003 §4.1: flag issuer-reported facts
#: apart from normalised analytics).
BASIS_ISSUER_REPORTED = "ISSUER_REPORTED"


@dataclass(frozen=True)
class FundamentalCandidate:
    cik: int
    entity_name: str
    metric_id: str
    taxonomy: str
    concept: str
    unit: str
    #: None for an instant (a balance at period_end).
    period_start: dt.date | None
    period_end: dt.date
    value: Decimal
    accession: str
    form: str
    #: When the filing was made public on EDGAR: its publication time.
    filed: dt.date
    fiscal_year: int | None
    #: EDGAR's acceptance time and the filing's main document, from SEC's
    #: company record (submissions); None when that record does not list
    #: the filing (it holds the newest 1,000) - stated, never guessed.
    accepted_at: dt.datetime | None = None
    primary_document: str | None = None

    @property
    def filing_url(self) -> str:
        folder = (
            f"https://www.sec.gov/Archives/edgar/data/{self.cik}/"
            f"{self.accession.replace('-', '')}/"
        )
        return folder + (self.primary_document or "")


@dataclass(frozen=True)
class RecordIssue:
    where: str | None
    reason: str


def _date(raw: object) -> dt.date | None:
    if not isinstance(raw, str):
        return None
    try:
        return dt.date.fromisoformat(raw)
    except ValueError:
        return None


def _value(raw: object) -> Decimal | None:
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        return None
    try:
        value = Decimal(str(raw))
    except InvalidOperation:
        return None
    return value if value.is_finite() else None


def parse_company_facts(raw: bytes) -> list[FundamentalCandidate | RecordIssue]:
    try:
        document = json.loads(raw)
    except ValueError:
        return [RecordIssue(None, "not JSON")]
    if not isinstance(document, dict) or not isinstance(document.get("facts"), dict):
        return [RecordIssue(None, "no facts object")]
    cik = document.get("cik")
    name = document.get("entityName")
    if not isinstance(cik, int) or not isinstance(name, str):
        return [RecordIssue(None, "no cik or entityName")]
    facts = document["facts"]

    out: list[FundamentalCandidate | RecordIssue] = []
    for metric_id, (concepts, instant) in _CONCEPTS.items():
        # (unit, start, end, accession) already taken by a preferred concept.
        taken: set[tuple[str, dt.date | None, dt.date, str]] = set()
        for taxonomy, concept in concepts:
            entry = facts.get(taxonomy, {}).get(concept)
            if not isinstance(entry, dict) or not isinstance(entry.get("units"), dict):
                continue
            for unit, rows in entry["units"].items():
                if not isinstance(rows, list):
                    out.append(RecordIssue(f"{taxonomy}:{concept}", "units not a list"))
                    continue
                for row in rows:
                    if not isinstance(row, dict) or row.get("form") not in ANNUAL_FORMS:
                        continue
                    where = f"{taxonomy}:{concept} {row.get('accn')} {row.get('end')}"
                    end = _date(row.get("end"))
                    filed = _date(row.get("filed"))
                    start = _date(row.get("start")) if "start" in row else None
                    value = _value(row.get("val"))
                    accession = row.get("accn")
                    if end is None or filed is None or value is None or not isinstance(
                        accession, str
                    ):
                        out.append(RecordIssue(where, "missing or unreadable field"))
                        continue
                    if instant:
                        if start is not None or row.get("fp") != "FY":
                            continue
                    else:
                        if start is None or (end - start).days not in _ANNUAL_DAYS:
                            continue
                    key = (unit, start, end, accession)
                    if key in taken:
                        continue
                    taken.add(key)
                    fiscal_year = row.get("fy")
                    out.append(
                        FundamentalCandidate(
                            cik=cik, entity_name=name, metric_id=metric_id,
                            taxonomy=taxonomy, concept=concept, unit=unit,
                            period_start=start, period_end=end, value=value,
                            accession=accession, form=str(row["form"]), filed=filed,
                            fiscal_year=fiscal_year if isinstance(fiscal_year, int) else None,
                        )
                    )
    return out


@dataclass(frozen=True)
class FilingInfo:
    form: str
    accepted_at: dt.datetime | None
    primary_document: str | None


@dataclass(frozen=True)
class SubmissionRecord:
    cik: int
    tickers: frozenset[str]
    #: accession -> what SEC's record says of that filing.
    filings: dict[str, FilingInfo]


def _accepted(raw: object) -> dt.datetime | None:
    if not isinstance(raw, str):
        return None
    try:
        parsed = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def parse_submissions(raw: bytes) -> SubmissionRecord | None:
    """data.sec.gov/submissions/CIK##########.json: the identity check (a
    CIK is used for a covered share only when SEC itself lists that share's
    symbol for it, never matched by name) and each recent filing's
    acceptance time and main document."""
    try:
        document = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(document, dict):
        return None
    cik, tickers = document.get("cik"), document.get("tickers")
    if not isinstance(tickers, list) or not all(isinstance(t, str) for t in tickers):
        return None
    try:
        number = int(str(cik))
    except ValueError:
        return None
    filings: dict[str, FilingInfo] = {}
    recent = document.get("filings", {}).get("recent", {}) if isinstance(
        document.get("filings"), dict
    ) else {}
    accessions = recent.get("accessionNumber") if isinstance(recent, dict) else None
    if isinstance(accessions, list):
        forms = recent.get("form") or []
        accepted = recent.get("acceptanceDateTime") or []
        documents = recent.get("primaryDocument") or []
        for i, accession in enumerate(accessions):
            if not isinstance(accession, str):
                continue
            form = forms[i] if i < len(forms) and isinstance(forms[i], str) else ""
            doc = documents[i] if i < len(documents) and isinstance(documents[i], str) else None
            filings[accession] = FilingInfo(
                form=form,
                accepted_at=_accepted(accepted[i]) if i < len(accepted) else None,
                primary_document=doc or None,
            )
    return SubmissionRecord(cik=number, tickers=frozenset(t.upper() for t in tickers),
                            filings=filings)


def submission_tickers(raw: bytes) -> tuple[int, frozenset[str]] | None:
    record = parse_submissions(raw)
    return None if record is None else (record.cik, record.tickers)


__all__ = [
    "ANNUAL_FORMS",
    "BASIS_ISSUER_REPORTED",
    "METRIC_BASIC_EPS",
    "FilingInfo",
    "SubmissionRecord",
    "parse_submissions",
    "METRIC_DILUTED_EPS",
    "METRIC_NET_INCOME",
    "METRIC_REVENUE",
    "METRIC_TOTAL_ASSETS",
    "FundamentalCandidate",
    "RecordIssue",
    "parse_company_facts",
    "submission_tickers",
]
