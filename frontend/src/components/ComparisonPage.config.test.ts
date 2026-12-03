import { readFileSync } from 'fs'
import { dirname, join } from 'path'
import { fileURLToPath } from 'url'
import { describe, expect, it } from 'vitest'

// 2026-12-03 G05 remediation regression guard. The per-asset "Real-Time
// Market Card" grid sits directly beside the live TradingView comparison
// chart on this same page, so it must never show a number the chart (or
// the catalog) didn't actually provide. It used to fall back to a
// hardcoded '$250.00' / '+1.25%' whenever a symbol wasn't found in
// livePrices or GLOBAL_MARKET_ASSETS (e.g. stale sessionStorage carrying a
// since-renamed symbol like 'BP.L'/'AZN.L' after the G03 ADR-alignment
// fix) - a fabricated price/change shown as if it were real, right next to
// genuinely live chart data for other assets in the same grid.
const SOURCE = readFileSync(
  join(dirname(fileURLToPath(import.meta.url)), 'ComparisonPage.tsx'),
  'utf-8'
)

describe('ComparisonPage market card fallback', () => {
  it('never falls back to a fabricated placeholder price or change', () => {
    expect(SOURCE).not.toContain("'$250.00'")
    expect(SOURCE).not.toContain("'+1.25%'")
  })

  it('falls back to the honest NOT_AVAILABLE label instead', () => {
    expect(SOURCE).toMatch(/liveAsset\s*\?\s*liveAsset\.price\s*:\s*NOT_AVAILABLE/)
    expect(SOURCE).toMatch(/liveAsset\s*\?\s*liveAsset\.pctChange\s*:\s*null/)
  })
})
