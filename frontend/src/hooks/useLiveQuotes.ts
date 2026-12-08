import { useEffect, useState } from 'react'
import {
  getBenchmarkQuotes,
  getEquityQuotes,
  type BenchmarkQuote,
  type EquityQuote,
} from '@/lib/api'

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
 * Gilts, Treasuries, and GBP/USD come from GET /api/v1/market/benchmarks
 * instead, keyed by catalog symbol already (see useLiveQuotes). */
export const LIVE_QUOTE_BACKEND_TICKERS: Readonly<Record<string, string>> = {
  AAPL: 'NASDAQ:AAPL',
  MSFT: 'NASDAQ:MSFT',
  VOD: 'NASDAQ:VOD',
  BP: 'NYSE:BP',
  AZN: 'NASDAQ:AZN',
}

export interface LiveQuote {
  price: string
  freshness: string
  source: string
  /** Day change, already formatted ("▲ 10.0 bps"); absent when Talvrin has
   * no earlier day to compare against. */
  change?: string
  direction?: 'up' | 'down' | 'flat'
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
export function toLiveEquityQuote(row: EquityQuote): LiveQuote | null {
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

/** One benchmark as the catalog overlay shows it, or null when there is
 * nothing real to show. Same "As of <date> · <pill>" label as equities;
 * the date is the curve's or the rate's own market date. */
export function toLiveBenchmarkQuote(row: BenchmarkQuote): LiveQuote | null {
  if (!row.available || !row.displayValue) return null
  const asOf = formatAsOf(row.asOf)
  const freshness =
    [asOf ? `As of ${asOf}` : null, row.freshness].filter(Boolean).join(' · ') ||
    'As-of date unavailable'
  return {
    price: row.displayValue,
    freshness,
    source: row.source ?? 'Talvrin',
    ...(row.change ? { change: row.change } : {}),
    ...(row.direction ? { direction: row.direction } : {}),
  }
}

/** The real, currently-ingested value for every catalog symbol Talvrin has
 * a source for - the five pilot equities (GET /market/quotes) and the
 * gilt/Treasury/GBP-USD benchmarks (GET /market/benchmarks) - keyed by
 * catalog symbol ("BP", "UK 10Y Gilt"), fetched once on mount. Home's
 * tickers and chat read the same facts, so every page shows one value per
 * instrument (TAL-GAP-001 G03). Each request fails on its own: a missing
 * entry just leaves that row on its static, labelled fallback. */
export function useLiveQuotes(): Record<string, LiveQuote> {
  const [quotes, setQuotes] = useState<Record<string, LiveQuote>>({})

  useEffect(() => {
    let cancelled = false
    const merge = (found: Record<string, LiveQuote>) => {
      if (!cancelled) setQuotes((prev) => ({ ...prev, ...found }))
    }
    const symbolByTicker = new Map(
      Object.entries(LIVE_QUOTE_BACKEND_TICKERS).map(([symbol, ticker]) => [ticker, symbol])
    )

    getEquityQuotes([...symbolByTicker.keys()])
      .then((rows) => {
        const bySymbol: Record<string, LiveQuote> = {}
        for (const row of rows) {
          const symbol = symbolByTicker.get(row.ticker)
          const quote = toLiveEquityQuote(row)
          if (symbol && quote) bySymbol[symbol] = quote
        }
        merge(bySymbol)
      })
      .catch(() => {
        // Best-effort overlay: the static catalog row, labelled as static
        // (globalAssets.ts's STATIC_FRESHNESS_LABEL), stays in place.
      })

    getBenchmarkQuotes()
      .then((rows) => {
        const bySymbol: Record<string, LiveQuote> = {}
        for (const row of rows) {
          const quote = toLiveBenchmarkQuote(row)
          if (quote) bySymbol[row.symbol] = quote
        }
        merge(bySymbol)
      })
      .catch(() => {
        // Same best-effort fallback as above.
      })

    return () => {
      cancelled = true
    }
  }, [])

  return quotes
}
