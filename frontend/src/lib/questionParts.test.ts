import { describe, expect, it } from 'vitest'
import { isMultiPartQuestion, questionParts } from './questionParts'

// The same cases as backend/tests/unit/test_research_run_plan.py::test_split_question,
// so the chat and the research-run planner agree on what a part is.
const CASES: [string, string[]][] = [
  ['What is the UK 10 year gilt yield?', ['What is the UK 10 year gilt yield?']],
  [
    'What is GBP/USD? What is the latest UK inflation?',
    ['What is GBP/USD?', 'What is the latest UK inflation?'],
  ],
  ['1. UK 10y yield\n2. US 10y yield\n3. GBP/USD', ['UK 10y yield', 'US 10y yield', 'GBP/USD']],
  ['gilt list; treasury list', ['gilt list', 'treasury list']],
  // Never split at "and": these are single questions the routes answer whole.
  [
    'How many gilts and US treasuries do you cover?',
    ['How many gilts and US treasuries do you cover?'],
  ],
  ['Compare the UK and US 10-year yields', ['Compare the UK and US 10-year yields']],
  // Duplicates and fragments are dropped.
  ['GBP/USD? gbp/usd? ok?', ['GBP/USD?']],
]

describe('questionParts', () => {
  it.each(CASES)('splits %j', (question, parts) => {
    expect(questionParts(question)).toEqual(parts)
  })

  it('treats only a question with two or more parts as multi-part', () => {
    expect(isMultiPartQuestion('What is GBP/USD? What is UK inflation?')).toBe(true)
    expect(isMultiPartQuestion('What is GBP/USD?')).toBe(false)
    expect(isMultiPartQuestion('What is GBP/USD???')).toBe(false)
    expect(isMultiPartQuestion('hi?')).toBe(false)
  })
})
