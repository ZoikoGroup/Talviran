import { describe, expect, it } from 'vitest'
import { csvCell, factsCsv } from './csv'

describe('csvCell', () => {
  it('doubles embedded quotes', () => {
    expect(csvCell('4 1/4% "Treasury" 2036')).toBe('"4 1/4% ""Treasury"" 2036"')
  })
  it('keeps a spreadsheet from running a cell as a formula', () => {
    expect(csvCell('=HYPERLINK("x")')).toBe('"\'=HYPERLINK(""x"")"')
    expect(csvCell('+1')).toBe('"\'+1"')
    expect(csvCell('@SUM(A1)')).toBe('"\'@SUM(A1)"')
    expect(csvCell('-cmd')).toBe('"\'-cmd"')
  })
  it('leaves negative numbers as numbers', () => {
    expect(csvCell('-0.25%')).toBe('"-0.25%"')
    expect(csvCell('-.5')).toBe('"-.5"')
  })
})

describe('factsCsv', () => {
  it('writes one row per fact', () => {
    expect(factsCsv([['10 Year', '5.04%'], ['Change', '-0.02']])).toBe('"10 Year","5.04%"\n"Change","-0.02"')
  })
})
