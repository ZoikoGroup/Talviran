"""HTTP flow for the US Treasury's FedInvest end-of-day security prices on
TreasuryDirect - official prices for every marketable Treasury CUSIP,
published each business day. Public, no login, but a server-rendered
form flow with a session cookie and a CSRF token, verified live
2026-12-08 (there is no REST or file URL for it):

1. GET  selectSecurityPriceDate - sets the session cookie; the form carries
   a `_csrf` token and, as its `priceDate` default, the newest date with
   prices.
2. POST selectSecurityPriceDate (priceDate=YYYY-MM-DD, _csrf) - 302 to
3. GET  securityPriceDetail - an HTML table, plus a "CSV FORMAT" form with
   its own `_csrf`.
4. POST securityPriceDetail (priceDateDay/Month/Year, fileType=csv) - the
   CSV, `application/csv`, no header row, no date inside it.

The page notes the prices "apply only to market-based Treasury special
securities": they are the Treasury's own end-of-day valuation of each
marketable CUSIP, used for federal trust-fund investments. Talvrin labels
them as that, never as an exchange close.
"""

import datetime as dt
import re
from dataclasses import dataclass

import httpx

BASE_URL = "https://www.treasurydirect.gov/GA-FI/FedInvest"
SELECT_DATE_URL = f"{BASE_URL}/selectSecurityPriceDate"
DETAIL_URL = f"{BASE_URL}/securityPriceDetail"

# Honest and self-identifying, like the BoE client's.
_USER_AGENT = "TalvrinResearchBot/1.0 (+https://zoikogroup.com)"

_CSRF = re.compile(r'name="_csrf"\s+value="([^"]+)"')
_DEFAULT_DATE = re.compile(r'name="priceDate"[^>]*?value="(\d{4}-\d{2}-\d{2})"')


class FedInvestFlowError(Exception):
    """A page in the flow didn't look like the one verified live."""


@dataclass(frozen=True)
class FedInvestDownload:
    price_date: dt.date
    response: httpx.Response


def _csrf(html: str, page: str) -> str:
    match = _CSRF.search(html)
    if match is None:
        raise FedInvestFlowError(f"no _csrf token on the {page} page")
    return match.group(1)


async def fetch_prices_csv(
    client: httpx.AsyncClient, *, price_date: dt.date | None = None
) -> FedInvestDownload:
    """The CSV for `price_date`, or for the newest date FedInvest offers."""
    headers = {"User-Agent": _USER_AGENT}
    form = await client.get(SELECT_DATE_URL, headers=headers, timeout=30.0)
    form.raise_for_status()
    if price_date is None:
        default = _DEFAULT_DATE.search(form.text)
        if default is None:
            raise FedInvestFlowError("no default priceDate on the date page")
        price_date = dt.date.fromisoformat(default.group(1))

    chosen = await client.post(
        SELECT_DATE_URL,
        data={
            "priceDate": price_date.isoformat(),
            "_csrf": _csrf(form.text, "date"),
            "submit": "Show Prices",
        },
        headers={**headers, "Referer": SELECT_DATE_URL},
        timeout=30.0,
    )
    if chosen.status_code not in (200, 302):
        chosen.raise_for_status()
    detail = await client.get(
        DETAIL_URL, headers={**headers, "Referer": SELECT_DATE_URL}, timeout=30.0
    )
    detail.raise_for_status()

    csv_response = await client.post(
        DETAIL_URL,
        data={
            "priceDateDay": str(price_date.day),
            "priceDateMonth": str(price_date.month),
            "priceDateYear": str(price_date.year),
            "fileType": "csv",
            "csv": "CSV FORMAT",
            "_csrf": _csrf(detail.text, "price detail"),
        },
        headers={**headers, "Referer": DETAIL_URL},
        timeout=30.0,
    )
    return FedInvestDownload(price_date=price_date, response=csv_response)


def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.UTC)
