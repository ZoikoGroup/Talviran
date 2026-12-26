import { describe, expect, it } from 'vitest'
import { correctionSummary } from './CorrectionNotice'
import type { CorrectionNotice } from '@/lib/api'

const notice: CorrectionNotice = {
  correctedAt: '2026-12-24T10:00:00Z',
  label: 'Treasury end-of-day price',
  oldValue: '99.500000',
  newValue: '101.000000',
  explanation: null,
  recalculations: [],
}

describe('correctionSummary', () => {
  it('names the corrected figure with its old and new values', () => {
    const text = correctionSummary(notice)
    expect(text).toMatch(/^A Treasury end-of-day price this answer used was corrected from 99\.500000 to 101\.000000 on /)
  })

  it('leaves the values out when a source does not allow display', () => {
    const text = correctionSummary({ ...notice, oldValue: null, newValue: null })
    expect(text).toMatch(/^A Treasury end-of-day price this answer used was corrected on /)
    expect(text).not.toContain('101')
  })
})
