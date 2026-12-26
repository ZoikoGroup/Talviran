// The hypothesis view (plan item 2.4): a hypothesis-test answer's facts
// table, regrouped for display. The rows are the backend's own
// (evidence/hypothesis_question.py::describe_outcome); nothing here is
// computed, only sorted into result, test and the evidence each way.

export type HypothesisResult = 'supported' | 'contradicted' | 'inconclusive'

export interface HypothesisView {
  proposition: string
  result: HypothesisResult
  resultTitle: string
  details: [string, string][]
  forCount: number
  forItems: string[]
  againstCount: number
  againstItems: string[]
  missing: string | null
  breaks: string | null
}

const TITLE_PREFIX = 'Hypothesis test - '
const DETAIL_LABELS = ['Series', 'Dates', 'Test', 'Overall change']

/** The answer regrouped, or null if the facts are not a hypothesis test's. */
export function hypothesisView(
  facts: { title: string; rows: [string, string][] } | null | undefined,
): HypothesisView | null {
  if (!facts || !facts.title.startsWith(TITLE_PREFIX)) return null
  const one = (label: string) => facts.rows.find(([k]) => k === label)?.[1] ?? null
  const all = (label: string) => facts.rows.filter(([k]) => k === label).map(([, v]) => v)
  const proposition = one('Your hypothesis')
  const resultTitle = one('Result')
  if (proposition == null || resultTitle == null) return null
  const lower = resultTitle.toLowerCase()
  const result: HypothesisResult = lower.startsWith('supported')
    ? 'supported'
    : lower.startsWith('contradicted')
      ? 'contradicted'
      : 'inconclusive'
  const forItems = all('For')
  const againstItems = all('Against')
  return {
    proposition,
    result,
    resultTitle,
    details: facts.rows.filter(([k]) => DETAIL_LABELS.includes(k)),
    forCount: Number(one('Evidence for') ?? forItems.length),
    forItems,
    againstCount: Number(one('Evidence against') ?? againstItems.length),
    againstItems,
    missing: one('No value held'),
    breaks: one('Different definition'),
  }
}

const OUTCOME_LABELS: Record<string, string> = {
  SUPPORTED: 'Supported',
  CONTRADICTED: 'Contradicted',
  INCONCLUSIVE: 'Inconclusive',
}

export interface SavedHypothesisStatus {
  /** What the hypothesis stands at now, or why it cannot be shown. */
  current: string
  result: HypothesisResult | null
  /** Set once a re-test found different evidence: what it was saved as. */
  changedFrom: string | null
}

/** How a saved hypothesis stands now, from the server's own outcomes. */
export function savedHypothesisStatus(h: {
  savedOutcome: string
  currentOutcome: string
  evidenceChangedAt: string | null
}): SavedHypothesisStatus {
  const label = OUTCOME_LABELS[h.currentOutcome]
  if (!label) {
    return { current: 'Not shown: a source behind it does not allow display', result: null, changedFrom: null }
  }
  const saved = OUTCOME_LABELS[h.savedOutcome] ?? null
  return {
    current: label,
    result: h.currentOutcome.toLowerCase() as HypothesisResult,
    changedFrom: h.evidenceChangedAt ? saved : null,
  }
}
