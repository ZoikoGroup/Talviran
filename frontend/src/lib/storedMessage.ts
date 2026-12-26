import type { Citation, FactTable } from '@/data/mockReply'

const METADATA_PATTERN = /<!--METADATA\n([\s\S]*?)\n-->/
const CONTEXT_PREFIX = /^\[Context: Tagged Asset [^\]]*\]\.?\s*(?:Query:\s*)?/i

interface Source {
  label: string
}

/** A stored message's prose, and the source labels from its trailing
 * METADATA comment (the same block Message.tsx reads). */
export function splitStored(content: string): { text: string; sources: string[] } {
  let text = content.replace(CONTEXT_PREFIX, '')
  let sources: string[] = []
  const match = text.match(METADATA_PATTERN)
  if (match) {
    try {
      const meta = JSON.parse(match[1]) as { citations?: Source[] }
      sources = (meta.citations ?? []).map((c) => c.label).filter(Boolean)
    } catch {
      // A malformed block is dropped, never shown as raw JSON.
    }
    text = text.replace(METADATA_PATTERN, '')
  }
  return { text: text.trim(), sources }
}

/** A stored assistant answer split into what Message.tsx renders: the prose,
 * and the facts table, citations and note from its METADATA comment. All
 * four come from the one stored message, so an export built from them
 * cannot mix one answer's table with another's sources. */
export function parseStoredAnswer(content: string): {
  findings: string
  facts: FactTable | null
  citations: Citation[]
  note: string | null
} {
  let findings = content.replace(CONTEXT_PREFIX, '')
  let facts: FactTable | null = null
  let citations: Citation[] = []
  let note: string | null = null
  const match = findings.match(METADATA_PATTERN)
  if (match) {
    try {
      const meta = JSON.parse(match[1]) as { facts?: FactTable; citations?: Citation[]; note?: unknown }
      facts = meta.facts ?? null
      citations = meta.citations ?? []
      note = typeof meta.note === 'string' ? meta.note : null
    } catch {
      // A malformed block is dropped, never printed as raw JSON.
    }
    findings = findings.replace(METADATA_PATTERN, '')
  }
  return { findings: findings.trim(), facts, citations, note }
}
