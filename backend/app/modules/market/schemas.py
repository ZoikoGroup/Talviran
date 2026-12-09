from pydantic import BaseModel


class EquityQuoteOut(BaseModel):
    """One ticker's response from GET /api/v1/market/quotes - `available`
    is the discriminator a frontend must check before reading anything
    else: a missing instrument, a missing accepted_fact, or a PDP/rights
    deny are all rendered as `available=False` with every other field
    omitted, never a fabricated placeholder (the same "Not available"
    discipline frontend/src/components/ComparisonPage.tsx's market cards
    already follow for an unrecognized symbol - G05)."""

    ticker: str
    available: bool
    name: str | None = None
    close_price: str | None = None
    currency_code: str | None = None
    #: The trading date the close belongs to (since 2026-12-08; before
    #: that, when Talvrin ingested it, which put "8 Dec" on Markets next
    #: to chat's "7 Dec" for the same close).
    as_of: str | None = None
    freshness: str | None = None
    source: str | None = None


class BenchmarkQuoteOut(BaseModel):
    """One benchmark from GET /api/v1/market/benchmarks (a gilt or
    Treasury curve point, or GBP/USD). `available` is the discriminator,
    as for EquityQuoteOut. `display_value` and `change` are the one
    spelling every surface shows (benchmark_service.format_*); `as_of` is
    the market date the value applies to; `change` is null when there is
    no earlier day to compare against."""

    symbol: str
    available: bool
    value: str | None = None
    display_value: str | None = None
    unit: str | None = None
    as_of: str | None = None
    freshness: str | None = None
    source: str | None = None
    change: str | None = None
    direction: str | None = None


class SeriesPointOut(BaseModel):
    date: str
    value: str


class SeriesOut(BaseModel):
    """One key's daily history from GET /api/v1/market/series. `points`
    holds only days Talvrin has a fact for, oldest first; a missing day is
    absent, never filled in. `available` is false (and points empty) for an
    unknown key, denied display rights, or no data in the window."""

    key: str
    available: bool
    unit: str | None = None
    currency_code: str | None = None
    source: str | None = None
    points: list[SeriesPointOut] = []
