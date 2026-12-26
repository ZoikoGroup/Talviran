/** One CSV cell: quotes doubled, and a cell a spreadsheet would run as a
 * formula (=, +, @, a tab or return, or - before a non-number) made text. */
export function csvCell(value: string): string {
  const safe = /^[=+@\t\r]|^-(?![\d.])/.test(value) ? `'${value}` : value
  return `"${safe.replace(/"/g, '""')}"`
}

export function factsCsv(rows: [string, string][]): string {
  return rows.map(([k, v]) => `${csvCell(k)},${csvCell(v)}`).join('\n')
}
