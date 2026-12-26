/**
 * Following a research run across a dropped connection (V20, TAL-GAP-002
 * §4: "Reconnection uses monotonic event sequence numbers per run. The
 * client drops duplicates, detects sequence gaps and fetches an authorized
 * snapshot.").
 *
 * The progress panel only ever shows an authorized snapshot of the run
 * (GET /research/runs/{id}); the numbered events say when there is
 * something new to fetch. An event already seen is dropped, a hole in the
 * numbering is recovered from a fresh snapshot rather than guessed at, and
 * a snapshot older than the one shown (a late response) never replaces it.
 */
import {
  ApiError,
  RESEARCH_RUN_TERMINAL,
  type ResearchRun,
  type ResearchRunEvent,
  type ResearchRunEventPage,
} from './api'

/** The events after `lastSeq`, without duplicates, in order; `gap` when
 * the numbering skips (some events were missed) so the caller recovers
 * from a snapshot. */
export function acceptEvents(
  lastSeq: number,
  events: ResearchRunEvent[]
): { fresh: ResearchRunEvent[]; lastSeq: number; gap: boolean } {
  const seen = new Set<number>()
  const fresh = events
    .filter((e) => e.seq > lastSeq && !seen.has(e.seq) && (seen.add(e.seq), true))
    .sort((a, b) => a.seq - b.seq)
  const gap = fresh.some((e, i) => e.seq !== lastSeq + 1 + i)
  return { fresh, lastSeq: fresh.length ? fresh[fresh.length - 1].seq : lastSeq, gap }
}

/** Whether `next` may replace the snapshot shown: never an older one. */
export function isNewerSnapshot(current: ResearchRun | null, next: ResearchRun): boolean {
  return current === null || next.lastEventSeq >= current.lastEventSeq
}

/** A failure worth retrying: the network dropped, or the server was
 * briefly unavailable. Anything else (signed out, not found) is final. */
export function isTransient(err: unknown): boolean {
  if (err instanceof ApiError) return err.status === 0 || err.status === 429 || err.status >= 500
  return err instanceof TypeError // fetch's own "network error"
}

/** The chat messages a finished run wrote, one per part in order: from its
 * result, or for a run with none (FAILED) from its finish event. Null if
 * they cannot be named exactly. */
export function writtenMessageIds(run: ResearchRun, events: ResearchRunEvent[]): string[] | null {
  let ids: unknown = run.messageIds
  if (ids === null) {
    const finished = events.filter((e) => e.kind === `RUN_${run.state}`).pop()
    ids = finished?.detail?.message_ids ?? null
  }
  if (!Array.isArray(ids) || ids.length === 0) return null
  return ids.every((id) => typeof id === 'string' && id.length > 0) ? (ids as string[]) : null
}

export type ConnectionState = 'connected' | 'reconnecting'

export interface FollowDeps {
  fetchRun: (runId: string) => Promise<ResearchRun>
  fetchEvents: (runId: string, after: number) => Promise<ResearchRunEventPage>
  sleep?: (ms: number) => Promise<void>
  now?: () => number
}

export interface FollowOptions {
  onUpdate: (run: ResearchRun) => void
  onConnection?: (state: ConnectionState) => void
  intervalMs?: number
  /** How long to watch before handing over to the chat (the run keeps going). */
  watchMs?: number
}

const defaultSleep = (ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms))

/** Follows a run to its end and returns its final authorized snapshot, or
 * null if it outlives the watch window (it keeps running server-side and
 * its answers appear in the chat when it ends). */
export async function followResearchRun(
  runId: string,
  deps: FollowDeps,
  { onUpdate, onConnection, intervalMs = 1200, watchMs = 240_000 }: FollowOptions
): Promise<ResearchRun | null> {
  const sleep = deps.sleep ?? defaultSleep
  const now = deps.now ?? Date.now
  const until = now() + watchMs
  let shown: ResearchRun | null = null
  let lastSeq = 0
  let failures = 0
  while (now() < until) {
    try {
      const page = await deps.fetchEvents(runId, lastSeq)
      const accepted = acceptEvents(lastSeq, page.events)
      if (shown === null || accepted.fresh.length > 0 || accepted.gap || page.lastEventSeq > lastSeq) {
        const run = await deps.fetchRun(runId)
        if (isNewerSnapshot(shown, run)) {
          shown = run
          onUpdate(run)
        }
        // The snapshot covers everything up to its own number, gap or not.
        lastSeq = Math.max(accepted.lastSeq, shown?.lastEventSeq ?? 0)
      }
      if (failures > 0) {
        failures = 0
        onConnection?.('connected')
      }
      if (shown && RESEARCH_RUN_TERMINAL.has(shown.state)) return shown
    } catch (err) {
      if (!isTransient(err)) throw err
      if (failures === 0) onConnection?.('reconnecting')
      failures += 1
    }
    // Back off while disconnected, up to 10 s between tries.
    await sleep(failures > 0 ? Math.min(intervalMs * 2 ** Math.min(failures, 3), 10_000) : intervalMs)
  }
  return null
}
