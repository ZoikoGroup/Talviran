/**
 * The parts of a question, split the way the backend's research-run planner
 * splits it (backend/app/modules/research/runs/planner.py::split_question):
 * at a question mark, a semicolon, a new line or a list item, never at
 * "and". The chat uses this only to decide whether a message becomes a
 * research run (more than one part) or an ordinary answer. The server does
 * its own split, so a difference here changes which path answers, never
 * what the run contains. Keep the two in step: questionParts.test.ts uses
 * the same cases as tests/unit/test_research_run_plan.py.
 */
const BOUNDARY = /\?+|;|\r?\n/g
const LIST_MARKER = /^\s*(?:\(?\d{1,2}[.)]|[-*•])\s+/
const MIN_PART_LENGTH = 3

export function questionParts(question: string): string[] {
  const parts: string[] = []
  const seen = new Set<string>()
  let pos = 0
  for (const match of question.matchAll(BOUNDARY)) {
    const end = (match.index ?? 0) + match[0].length
    addPart(question.slice(pos, end), parts, seen)
    pos = end
  }
  addPart(question.slice(pos), parts, seen)
  return parts
}

function addPart(chunk: string, parts: string[], seen: Set<string>): void {
  let text = chunk.replace(LIST_MARKER, '').trim().replace(/;+$/, '').trim()
  if (text.endsWith('?')) text = text.replace(/\?+$/, '').trim() + '?'
  if (text.replace(/\?+$/, '').length < MIN_PART_LENGTH) return
  const key = text.toLowerCase().split(/\s+/).join(' ')
  if (seen.has(key)) return
  seen.add(key)
  parts.push(text)
}

/** True when the question has more than one part to research. */
export const isMultiPartQuestion = (question: string): boolean =>
  questionParts(question).length > 1
