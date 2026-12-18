import { describe, expect, it } from 'vitest'
import type { ResearchRunStep } from '@/lib/api'
import { stepLabel } from './RunProgress'

const step = (over: Partial<ResearchRunStep>): ResearchRunStep => ({
  key: 'part_1',
  operator: 'retrieve_evidence',
  state: 'PENDING',
  attempts: 0,
  reasonCode: null,
  question: 'What is GBP/USD?',
  ...over,
})

describe('stepLabel', () => {
  it('names each state in plain words', () => {
    expect(stepLabel(step({}))).toBe('Waiting')
    expect(stepLabel(step({ state: 'LEASED', attempts: 1 }))).toBe('Working')
    expect(stepLabel(step({ state: 'SUCCEEDED', attempts: 1 }))).toBe('Done')
    expect(stepLabel(step({ state: 'FAILED', attempts: 3 }))).toBe('Failed')
    expect(stepLabel(step({ state: 'CANCELED' }))).toBe('Stopped')
    expect(stepLabel(step({ state: 'BLOCKED', reasonCode: 'DEPENDENCY_FAILED' }))).toBe('Skipped')
  })

  it('shows retries and the limit that stopped a step', () => {
    expect(stepLabel(step({ state: 'READY', attempts: 1 }))).toBe('Retrying')
    expect(stepLabel(step({ state: 'LEASED', attempts: 2 }))).toBe('Working (try 2)')
    expect(stepLabel(step({ state: 'CANCELED', reasonCode: 'DEADLINE_EXCEEDED' }))).toBe(
      'Stopped: time limit'
    )
    expect(stepLabel(step({ state: 'BLOCKED', reasonCode: 'BUDGET_EXCEEDED' }))).toBe(
      'Skipped: budget used up'
    )
  })
})
