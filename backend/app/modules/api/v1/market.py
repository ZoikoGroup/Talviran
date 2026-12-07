from fastapi import APIRouter, Query

from app.modules.api.v1.deps import SessionDep
from app.modules.market import quote_service
from app.modules.market.schemas import EquityQuoteOut

router = APIRouter(prefix="/market", tags=["market"])

_MAX_TICKERS = 25


@router.get("/quotes", response_model=list[EquityQuoteOut])
async def get_equity_quotes(
    session: SessionDep,
    tickers: str = Query(
        ...,
        description="Comma-separated exchange-qualified tickers, e.g. 'NYSE:BP,NASDAQ:AZN'.",
    ),
) -> list[EquityQuoteOut]:
    requested = [t.strip() for t in tickers.split(",") if t.strip()][:_MAX_TICKERS]
    quotes = await quote_service.get_equity_quotes(session, tickers=requested)

    return [
        EquityQuoteOut(
            ticker=ticker,
            available=quote is not None,
            name=quote.name if quote else None,
            close_price=quote.close_price if quote else None,
            currency_code=quote.currency_code if quote else None,
            as_of=quote.as_of.isoformat() if quote else None,
            freshness=quote.freshness if quote else None,
            source=quote_service.SOURCE_LABEL if quote else None,
        )
        for ticker, quote in quotes.items()
    ]
