import { describe, expect, it } from 'vitest'
import { scenarioQuestion, scenarioTarget, scenarioValueProblem } from './scenario'

const gilt = {
  title: '4¼% Treasury Gilt 2036 — yield scenario',
  rows: [
    ['Instrument', '4¼% Treasury Gilt 2036'],
    ['ISIN', 'GB0032452392'],
    ['Baseline (model estimate)', '4.512% yield'],
  ] as [string, string][],
}

describe('scenarioTarget', () => {
  it('finds the bond a scenario answer was for', () => {
    expect(scenarioTarget(gilt)).toEqual({ identifier: 'GB0032452392', kind: 'ISIN' })
    expect(
      scenarioTarget({ title: 'x — yield scenario', rows: [['CUSIP', '91282CRY9']] }),
    ).toEqual({ identifier: '91282CRY9', kind: 'CUSIP' })
  })

  it('ignores answers that are not scenarios, or name no identifier', () => {
    expect(scenarioTarget(null)).toBeNull()
    expect(scenarioTarget({ title: 'US Treasury security', rows: [['CUSIP', '91282CRY9']] }))
      .toBeNull()
    expect(scenarioTarget({ title: 'x — yield scenario', rows: [['Instrument', 'x']] })).toBeNull()
  })
})

describe('scenarioQuestion', () => {
  // The same strings backend/tests/unit/test_scenario_shock_parsing.py reads.
  it('asks in the forms the backend reads', () => {
    const isin = { identifier: 'GB0032452392', kind: 'ISIN' as const }
    const cusip = { identifier: '91282CRY9', kind: 'CUSIP' as const }
    expect(scenarioQuestion(isin, 'rise', '75')).toBe("What if GB0032452392's yield rose by 75 bp?")
    expect(scenarioQuestion(cusip, 'fall', ' 12.5 ')).toBe(
      "What if 91282CRY9's yield fell by 12.5 bp?",
    )
    expect(scenarioQuestion(isin, 'set', '5.5')).toBe('What if GB0032452392 had a yield of 5.5%?')
  })
})

describe('scenarioValueProblem', () => {
  it('accepts plain numbers inside the limits', () => {
    expect(scenarioValueProblem('rise', '50')).toBeNull()
    expect(scenarioValueProblem('fall', '500')).toBeNull()
    expect(scenarioValueProblem('set', '0')).toBeNull()
    expect(scenarioValueProblem('set', '20')).toBeNull()
  })

  it('refuses anything else, as the server would', () => {
    expect(scenarioValueProblem('rise', '')).not.toBeNull()
    expect(scenarioValueProblem('rise', '-5')).not.toBeNull()
    expect(scenarioValueProblem('rise', '1e3')).not.toBeNull()
    expect(scenarioValueProblem('rise', '0')).not.toBeNull()
    expect(scenarioValueProblem('rise', '501')).not.toBeNull()
    expect(scenarioValueProblem('set', '21')).not.toBeNull()
  })
})
