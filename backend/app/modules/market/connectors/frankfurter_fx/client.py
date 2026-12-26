"""Thin HTTP wrapper around Frankfurter's exchange-rate API. Built against
v2 (/v2/rates), which Frankfurter's own root endpoint labels "current" —
v1 (/v1/latest) is labelled "frozen" and its responses carry a
`deprecation` header, so a new connector has no reason to build against it.
Fully public, free, no API key, no bot-protection observed (verified: a
plain HTTP client gets a direct 200 OK). Rates are blended from
central-bank sources including the ECB.
"""

import datetime as dt

import httpx

RATES_URL = "https://api.frankfurter.dev/v2/rates"


async def fetch_rates(
    client: httpx.AsyncClient,
    *,
    base_currency: str,
    quote_currencies: tuple[str, ...],
    start: dt.date | None = None,
) -> httpx.Response:
    """The latest rates, or with `start` every rate from then to today -
    the same list of {date, base, quote, rate} rows (checked live
    2026-12-25), used to back-fill missed days."""
    params = {"base": base_currency, "quotes": ",".join(quote_currencies)}
    if start is not None:
        params |= {"from": start.isoformat(), "to": now_utc().date().isoformat()}
    return await client.get(RATES_URL, params=params, timeout=30.0)


def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.UTC)
