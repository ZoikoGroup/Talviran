import { describe, expect, it } from 'vitest'
import { chartPoints } from './chartPoints'

describe('chartPoints', () => {
  it('charts a table of plain numbers in one unit, exactly as written', () => {
    expect(
      chartPoints([
        ['2Y', '4.15%'],
        ['10Y', '4.24%'],
        ['30Y', '-0.5%'],
      ]),
    ).toEqual([
      { name: '2Y', value: 4.15 },
      { name: '10Y', value: 4.24 },
      { name: '30Y', value: -0.5 },
    ])
    expect(chartPoints([['a', '$1,234.50'], ['b', '$12'], ['c', '$0.5']])?.map(p => p.value)).toEqual([
      1234.5, 12, 0.5,
    ])
  })

  it('never reads the first digits of a date, tenor or move as a value', () => {
    for (const cell of ['7 Sep 2036', '2026-01-14 4.15% → 2026-01-15 4.17%', '10Y', '4.25% (model)', '1,23']) {
      expect(chartPoints([['a', '1'], ['b', '2'], ['c', cell]])).toBeNull()
    }
  })

  it('keeps the table only when units differ or rows are too few', () => {
    expect(chartPoints([['a', '4.1%'], ['b', '$2'], ['c', '3%']])).toBeNull()
    expect(chartPoints([['a', '4.1%'], ['b', '3']  , ['c', '3%']])).toBeNull()
    expect(chartPoints([['a', '1'], ['b', '2']])).toBeNull()
  })
})
