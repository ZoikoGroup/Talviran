"""US Treasury FedInvest end-of-day security prices (see client.py for the
verified live flow and what these prices are). Acquire through normalise
only - identity, observation-write and reconcile happen downstream in
pipeline/treasury_price_ingest.py, as for every connector (DATA-002)."""

import csv
import datetime as dt
import io

import httpx

from app.modules.market.connectors.base import (
    AcquiredPayload,
    Checkpoint,
    CheckResult,
    DatasetDescriptor,
    last_modified,
)
from app.modules.market.connectors.treasury_fedinvest.client import (
    fetch_prices_csv,
    now_utc,
)
from app.modules.market.connectors.treasury_fedinvest.mapping import (
    RecordIssue,
    TreasuryPriceCandidate,
    parse_prices,
)

DATASET_CODE = "treasury.fedinvest-prices"
# The rows a real file held on 2026-12-07 numbered 465; a file far below
# that is a broken export, not a quiet day.
_MIN_ROWS = 100


class TreasuryFedInvestConnector:
    dataset_code = DATASET_CODE

    def __init__(self, client: httpx.AsyncClient, *, price_date: dt.date | None = None) -> None:
        self._client = client
        self._price_date = price_date
        #: The date the last acquire() asked for; the CSV itself has none.
        self.price_date: dt.date | None = price_date

    async def discover(self) -> DatasetDescriptor:
        return DatasetDescriptor(
            dataset_code=DATASET_CODE,
            description=(
                "US Treasury end-of-day prices for marketable Treasury securities "
                "(FedInvest, TreasuryDirect)."
            ),
        )

    async def acquire(self) -> AcquiredPayload:
        download = await fetch_prices_csv(self._client, price_date=self._price_date)
        self.price_date = download.price_date
        response = download.response
        return AcquiredPayload(
            raw_bytes=response.content,
            content_type=response.headers.get("content-type", ""),
            status_code=response.status_code,
            fetched_at=now_utc(),
            source_modified_at=last_modified(response.headers),
            source_url=f"{response.request.url}?priceDate={download.price_date.isoformat()}",
        )

    def verify_transport(self, payload: AcquiredPayload) -> CheckResult:
        reasons: list[str] = []
        if payload.status_code != 200:
            reasons.append(f"unexpected status code: {payload.status_code}")
        if "csv" not in payload.content_type.lower():
            reasons.append(f"unexpected content type: {payload.content_type!r}")
        if not payload.raw_bytes:
            reasons.append("empty response body")
        elif payload.raw_bytes.lstrip()[:1] == b"<":
            reasons.append("response body is HTML, not CSV")
        return CheckResult(valid=not reasons, reasons=tuple(reasons))

    def identify_schema(self, payload: AcquiredPayload) -> CheckResult:
        text = payload.raw_bytes.decode("latin-1")
        rows = [r for r in csv.reader(io.StringIO(text)) if r]
        if len(rows) < _MIN_ROWS:
            return CheckResult(valid=False, reasons=(f"only {len(rows)} rows",))
        widths = {len(r) for r in rows}
        if widths != {8}:
            return CheckResult(valid=False, reasons=(f"row widths {sorted(widths)}, expected 8",))
        return CheckResult(valid=True)

    def parse(self, payload: AcquiredPayload) -> list[TreasuryPriceCandidate | RecordIssue]:
        if self.price_date is None:
            return [RecordIssue(None, "price date unknown - acquire() was not called")]
        return parse_prices(payload.raw_bytes.decode("latin-1"), price_date=self.price_date)

    def checkpoint(self, payload: AcquiredPayload) -> Checkpoint:
        return Checkpoint(token=self.price_date.isoformat() if self.price_date else "")

    async def health(self) -> bool:
        try:
            payload = await self.acquire()
        except (httpx.HTTPError, Exception):  # noqa: BLE001 - health is a yes/no probe
            return False
        return self.verify_transport(payload).valid
