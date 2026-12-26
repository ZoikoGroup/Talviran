import { describe, expect, it } from 'vitest'
import { ApiError, type ResearchRun, type ResearchRunEvent, type ResearchRunState } from './api'
import { acceptEvents, followResearchRun, isNewerSnapshot, isTransient, writtenMessageIds } from './runFollow'

const ev = (seq: number, kind = 'STEP_STARTED', detail: Record<string, unknown> | null = null): ResearchRunEvent => ({ seq, kind, detail })
const run = (lastEventSeq: number, state: ResearchRunState = 'RUNNING', messageIds: (string | null)[] | null = null): ResearchRun => ({
  runId: 'r1', conversationId: 'c1', state, reasonCode: null, steps: [], lastEventSeq, messageIds,
})

describe('acceptEvents', () => {
  it('keeps new events in order and drops ones already seen', () => {
    const out = acceptEvents(2, [ev(4), ev(2), ev(3), ev(3)])
    expect(out.fresh.map((e) => e.seq)).toEqual([3, 4])
    expect(out).toMatchObject({ lastSeq: 4, gap: false })
  })
  it('flags a hole in the numbering', () => {
    expect(acceptEvents(2, [ev(3), ev(5)]).gap).toBe(true)
    expect(acceptEvents(2, [ev(4)]).gap).toBe(true)
  })
  it('treats a page of only old events as nothing new', () => {
    expect(acceptEvents(5, [ev(4), ev(5)])).toEqual({ fresh: [], lastSeq: 5, gap: false })
  })
})

describe('isNewerSnapshot', () => {
  it('never lets an older snapshot replace the one shown', () => {
    expect(isNewerSnapshot(run(7), run(5))).toBe(false)
    expect(isNewerSnapshot(run(7), run(7))).toBe(true)
    expect(isNewerSnapshot(null, run(1))).toBe(true)
  })
})

describe('isTransient', () => {
  it('retries a dropped network or a busy server, not a sign-out', () => {
    expect(isTransient(new TypeError('Failed to fetch'))).toBe(true)
    expect(isTransient(new ApiError('DATA_UNAVAILABLE', 'x', 503))).toBe(true)
    expect(isTransient(new ApiError('UNAUTHENTICATED', 'x', 401))).toBe(false)
    expect(isTransient(new ApiError('NOT_FOUND', 'x', 404))).toBe(false)
  })
})

describe('writtenMessageIds', () => {
  it('takes the ids from the result', () => {
    expect(writtenMessageIds(run(9, 'PUBLISHED', ['m1', 'm2']), [])).toEqual(['m1', 'm2'])
  })
  it('takes a failed run\'s ids from its finish event', () => {
    expect(writtenMessageIds(run(9, 'FAILED'), [ev(9, 'RUN_FAILED', { message_ids: ['m1'] })])).toEqual(['m1'])
  })
  it('names nothing when any id is missing, rather than guessing', () => {
    expect(writtenMessageIds(run(9, 'PARTIAL', ['m1', null]), [])).toBeNull()
    expect(writtenMessageIds(run(9, 'FAILED'), [])).toBeNull()
  })
})

describe('followResearchRun', () => {
  const clock = () => {
    let t = 0
    return { now: () => t, sleep: async (ms: number) => { t += ms } }
  }

  it('rides out a dropped connection and recovers missed events from a snapshot', async () => {
    const c = clock()
    const snapshots = [run(1), run(6), run(8, 'PUBLISHED', ['m1'])]
    const pages = [
      () => ({ state: 'RUNNING' as const, lastEventSeq: 1, events: [ev(1)] }),
      () => { throw new TypeError('Failed to fetch') },
      () => { throw new TypeError('Failed to fetch') },
      // Back online: events 2-5 were missed; only 6 arrives - a gap.
      () => ({ state: 'RUNNING' as const, lastEventSeq: 6, events: [ev(6)] }),
      // A duplicate of 6 and the finish.
      () => ({ state: 'PUBLISHED' as const, lastEventSeq: 8, events: [ev(6), ev(7), ev(8, 'RUN_PUBLISHED')] }),
    ]
    const connection: string[] = []
    const shown: number[] = []
    let snaps = 0
    const final = await followResearchRun(
      'r1',
      { fetchEvents: async () => pages.shift()!(), fetchRun: async () => snapshots[snaps++], ...c },
      { onUpdate: (r) => shown.push(r.lastEventSeq), onConnection: (s) => connection.push(s) }
    )
    expect(final?.state).toBe('PUBLISHED')
    expect(shown).toEqual([1, 6, 8])
    expect(connection).toEqual(['reconnecting', 'connected'])
  })

  it('does not show a late, older snapshot', async () => {
    const c = clock()
    const snapshots = [run(5), run(3), run(9, 'PUBLISHED', ['m1'])]
    let snaps = 0
    let seq = 4
    const shown: number[] = []
    await followResearchRun(
      'r1',
      {
        fetchEvents: async () => ({ state: 'RUNNING', lastEventSeq: ++seq, events: [ev(seq)] }),
        fetchRun: async () => snapshots[snaps++],
        ...c,
      },
      { onUpdate: (r) => shown.push(r.lastEventSeq) }
    )
    expect(shown).toEqual([5, 9])
  })

  it('stops at a final error such as being signed out', async () => {
    const c = clock()
    await expect(
      followResearchRun(
        'r1',
        { fetchEvents: async () => { throw new ApiError('UNAUTHENTICATED', 'x', 401) }, fetchRun: async () => run(1), ...c },
        { onUpdate: () => {} }
      )
    ).rejects.toThrow()
  })

  it('hands over to the chat when the run outlives the watch window', async () => {
    const c = clock()
    const out = await followResearchRun(
      'r1',
      { fetchEvents: async () => { throw new TypeError('offline') }, fetchRun: async () => run(1), ...c },
      { onUpdate: () => {}, watchMs: 30_000 }
    )
    expect(out).toBeNull()
  })
})
