import { describe, expect, it } from 'vitest'
import type { MarketSeries } from '@/lib/api'
import {
  buildComparison,
  comparisonMarkdownTable,
  formatChange,
  formatSeriesValue,
  seriesKeyFor,
} from './compareSeries'

// TAL-GAP-001 G05 / V04: Compare's chart, table and exports share one
// payload, and a missing day is null - never zero, never carried forward.

const series = (
  key: string,
  unit: string,
  points: [string, string][],
  currencyCode: string | null = null
): MarketSeries => ({
  key,
  available: true,
  unit,
  currencyCode,
  source: 'test source',
  points: points.map(([date, value]) => ({ date, value })),
})

const uk = series('UK 10Y Gilt', 'PERCENT', [
  ['2026-12-01', '5.0'],
  ['2026-12-03', '5.1'],
])
const us = series('US 10Y Treasury', 'PERCENT', [
  ['2026-12-01', '4.0'],
  ['2026-12-02', '4.2'],
  ['2026-12-03', '4.4'],
])
const aapl = series('NASDAQ:AAPL', 'PRICE', [['2026-12-03', '347.14']], 'USD')

describe('seriesKeyFor', () => {
  it('sends the exchange ticker for an equity and the symbol for a benchmark', () => {
    expect(seriesKeyFor('AAPL')).toBe('NASDAQ:AAPL')
    expect(seriesKeyFor('UK 10Y Gilt')).toBe('UK 10Y Gilt')
  })
})

describe('buildComparison', () => {
  it('aligns every date and leaves a missing day null, not zero', () => {
    const p = buildComparison(['UK 10Y Gilt', 'US 10Y Treasury'], {
      'UK 10Y Gilt': uk,
      'US 10Y Treasury': us,
    })
    expect(p.rows.map((r) => r.date)).toEqual(['2026-12-01', '2026-12-02', '2026-12-03'])
    expect(p.rows[1].values['UK 10Y Gilt']).toBeNull()
    expect(p.rows[1].changes['UK 10Y Gilt']).toBeNull()
    expect(p.rows[1].values['US 10Y Treasury']).toBe(4.2)
  })

  it('measures change from each series’ own first day', () => {
    const p = buildComparison(['UK 10Y Gilt', 'US 10Y Treasury'], {
      'UK 10Y Gilt': uk,
      'US 10Y Treasury': us,
    })
    expect(p.rows[2].changes['US 10Y Treasury']).toBeCloseTo(10)
    expect(p.series.find((s) => s.symbol === 'UK 10Y Gilt')?.changePct).toBeCloseTo(2)
  })

  it('lists an instrument with no history as unavailable instead of charting it', () => {
    const p = buildComparison(['UK 10Y Gilt', 'NVDA'], {
      'UK 10Y Gilt': uk,
      NVDA: { ...uk, key: 'NVDA', available: false, points: [] },
    })
    expect(p.unavailable).toEqual(['NVDA'])
    expect(p.series.map((s) => s.symbol)).toEqual(['UK 10Y Gilt'])
  })

  it('only lets levels share an axis when units and currencies match', () => {
    expect(
      buildComparison(['UK 10Y Gilt', 'US 10Y Treasury'], { 'UK 10Y Gilt': uk, 'US 10Y Treasury': us })
        .levelsComparable
    ).toBe(true)
    expect(buildComparison(['UK 10Y Gilt', 'AAPL'], { 'UK 10Y Gilt': uk, AAPL: aapl }).levelsComparable).toBe(
      false
    )
  })
})

describe('formatting shared by chart, table and exports', () => {
  it('spells values the way the cards do', () => {
    expect(formatSeriesValue(5.162932, 'PERCENT', null)).toBe('5.163%')
    expect(formatSeriesValue(1.29841, 'RATE', null)).toBe('1.2984')
    expect(formatSeriesValue(347.14, 'PRICE', 'USD')).toBe('$347.14')
    expect(formatSeriesValue(null, 'PRICE', 'USD')).toBe('—')
    expect(formatChange(2)).toBe('+2.00%')
    expect(formatChange(null)).toBe('—')
  })

  it('puts the same values in the Markdown table, gaps as —', () => {
    const p = buildComparison(['UK 10Y Gilt', 'US 10Y Treasury'], {
      'UK 10Y Gilt': uk,
      'US 10Y Treasury': us,
    })
    const md = comparisonMarkdownTable(p)
    expect(md).toContain('| 2026-12-02 | — | 4.200% |')
    expect(md).toContain('| 2026-12-03 | 5.100% | 4.400% |')
  })
})
