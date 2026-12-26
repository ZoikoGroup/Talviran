import { describe, expect, it } from 'vitest'
import { hypothesisView, savedHypothesisStatus } from './hypothesis'

const rows: [string, string][] = [
  ['Your hypothesis', 'The US Treasury 10-year par yield rose every day from 2 Jan 2026 to 9 Jan 2026.'],
  ['Series', 'US Treasury 10-year par yield'],
  ['Dates', '2026-01-02 to 2026-01-09: 6 dates, 6 values held'],
  ['Test', 'Contradicted by any day the value did not rise.'],
  ['Result', 'Contradicted, for the stated conditions'],
  ['Overall change', '0.01 percentage points'],
  ['Evidence for', '2'],
  ['For', '2026-01-02 4.19% → 2026-01-05 4.20%'],
  ['For', '2026-01-05 4.20% → 2026-01-06 4.21%'],
  ['Evidence against', '3'],
  ['Against', '2026-01-06 4.21% → 2026-01-07 4.18%'],
  ['Against', '2026-01-07 4.18% → 2026-01-08 4.17%'],
  ['Against', 'and 1 more'],
  ['No value held', '2026-01-19'],
]

describe('hypothesisView', () => {
  it('groups a hypothesis answer by result, test and evidence each way', () => {
    const view = hypothesisView({ title: 'Hypothesis test - US Treasury 10-year par yield', rows })
    expect(view).not.toBeNull()
    expect(view!.result).toBe('contradicted')
    expect(view!.proposition).toMatch(/^The US Treasury/)
    expect(view!.details.map(([k]) => k)).toEqual(['Series', 'Dates', 'Test', 'Overall change'])
    expect(view!.forCount).toBe(2)
    expect(view!.forItems).toHaveLength(2)
    expect(view!.againstCount).toBe(3)
    expect(view!.againstItems).toEqual([
      '2026-01-06 4.21% → 2026-01-07 4.18%',
      '2026-01-07 4.18% → 2026-01-08 4.17%',
      'and 1 more',
    ])
    expect(view!.missing).toBe('2026-01-19')
    expect(view!.breaks).toBeNull()
  })

  it('reads supported and inconclusive results', () => {
    const with_ = (title: string) =>
      hypothesisView({
        title: 'Hypothesis test - x',
        rows: rows.map(([k, v]) => [k, k === 'Result' ? title : v] as [string, string]),
      })!.result
    expect(with_('Supported, for the stated conditions')).toBe('supported')
    expect(with_('Inconclusive')).toBe('inconclusive')
  })

  it('ignores any other facts table', () => {
    expect(hypothesisView({ title: 'UK 10Y gilt — yield scenario', rows })).toBeNull()
    expect(hypothesisView(null)).toBeNull()
    expect(hypothesisView({ title: 'Hypothesis test - x', rows: [['Series', 'x']] })).toBeNull()
  })
})


describe('savedHypothesisStatus', () => {
  it('shows the current outcome and, once evidence changed, what it was saved as', () => {
    expect(
      savedHypothesisStatus({ savedOutcome: 'INCONCLUSIVE', currentOutcome: 'SUPPORTED', evidenceChangedAt: '2026-12-25T10:00:00Z' }),
    ).toEqual({ current: 'Supported', result: 'supported', changedFrom: 'Inconclusive' })
    expect(
      savedHypothesisStatus({ savedOutcome: 'CONTRADICTED', currentOutcome: 'CONTRADICTED', evidenceChangedAt: null }),
    ).toEqual({ current: 'Contradicted', result: 'contradicted', changedFrom: null })
  })

  it('shows no outcome a source may not display', () => {
    const status = savedHypothesisStatus({
      savedOutcome: 'NOT_DISPLAYABLE', currentOutcome: 'NOT_DISPLAYABLE', evidenceChangedAt: null,
    })
    expect(status.result).toBeNull()
    expect(status.current).toMatch(/does not allow display/)
  })
})
