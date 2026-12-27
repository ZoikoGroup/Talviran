"""SEC EDGAR company facts for one company (plan item 5.1, G18). Acquire
through normalise only - identity, observation-write and reconcile happen
downstream, as for every connector (DATA-002).

acquire() first reads SEC's own record for the CIK and refuses (a
quarantined payload, never a guess) unless SEC lists the expected ticker
for it, so a mistyped CIK can never attach another company's figures to a
covered share.
"""

import httpx

from app.modules.market.connectors.base import (
    AcquiredPayload,
    Checkpoint,
    CheckResult,
    DatasetDescriptor,
    last_modified,
)
from app.modules.market.connectors.sec_company_facts.client import (
    fetch_company_facts,
    fetch_submissions,
    now_utc,
)
from app.modules.market.connectors.sec_company_facts.mapping import (
    FundamentalCandidate,
    RecordIssue,
    parse_company_facts,
    submission_tickers,
)

DATASET_CODE = "sec.company-facts"


class SecCompanyFactsConnector:
    dataset_code = DATASET_CODE

    def __init__(self, client: httpx.AsyncClient, *, cik: int, ticker: str) -> None:
        self._client = client
        self.cik = cik
        self.ticker = ticker.upper()
        #: Why SEC's record did not confirm the CIK, when it did not.
        self.identity_problem: str | None = None

    async def discover(self) -> DatasetDescriptor:
        return DatasetDescriptor(
            dataset_code=DATASET_CODE,
            description="SEC EDGAR XBRL company facts: annual figures as filed.",
        )

    async def _confirm_identity(self) -> None:
        response = await fetch_submissions(self._client, self.cik)
        record = submission_tickers(response.content) if response.status_code == 200 else None
        if record is None:
            self.identity_problem = f"SEC record unreadable (status {response.status_code})"
        elif record[0] != self.cik:
            self.identity_problem = "SEC record is for a different CIK"
        elif self.ticker not in record[1]:
            self.identity_problem = f"SEC does not list {self.ticker} for this CIK"
        else:
            self.identity_problem = None

    async def acquire(self) -> AcquiredPayload:
        await self._confirm_identity()
        response = await fetch_company_facts(self._client, self.cik)
        return AcquiredPayload(
            raw_bytes=response.content,
            content_type=response.headers.get("content-type", ""),
            status_code=response.status_code,
            fetched_at=now_utc(),
            source_modified_at=last_modified(response.headers),
            source_url=str(response.request.url),
        )

    def verify_transport(self, payload: AcquiredPayload) -> CheckResult:
        reasons: list[str] = []
        if self.identity_problem:
            reasons.append(self.identity_problem)
        if payload.status_code != 200:
            reasons.append(f"unexpected status code: {payload.status_code}")
        if "json" not in payload.content_type.lower():
            reasons.append(f"unexpected content type: {payload.content_type!r}")
        if not payload.raw_bytes:
            reasons.append("empty response body")
        return CheckResult(valid=not reasons, reasons=tuple(reasons))

    def identify_schema(self, payload: AcquiredPayload) -> CheckResult:
        head = payload.raw_bytes[:200]
        if b'"cik"' not in head or b'"facts"' not in payload.raw_bytes[:4000]:
            return CheckResult(valid=False, reasons=("not a company facts document",))
        return CheckResult(valid=True)

    def parse(self, payload: AcquiredPayload) -> list[FundamentalCandidate | RecordIssue]:
        rows = parse_company_facts(payload.raw_bytes)
        wrong = {r.cik for r in rows if isinstance(r, FundamentalCandidate)} - {self.cik}
        if wrong:
            return [RecordIssue(None, "document is for a different CIK")]
        return rows

    def checkpoint(self, payload: AcquiredPayload) -> Checkpoint:
        filed = [r.accession for r in self.parse(payload) if isinstance(r, FundamentalCandidate)]
        return Checkpoint(token=max(filed) if filed else "")

    async def health(self) -> bool:
        try:
            payload = await self.acquire()
        except (httpx.HTTPError, Exception):  # noqa: BLE001 - health is a yes/no probe
            return False
        return self.verify_transport(payload).valid
