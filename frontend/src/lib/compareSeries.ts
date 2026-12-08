import type { MarketSeries } from '@/lib/api'
import { LIVE_QUOTE_BACKEND_TICKERS } from '@/hooks/useLiveQuotes'

/** The one payload behind Compare's chart, its data table and its exports
 * (TAL-GAP-001 G05). Built only from GET /market/series, so all three show
 * the same dates and values. A day an instrument has no value for is null,
 * never zero and never carried forward (V04). */

/** The backend key for a catalog symbol: the exchange ticker for a pilot
 * equity, the symbol itself for a benchmark ("UK 10Y Gilt"). */
export function seriesKeyFor(symbol: string): string {
  return LIVE_QUOTE_BACKEND_TICKERS[symbol] ?? symbol
}

export type ChartMode = 'level' | 'change'

export interface ComparedSeries {
  symbol: string
  unit: string
  currencyCode: string | null
  source: string
  firstDate: string
  lastDate: string
  first: number
  last: number
  /** Change from the first to the last day shown, in % of the first value. */
  changePct: number | null
}

export interface ComparisonRow {
  date: string
  /** The stored value per symbol on this date, or null when there is none. */
  values: Record<string, number | null>
  /** % change from that symbol's first value shown, or null. */
  changes: Record<string, number | null>
}

export interface ComparisonPayload {
  series: ComparedSeries[]
  /** Symbols Talvrin has no history for. */
  unavailable: string[]
  rows: ComparisonRow[]
  /** True when every series shares one unit and currency, so levels can
   * share an axis; otherwise only % change is comparable. */
  levelsComparable: boolean
}

const pctChange = (from: number, to: number): number | null =>
  from === 0 ? null : ((to - from) / from) * 100

export function buildComparison(
  symbols: string[],
  bySymbol: Record<string, MarketSeries | undefined>
): ComparisonPayload {
  const series: ComparedSeries[] = []
  const unavailable: string[] = []
  const valueMaps: Record<string, Map<string, number>> = {}
  const dates = new Set<string>()

  for (const symbol of symbols) {
    const s = bySymbol[symbol]
    const points = (s?.available ? s.points : [])
      .map((p) => ({ date: p.date, value: Number(p.value) }))
      .filter((p) => Number.isFinite(p.value))
    if (!s || points.length === 0) {
      unavailable.push(symbol)
      continue
    }
    valueMaps[symbol] = new Map(points.map((p) => [p.date, p.value]))
    points.forEach((p) => dates.add(p.date))
    const first = points[0]
    const last = points[points.length - 1]
    series.push({
      symbol,
      unit: s.unit ?? '',
      currencyCode: s.currencyCode,
      source: s.source ?? '',
      firstDate: first.date,
      lastDate: last.date,
      first: first.value,
      last: last.value,
      changePct: pctChange(first.value, last.value),
    })
  }

  const rows = [...dates].sort().map((date) => {
    const values: Record<string, number | null> = {}
    const changes: Record<string, number | null> = {}
    for (const s of series) {
      const v = valueMaps[s.symbol].get(date)
      values[s.symbol] = v ?? null
      changes[s.symbol] = v === undefined ? null : pctChange(s.first, v)
    }
    return { date, values, changes }
  })

  const levelsComparable =
    series.length > 0 &&
    series.every((s) => s.unit === series[0].unit && s.currencyCode === series[0].currencyCode)

  return { series, unavailable, rows, levelsComparable }
}

/** A stored value as every Compare surface spells it. */
export function formatSeriesValue(
  value: number | null,
  unit: string,
  currency: string | null
): string {
  if (value === null) return '—'
  if (unit === 'PERCENT') return `${value.toFixed(3)}%`
  if (unit === 'RATE') return value.toFixed(4)
  if (currency === 'USD') return `$${value.toFixed(2)}`
  if (currency === 'GBP') return `£${value.toFixed(2)}`
  return currency ? `${value.toFixed(2)} ${currency}` : value.toFixed(2)
}

export function formatChange(pct: number | null): string {
  if (pct === null || !Number.isFinite(pct)) return '—'
  return `${pct >= 0 ? '+' : ''}${pct.toFixed(2)}%`
}

/** The data table as Markdown rows, for the Markdown export. */
export function comparisonMarkdownTable(payload: ComparisonPayload): string {
  if (payload.series.length === 0) return '_No Talvrin history for these instruments._\n'
  const head = `| Date | ${payload.series.map((s) => s.symbol).join(' | ')} |\n`
  const divider = `| :--- | ${payload.series.map(() => '---:').join(' | ')} |\n`
  const body = payload.rows
    .map(
      (r) =>
        `| ${r.date} | ${payload.series
          .map((s) => formatSeriesValue(r.values[s.symbol], s.unit, s.currencyCode))
          .join(' | ')} |`
    )
    .join('\n')
  return `${head}${divider}${body}\n`
}
