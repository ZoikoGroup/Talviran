import { describe, expect, it } from 'vitest'
import { parseStoredAnswer, splitStored } from './storedMessage'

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

describe('parseStoredAnswer', () => {
  const meta = {
    facts: { title: 'UK 10Y', rows: [['Yield', '4.50%']] },
    citations: [{ label: 'Bank of England', pill: 'DELAYED', kind: 'link' }],
    note: 'Data is delayed.',
  }
  it('takes text, facts, citations and note from the one stored answer', () => {
    const parsed = parseStoredAnswer(`The 10-year yield was 4.50%.\n\n<!--METADATA\n${JSON.stringify(meta)}\n-->`)
    expect(parsed).toEqual({
      findings: 'The 10-year yield was 4.50%.',
      facts: meta.facts,
      citations: meta.citations,
      note: 'Data is delayed.',
    })
  })
  it('gives an answer with no metadata no table or sources', () => {
    expect(parseStoredAnswer('Just text.')).toEqual({ findings: 'Just text.', facts: null, citations: [], note: null })
  })
  it('never prints a malformed block as raw JSON', () => {
    const parsed = parseStoredAnswer('Text.\n<!--METADATA\n{not json\n-->')
    expect(parsed.findings).toBe('Text.')
    expect(parsed.facts).toBeNull()
  })
})
