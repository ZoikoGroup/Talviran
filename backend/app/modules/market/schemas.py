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
    as_of: str | None = None
    freshness: str | None = None
    source: str | None = None
