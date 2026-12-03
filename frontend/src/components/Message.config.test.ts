import { readFileSync } from 'fs'
import { dirname, join } from 'path'
import { fileURLToPath } from 'url'
import { describe, expect, it } from 'vitest'

// 2026-12-03 regression guard. The Export Dossier's citation table used to
// label its columns "Classification" / "Verification State" but actually
// populate them with c.pill (the real freshness/verification status badge -
// CURRENT/DELAYED/STALE/UNAVAILABLE/SOURCE) under "Classification" and
// c.meta (a descriptive reference note, e.g. a licence/publish-date string)
// under "Verification State" - exactly backwards from the live in-app
// Evidence component's own field semantics. A source whose freshness was
// genuinely UNAVAILABLE rendered that fact under the wrong header, in a
// document whose whole purpose is to be an auditable evidence trail.
const SOURCE = readFileSync(
  join(dirname(fileURLToPath(import.meta.url)), 'Message.tsx'),
  'utf-8'
)

describe('Export Dossier citation table column mapping', () => {
  it('no longer has a "Classification" header for the freshness pill', () => {
    expect(SOURCE).not.toContain('<th>Classification</th>')
  })

  it('labels the pill column "Verification State", matching what it renders', () => {
    const headerIdx = SOURCE.indexOf('<th>Verification State</th>')
    const referenceHeaderIdx = SOURCE.indexOf('<th>Reference Detail</th>')
    expect(headerIdx).toBeGreaterThan(-1)
    expect(referenceHeaderIdx).toBeGreaterThan(-1)
    expect(headerIdx).toBeLessThan(referenceHeaderIdx)
  })

  it('renders c.pill before c.meta in the citation row, matching the header order', () => {
    const rowsMatch = SOURCE.match(/const citationsRows = parsedCitations\.map\(c => `([\s\S]*?)`\)\.join/)
    expect(rowsMatch).not.toBeNull()
    const rowTemplate = rowsMatch![1]
    const pillIdx = rowTemplate.indexOf('c.pill')
    const metaIdx = rowTemplate.indexOf('c.meta')
    expect(pillIdx).toBeGreaterThan(-1)
    expect(metaIdx).toBeGreaterThan(-1)
    expect(pillIdx).toBeLessThan(metaIdx)
  })
})
