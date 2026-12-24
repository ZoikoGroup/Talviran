// The scenario editor (plan item 2.2): under a yield-scenario answer, the
// user changes the shock and asks again about the same bond. The question
// it sends is plain chat text in exactly the forms the backend's
// parse_yield_shock reads (backend/tests/unit/test_scenario_shock_parsing.py
// and the scenario integration tests check them), naming the bond by the
// ISIN or CUSIP row of the answer's own facts table - never by name, so the
// same bond is found again, never a guessed one.

export type ScenarioMove = 'rise' | 'fall' | 'set'

export interface ScenarioTarget {
  identifier: string
  kind: 'ISIN' | 'CUSIP'
}

const SCENARIO_TITLE_SUFFIX = '— yield scenario'

/** The bond a scenario answer was for, or null if the facts are not a scenario's. */
export function scenarioTarget(
  facts: { title: string; rows: [string, string][] } | null | undefined,
): ScenarioTarget | null {
  if (!facts || !facts.title.trim().endsWith(SCENARIO_TITLE_SUFFIX)) return null
  for (const [label, value] of facts.rows) {
    if ((label === 'ISIN' || label === 'CUSIP') && value.trim()) {
      return { identifier: value.trim(), kind: label }
    }
  }
  return null
}

const NUMBER = /^\d+(\.\d+)?$/

/** Why a value cannot be sent, or null if it can. The limits are the
 * scenario specs' own (a move of up to 500 bp; a yield of 20% at most); the
 * server checks them again. */
export function scenarioValueProblem(move: ScenarioMove, raw: string): string | null {
  const value = raw.trim()
  if (!NUMBER.test(value)) return 'Enter a number, such as 50 or 4.5.'
  const n = Number(value)
  if (move === 'set') return n > 20 ? 'A yield of 20% at most.' : null
  if (n === 0) return 'Enter a change above zero.'
  return n > 500 ? 'A move of up to 500 bp.' : null
}

/** The chat question for a changed shock on the same bond. */
export function scenarioQuestion(target: ScenarioTarget, move: ScenarioMove, raw: string): string {
  const value = raw.trim()
  if (move === 'set') return `What if ${target.identifier} had a yield of ${value}%?`
  const verb = move === 'rise' ? 'rose' : 'fell'
  return `What if ${target.identifier}'s yield ${verb} by ${value} bp?`
}
