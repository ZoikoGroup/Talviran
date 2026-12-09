import { useEffect, useState } from 'react'
import {
  getBenchmarkQuotes,
  getEquityQuotes,
  type BenchmarkQuote,
  type EquityQuote,
} from '@/lib/api'

/** The catalog equities Talvrin has a price source for (Twelve Data's
 * pilot equities). Sent as plain symbols: the backend resolves each one
 * the same way chat does (market/instrument_resolver.py), so there is no
 * second symbol-to-exchange map here to drift from it (G02). Gilts,
 * Treasuries and GBP/USD come from GET /api/v1/market/benchmarks. */
export const LIVE_EQUITY_SYMBOLS: readonly string[] = ['AAPL', 'MSFT', 'VOD', 'BP', 'AZN']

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
    getEquityQuotes([...LIVE_EQUITY_SYMBOLS])
      .then((rows) => {
        const bySymbol: Record<string, LiveQuote> = {}
        for (const row of rows) {
          // The backend echoes each symbol as sent.
          const quote = toLiveEquityQuote(row)
          if (quote) bySymbol[row.ticker] = quote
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
