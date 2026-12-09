import { describe, expect, it } from 'vitest'
import { splitStored } from './storedMessage'

describe('splitStored', () => {
  it('drops the METADATA block and keeps its source labels', () => {
    const stored =
      'The coupon is 4.25% [1].\n\n<!--METADATA\n' +
      JSON.stringify({ citations: [{ label: 'UK DMO' }, { label: 'Bank of England' }] }) +
      '\n-->'
    expect(splitStored(stored)).toEqual({
      text: 'The coupon is 4.25% [1].',
      sources: ['UK DMO', 'Bank of England'],
    })
  })

  it('never shows a malformed block as raw JSON', () => {
    const stored = 'Answer.\n<!--METADATA\n{not json\n-->'
    expect(splitStored(stored)).toEqual({ text: 'Answer.', sources: [] })
  })

  it('strips the tagged-asset context prefix from a question', () => {
    const stored = '[Context: Tagged Asset Apple Inc. (AAPL)]. Query: What is the price?'
    expect(splitStored(stored).text).toBe('What is the price?')
  })

  it('leaves plain text alone', () => {
    expect(splitStored('Hello')).toEqual({ text: 'Hello', sources: [] })
  })
})
