import { describe, expect, it } from 'vitest'
import { mapToTradingViewSymbol } from '@/components/TradingViewWidget'
import type { BenchmarkQuote, EquityQuote } from '@/lib/api'
import { LIVE_EQUITY_SYMBOLS, toLiveBenchmarkQuote, toLiveEquityQuote } from './useLiveQuotes'

// 2026-12-05 remediation regression tests (live verification report).

const bpRow = (overrides: Partial<EquityQuote> = {}): EquityQuote => ({
  ticker: 'NYSE:BP',
  available: true,
  name: 'BP p.l.c.',
  closePrice: '49.79000',
  currencyCode: 'USD',
  asOf: '2026-10-29T06:45:25.603181+00:00',
  freshness: 'UNAVAILABLE',
  source: 'Twelve Data',
  ...overrides,
})

describe('LIVE_EQUITY_SYMBOLS', () => {
  it('asks for plain symbols, leaving exchange resolution to the backend (G02)', () => {
    // No exchange map here to drift from chat's: AstraZeneca is "AZN" on
    // the wire, whatever exchange the backend's feed keys it under, and
    // the TradingView chart symbol stays a separate concern.
    expect(LIVE_EQUITY_SYMBOLS).toEqual(['AAPL', 'MSFT', 'VOD', 'BP', 'AZN'])
    expect(LIVE_EQUITY_SYMBOLS.some((s) => s.includes(':'))).toBe(false)
    expect(mapToTradingViewSymbol('AZN')).toBe('NYSE:AZN')
  })
})

describe('toLiveEquityQuote', () => {
  it('shows the as-of date beside the freshness pill, so an old price never reads as current', () => {
    expect(toLiveEquityQuote(bpRow())).toEqual({
      price: '$49.79',
      freshness: 'As of 29 Oct 2026 · UNAVAILABLE',
      source: 'Twelve Data',
    })
  })

  it('never fills in a missing freshness pill as CURRENT', () => {
    const quote = toLiveEquityQuote(bpRow({ freshness: null }))
    expect(quote?.freshness).toBe('As of 29 Oct 2026')
    expect(quote?.freshness).not.toContain('CURRENT')

    const noDates = toLiveEquityQuote(bpRow({ freshness: null, asOf: null }))
    expect(noDates?.freshness).toBe('As-of date unavailable')
  })

  it('returns null (keep the static row) when the backend has no real value', () => {
    expect(toLiveEquityQuote(bpRow({ available: false }))).toBeNull()
    expect(toLiveEquityQuote(bpRow({ closePrice: null }))).toBeNull()
    expect(toLiveEquityQuote(bpRow({ currencyCode: null }))).toBeNull()
  })
})

const ukRow = (overrides: Partial<BenchmarkQuote> = {}): BenchmarkQuote => ({
  symbol: 'UK 10Y Gilt',
  available: true,
  value: '5.162932',
  displayValue: '5.163%',
  unit: 'PERCENT',
  asOf: '2026-12-04',
  freshness: 'CURRENT',
  source: 'Bank of England nominal spot curve',
  change: '▲ 10.0 bps',
  direction: 'up',
  ...overrides,
})

describe('toLiveBenchmarkQuote', () => {
  it('shows the backend-formatted value with its market date and change (G03)', () => {
    expect(toLiveBenchmarkQuote(ukRow())).toEqual({
      price: '5.163%',
      freshness: 'As of 04 Dec 2026 · CURRENT',
      source: 'Bank of England nominal spot curve',
      change: '▲ 10.0 bps',
      direction: 'up',
    })
  })

  it('carries no change when there is no earlier day', () => {
    const quote = toLiveBenchmarkQuote(ukRow({ change: null, direction: null }))
    expect(quote).not.toHaveProperty('change')
    expect(quote).not.toHaveProperty('direction')
  })

  it('is null when the backend has nothing to show', () => {
    expect(toLiveBenchmarkQuote(ukRow({ available: false }))).toBeNull()
    expect(toLiveBenchmarkQuote(ukRow({ displayValue: null }))).toBeNull()
  })
})
