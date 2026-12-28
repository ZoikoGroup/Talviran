/** The numbers a facts table may be drawn as (AT10: chart, table and CSV
 * show one snapshot). A value is charted only when the whole cell is one
 * number - optionally signed, with thousands commas, a leading $ £ € or a
 * trailing % - and every row carries the same unit. Anything else (a date,
 * a tenor, a move between two days, mixed units) keeps the table only:
 * reading the first digits of "7 Sep 2036" as 7 would chart a value the
 * table never states. */

const NUMBER = /^([+-]?)([$£€]?)(\d{1,3}(?:,\d{3})+|\d+)(\.\d+)?(%?)$/

export interface ChartPoint {
  name: string
  value: number
}

function parse(cell: string): { value: number; unit: string } | null {
  const match = NUMBER.exec(cell.trim())
  if (!match) return null
  const [, sign, currency, whole, fraction = '', percent] = match
  if (currency && percent) return null
  const value = Number(`${sign}${whole.replace(/,/g, '')}${fraction}`)
  return Number.isFinite(value) ? { value, unit: currency || percent } : null
}

export function chartPoints(rows: [string, string][], minimum = 3): ChartPoint[] | null {
  if (rows.length < minimum) return null
  const points: ChartPoint[] = []
  let unit: string | null = null
  for (const [name, cell] of rows) {
    const parsed = parse(cell)
    if (!parsed) return null
    if (unit !== null && parsed.unit !== unit) return null
    unit = parsed.unit
    points.push({ name, value: parsed.value })
  }
  return points
}
