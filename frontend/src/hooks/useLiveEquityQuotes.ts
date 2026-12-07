import { useEffect, useState } from 'react'
import { getEquityQuotes, type EquityQuote } from '@/lib/api'

/** The only symbols GET /api/v1/market/quotes can ever answer for - the
 * Twelve Data pilot equities (see CLAUDE.md's PILOT_EQUITIES) - keyed by
 * catalog symbol, valued by the backend's exact TICKER alias
 * ("{EXCHANGE}:{SYMBOL}", scripts/seed_dev.py's PILOT_EQUITIES).
 *
 * Deliberately not derived from TradingViewWidget.tsx's
 * mapToTradingViewSymbol: chart symbols and backend aliases can differ.
 * AstraZeneca charts as NYSE:AZN on TradingView, but Twelve Data still
 * keys the same series as exchange NASDAQ (exchange=NYSE returns 404 -
 * verified live 2026-12-05), so the backend alias stays NASDAQ:AZN.
 *
 * Gilts, Treasuries, and GBP/USD are also "verified live"
 * (data/globalAssets.ts's isVerifiedLiveAsset) but are backed by entirely
 * different connectors this endpoint doesn't serve - requesting them here
 * would just come back "not available" every time. */
export const LIVE_QUOTE_BACKEND_TICKERS: Readonly<Record<string, string>> = {
  AAPL: 'NASDAQ:AAPL',
  MSFT: 'NASDAQ:MSFT',
  VOD: 'NASDAQ:VOD',
  BP: 'NYSE:BP',
  AZN: 'NASDAQ:AZN',
}

export interface LiveEquityQuote {
  price: string
  freshness: string
  source: string
}

function formatPrice(closePrice: string, currencyCode: string): string {
  const n = Number(closePrice)
  if (Number.isNaN(n)) return `${closePrice} ${currencyCode}`
  if (currencyCode === 'USD') return `$${n.toFixed(2)}`
  if (currencyCode === 'GBP') return `£${n.toFixed(2)}`
  return `${n.toFixed(2)} ${currencyCode}`
}

function formatAsOf(asOf: string | null): string | null {
  if (!asOf) return null
  const d = new Date(asOf)
  if (Number.isNaN(d.getTime())) return null
  return d.toLocaleDateString('en-GB', {
    day: '2-digit',
    month: 'short',
    year: 'numeric',
    timeZone: 'UTC',
  })
}

/** One quote row as the catalog overlay shows it, or null when there is
 * nothing real to show. The freshness label always carries the as-of date
 * next to the backend's pill ("As of 29 Oct 2026 · UNAVAILABLE"), because a
 * pill alone next to a price reads as current - production's prices were
 * five weeks old on 2026-12-05. A missing pill is never filled in as
 * "CURRENT". */
export function toLiveEquityQuote(row: EquityQuote): LiveEquityQuote | null {
  if (!row.available || !row.closePrice || !row.currencyCode) return null
  const asOf = formatAsOf(row.asOf)
  const freshness =
    [asOf ? `As of ${asOf}` : null, row.freshness].filter(Boolean).join(' · ') ||
    'As-of date unavailable'
  return {
    price: formatPrice(row.closePrice, row.currencyCode),
    freshness,
    source: row.source ?? 'Twelve Data',
  }
}

/** Fetches the real, currently-ingested close price for each of
 * LIVE_QUOTE_BACKEND_TICKERS once on mount, keyed by catalog symbol (e.g.
 * "BP", not "NYSE:BP") so callers can look it up the same way they
 * already look up data/globalAssets.ts's MarketAsset.symbol. An empty map
 * (startup, request failure, or every symbol genuinely unavailable) means
 * every consumer simply keeps rendering the static catalog's existing
 * fields - this hook only ever overrides, never blocks, a render. */
export function useLiveEquityQuotes(): Record<string, LiveEquityQuote> {
  const [quotes, setQuotes] = useState<Record<string, LiveEquityQuote>>({})

  useEffect(() => {
    let cancelled = false
    const symbolByTicker = new Map(
      Object.entries(LIVE_QUOTE_BACKEND_TICKERS).map(([symbol, ticker]) => [ticker, symbol])
    )

    getEquityQuotes([...symbolByTicker.keys()])
      .then((rows) => {
        if (cancelled) return
        const bySymbol: Record<string, LiveEquityQuote> = {}
        for (const row of rows) {
          const symbol = symbolByTicker.get(row.ticker)
          const quote = toLiveEquityQuote(row)
          if (symbol && quote) bySymbol[symbol] = quote
        }
        setQuotes(bySymbol)
      })
      .catch(() => {
        // Silent - the static catalog already renders a fallback for every
        // one of these symbols, labeled as a static value (globalAssets.ts's
        // STATIC_FRESHNESS_LABEL), and this is a best-effort overlay, not
        // something a page's render should ever block or error on.
      })

    return () => {
      cancelled = true
    }
  }, [])

  return quotes
}
