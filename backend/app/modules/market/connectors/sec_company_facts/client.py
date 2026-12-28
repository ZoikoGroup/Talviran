"""HTTP for SEC EDGAR's JSON API (data.sec.gov), verified live 2026-12-27:

- GET /api/xbrl/companyfacts/CIK##########.json -> 200 application/json,
  every XBRL figure a company has filed (Apple's is 3.9 MB).
- GET /submissions/CIK##########.json -> 200, the company's record,
  including the tickers SEC lists for it (the identity check) and each
  filing's acceptance time.

Neither sends ETag or Last-Modified (checked 2026-12-27), so reuse is by
content: an identical response is recognised by its sha256 downstream.

Access rules (TAL-DATA-REG-003 §4.1):
- one process-wide throttle, well below SEC's published ceiling of 10
  requests a second, shared by every connector instance;
- a 429, a 5xx or a timeout is retried with backoff (Retry-After honoured);
- a 403 - SEC's answer to an undeclared or restricted client - stops all
  further SEC requests from this process: SecAccessStopped is raised and
  every later call raises it at once, without contacting SEC, so a run
  never keeps knocking after being refused. A 429 that outlasts the
  retries stops access the same way.

The User-Agent is settings.sec_user_agent: the requester (Zoiko Markets
Inc.) and its monitored regulatory-data mailbox, as the directive names.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import time
from collections.abc import Awaitable, Callable

import httpx

from app.core.config import get_settings

BASE_URL = "https://data.sec.gov"
_TIMEOUT = httpx.Timeout(30.0)

#: Seconds between requests from this process: 5 a second, half SEC's limit.
MIN_INTERVAL = 0.2
#: Attempts per request, counting the first.
MAX_ATTEMPTS = 4
#: Backoff before attempt n+1 is BACKOFF_BASE * 2**(n-1) seconds, capped.
BACKOFF_BASE = 1.0
BACKOFF_CAP = 30.0
_RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})


class SecAccessStopped(RuntimeError):
    """SEC refused this client; no more requests are made until restart."""


class _Gate:
    """The shared throttle and the stop switch, one per process."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._last = 0.0
        self.stopped: str | None = None

    async def wait_turn(self, sleep: Callable[[float], Awaitable[None]]) -> None:
        async with self._lock:
            delay = self._last + MIN_INTERVAL - time.monotonic()
            if delay > 0:
                await sleep(delay)
            self._last = time.monotonic()


_GATE = _Gate()


def reset_access() -> None:
    """For tests and an operator's deliberate restart only."""
    global _GATE
    _GATE = _Gate()


def access_stopped() -> str | None:
    return _GATE.stopped


def cik10(cik: int) -> str:
    return f"{cik:010d}"


def _headers(accept: str) -> dict[str, str]:
    return {"User-Agent": get_settings().sec_user_agent, "Accept": accept}


def _retry_after(response: httpx.Response) -> float | None:
    raw = response.headers.get("retry-after")
    if raw is None:
        return None
    try:
        return min(float(raw), BACKOFF_CAP)
    except ValueError:
        return None


async def sec_get(
    client: httpx.AsyncClient,
    url: str,
    *,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    accept: str = "application/json",
) -> httpx.Response:
    """GET under the shared throttle, retrying what a retry can cure and
    stopping for good on a refusal."""
    last_error: Exception | None = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        if _GATE.stopped is not None:
            raise SecAccessStopped(_GATE.stopped)
        await _GATE.wait_turn(sleep)
        try:
            response = await client.get(url, headers=_headers(accept), timeout=_TIMEOUT)
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            last_error = exc
            response = None
        if response is not None:
            if response.status_code == 403:
                _GATE.stopped = "SEC answered 403 (access refused); SEC requests stopped"
                raise SecAccessStopped(_GATE.stopped)
            if response.status_code not in _RETRY_STATUSES:
                return response
            if attempt == MAX_ATTEMPTS:
                if response.status_code == 429:
                    _GATE.stopped = "SEC kept answering 429 (rate limited); SEC requests stopped"
                    raise SecAccessStopped(_GATE.stopped)
                return response
            wait = _retry_after(response)
        else:
            if attempt == MAX_ATTEMPTS:
                assert last_error is not None
                raise last_error
            wait = None
        backoff = min(BACKOFF_BASE * 2 ** (attempt - 1), BACKOFF_CAP)
        await sleep(wait if wait is not None else backoff)
    raise AssertionError("unreachable")


async def fetch_company_facts(client: httpx.AsyncClient, cik: int) -> httpx.Response:
    return await sec_get(client, f"{BASE_URL}/api/xbrl/companyfacts/CIK{cik10(cik)}.json")


async def fetch_submissions(client: httpx.AsyncClient, cik: int) -> httpx.Response:
    return await sec_get(client, f"{BASE_URL}/submissions/CIK{cik10(cik)}.json")


#: A filing's own folder in EDGAR's archive (FilingSummary.xml, R pages).
ARCHIVE_URL = "https://www.sec.gov/Archives/edgar/data"


def filing_file_url(cik: int, accession: str, name: str) -> str:
    return f"{ARCHIVE_URL}/{cik}/{accession.replace('-', '')}/{name}"


async def fetch_filing_file(
    client: httpx.AsyncClient, cik: int, accession: str, name: str
) -> httpx.Response:
    """One file of a filing (www.sec.gov answers only a declared contact,
    settings.sec_user_agent), under the same throttle and stop rules."""
    return await sec_get(client, filing_file_url(cik, accession, name), accept="*/*")


def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.UTC)
