from fastapi import APIRouter, Query

from app.modules.api.v1.deps import SessionDep
from app.modules.market import benchmark_service, quote_service
from app.modules.market.schemas import BenchmarkQuoteOut, EquityQuoteOut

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


@router.get("/benchmarks", response_model=list[BenchmarkQuoteOut])
async def get_benchmark_quotes(session: SessionDep) -> list[BenchmarkQuoteOut]:
    """Every benchmark Markets lists as live, from the facts chat answers
    from - so Home, Markets, Watchlists and Compare show one value."""
    quotes = await benchmark_service.get_benchmark_quotes(session)
    out: list[BenchmarkQuoteOut] = []
    for symbol, quote in quotes.items():
        if quote is None:
            out.append(BenchmarkQuoteOut(symbol=symbol, available=False))
            continue
        direction = None
        if quote.previous_value is not None:
            direction = (
                "up" if quote.value > quote.previous_value
                else "down" if quote.value < quote.previous_value
                else "flat"
            )
        out.append(
            BenchmarkQuoteOut(
                symbol=symbol,
                available=True,
                value=str(quote.value),
                display_value=benchmark_service.format_benchmark_value(quote.value, quote.unit),
                unit=quote.unit,
                as_of=quote.as_of.isoformat(),
                freshness=quote.freshness,
                source=quote.source,
                change=benchmark_service.format_benchmark_change(quote),
                direction=direction,
            )
        )
    return out
