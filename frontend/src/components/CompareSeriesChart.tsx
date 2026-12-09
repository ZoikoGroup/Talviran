import { useState } from 'react'
import {
  CartesianGrid,
  Line,
  LineChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts'
import { Loader2 } from 'lucide-react'
import {
  formatChange,
  formatSeriesValue,
  type ChartMode,
  type ComparisonPayload,
} from '@/lib/compareSeries'

export const RANGE_OPTIONS: { label: string; days: number }[] = [
  { label: '1M', days: 31 },
  { label: '3M', days: 92 },
  { label: '1Y', days: 365 },
  { label: 'All', days: 3650 },
]

interface Props {
  payload: ComparisonPayload
  colors: Record<string, string>
  mode: ChartMode
  onModeChange: (mode: ChartMode) => void
  days: number
  onDaysChange: (days: number) => void
  loading: boolean
  failed: boolean
}

/** Compare's chart and its data table, both drawn from one payload built
 * from Talvrin's own stored history (TAL-GAP-001 G05). Days without a
 * value are gaps in the table ("—") and the line simply joins the days
 * that do have one; nothing is filled in. */
export default function CompareSeriesChart({
  payload,
  colors,
  mode,
  onModeChange,
  days,
  onDaysChange,
  loading,
  failed,
}: Props) {
  const [showTable, setShowTable] = useState(false)
  const effectiveMode: ChartMode = payload.levelsComparable ? mode : 'change'
  const unit = payload.series[0]?.unit ?? ''
  const currency = payload.series[0]?.currencyCode ?? null

  const data = payload.rows.map((r) => {
    const point: Record<string, string | number | null> = { date: r.date }
    for (const s of payload.series) {
      point[s.symbol] = effectiveMode === 'level' ? r.values[s.symbol] : r.changes[s.symbol]
    }
    return point
  })

  const tickFormat = (v: number) =>
    effectiveMode === 'level' ? formatSeriesValue(v, unit, currency) : formatChange(v)

  const pill = (active: boolean) =>
    `rounded-md px-2.5 py-1 text-[11px] font-semibold transition ${
      active ? 'bg-primary text-primary-foreground' : 'text-muted-foreground hover:text-foreground'
    }`

  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="inline-flex rounded-lg border border-border/80 bg-muted/40 p-0.5" role="group" aria-label="Chart values">
          <button
            type="button"
            className={pill(effectiveMode === 'change')}
            aria-pressed={effectiveMode === 'change'}
            onClick={() => onModeChange('change')}
          >
            % change
          </button>
          <button
            type="button"
            className={pill(effectiveMode === 'level')}
            aria-pressed={effectiveMode === 'level'}
            disabled={!payload.levelsComparable}
            title={
              payload.levelsComparable
                ? 'Show each value as stored'
                : 'Values only share an axis when every instrument has the same unit and currency'
            }
            onClick={() => onModeChange('level')}
          >
            Value
          </button>
        </div>
        <div className="inline-flex rounded-lg border border-border/80 bg-muted/40 p-0.5" role="group" aria-label="Date range">
          {RANGE_OPTIONS.map((r) => (
            <button
              key={r.label}
              type="button"
              className={pill(days === r.days)}
              aria-pressed={days === r.days}
              onClick={() => onDaysChange(r.days)}
            >
              {r.label}
            </button>
          ))}
        </div>
      </div>

      <div className="relative h-[380px] w-full rounded-lg border border-border/80 bg-background p-2">
        {loading && (
          <div className="absolute inset-0 z-10 flex items-center justify-center gap-2 text-xs text-muted-foreground">
            <Loader2 className="h-4 w-4 animate-spin" /> Loading Talvrin history…
          </div>
        )}
        {!loading && failed && (
          <div className="flex h-full items-center justify-center text-xs text-muted-foreground">
            Could not load history. The cards below still show the latest values.
          </div>
        )}
        {!loading && !failed && payload.series.length === 0 && (
          <div className="flex h-full items-center justify-center px-6 text-center text-xs text-muted-foreground">
            Talvrin has no stored history for these instruments. Charts cover UK gilt and US
            Treasury yields, GBP/USD, and AAPL, MSFT, BP, AZN and VOD.
          </div>
        )}
        {!loading && !failed && payload.series.length > 0 && (
          <ResponsiveContainer width="100%" height="100%">
            <LineChart data={data} margin={{ top: 8, right: 16, left: 8, bottom: 0 }}>
              <CartesianGrid strokeDasharray="3 3" vertical={false} stroke="hsl(var(--border))" opacity={0.5} />
              <XAxis
                dataKey="date"
                axisLine={false}
                tickLine={false}
                minTickGap={24}
                tick={{ fontSize: 11, fill: 'hsl(var(--muted-foreground))' }}
              />
              <YAxis
                domain={['auto', 'auto']}
                axisLine={false}
                tickLine={false}
                width={72}
                tickFormatter={tickFormat}
                tick={{ fontSize: 11, fill: 'hsl(var(--muted-foreground))' }}
              />
              <Tooltip
                contentStyle={{
                  backgroundColor: 'hsl(var(--card))',
                  borderColor: 'hsl(var(--border))',
                  borderRadius: '8px',
                  fontSize: '12px',
                }}
                formatter={(_v, name, item) => {
                  const symbol = String(name)
                  const s = payload.series.find((x) => x.symbol === symbol)
                  const row = payload.rows.find((r) => r.date === item.payload.date)
                  if (!s || !row) return ['—', symbol]
                  const value = formatSeriesValue(row.values[symbol], s.unit, s.currencyCode)
                  return [`${value} (${formatChange(row.changes[symbol])})`, symbol]
                }}
              />
              {payload.series.map((s) => (
                <Line
                  key={s.symbol}
                  type="linear"
                  dataKey={s.symbol}
                  stroke={colors[s.symbol]}
                  strokeWidth={2}
                  dot={payload.rows.length <= 40 ? { r: 2.5 } : false}
                  connectNulls
                  isAnimationActive={false}
                />
              ))}
            </LineChart>
          </ResponsiveContainer>
        )}
      </div>

      <div className="flex flex-wrap items-center justify-between gap-2 text-[11px] text-muted-foreground">
        <span>
          {effectiveMode === 'change'
            ? '% change from each instrument’s first day shown. '
            : ''}
          Daily values Talvrin has stored: closing prices, curve yields and exchange rates, one
          per day. Days without a value are left out, not filled in.
        </span>
        {payload.series.length > 0 && (
          <button
            type="button"
            onClick={() => setShowTable((v) => !v)}
            aria-expanded={showTable}
            className="font-semibold text-primary hover:underline"
          >
            {showTable ? 'Hide data table' : 'Show data table'}
          </button>
        )}
      </div>

      {payload.unavailable.length > 0 && (
        <p className="text-[11px] text-amber-500">
          No Talvrin history for {payload.unavailable.join(', ')}, so not charted.
        </p>
      )}

      {showTable && payload.series.length > 0 && (
        <div className="max-h-[320px] overflow-auto rounded-lg border border-border/80">
          <table className="w-full text-[12px]">
            <caption className="sr-only">Daily values charted above</caption>
            <thead className="sticky top-0 bg-muted">
              <tr>
                <th scope="col" className="px-3 py-2 text-left font-semibold">Date</th>
                {payload.series.map((s) => (
                  <th key={s.symbol} scope="col" className="px-3 py-2 text-right font-semibold">
                    {s.symbol}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {[...payload.rows].reverse().map((r) => (
                <tr key={r.date} className="border-t border-border/50">
                  <th scope="row" className="px-3 py-1.5 text-left font-mono font-normal">{r.date}</th>
                  {payload.series.map((s) => (
                    <td key={s.symbol} className="px-3 py-1.5 text-right font-mono">
                      {formatSeriesValue(r.values[s.symbol], s.unit, s.currencyCode)}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  )
}
