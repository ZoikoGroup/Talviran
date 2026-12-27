"""HTTP for SEC EDGAR's JSON API (data.sec.gov), verified live 2026-12-27:

- GET /api/xbrl/companyfacts/CIK##########.json -> 200 application/json,
  every XBRL figure a company has filed (Apple's is 3.9 MB).
- GET /submissions/CIK##########.json -> 200, the company's record,
  including the tickers SEC lists for it (the identity check).

Both answer the User-Agent in settings.sec_user_agent; www.sec.gov's own
files (company_tickers.json, the filing archive) refuse one without a
contact (403), and are not used. SEC asks for at most 10 requests a second;
a refresh of the five covered companies makes ten.
"""

import datetime as dt

import httpx

from app.core.config import get_settings

BASE_URL = "https://data.sec.gov"
_TIMEOUT = httpx.Timeout(30.0)


def cik10(cik: int) -> str:
    return f"{cik:010d}"


def _headers() -> dict[str, str]:
    return {"User-Agent": get_settings().sec_user_agent, "Accept": "application/json"}


async def fetch_company_facts(client: httpx.AsyncClient, cik: int) -> httpx.Response:
    return await client.get(
        f"{BASE_URL}/api/xbrl/companyfacts/CIK{cik10(cik)}.json",
        headers=_headers(), timeout=_TIMEOUT,
    )


async def fetch_submissions(client: httpx.AsyncClient, cik: int) -> httpx.Response:
    return await client.get(
        f"{BASE_URL}/submissions/CIK{cik10(cik)}.json", headers=_headers(), timeout=_TIMEOUT
    )


def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.UTC)
