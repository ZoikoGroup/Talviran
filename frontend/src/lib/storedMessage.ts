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
