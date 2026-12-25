import { useEffect, useState } from 'react'
import { AlertTriangle, FlaskConical, Trash2 } from 'lucide-react'
import { ApiError, deleteSavedHypothesis, listSavedHypotheses, type SavedHypothesis } from '@/lib/api'
import { savedHypothesisStatus } from '@/lib/hypothesis'
import { cn } from '@/lib/utils'

const TONE = {
  supported: 'border-emerald-500/30 bg-emerald-500/10 text-emerald-600 dark:text-emerald-400',
  contradicted: 'border-rose-500/30 bg-rose-500/10 text-rose-600 dark:text-rose-400',
  inconclusive: 'border-amber-500/30 bg-amber-500/10 text-amber-600 dark:text-amber-400',
} as const

const when = (iso: string) => new Date(iso).toLocaleString()

/** Hypotheses the user saved from the chat (plan item 2.4). Each data
 * refresh re-tests them; one whose evidence changed is flagged with what
 * it was saved as. Outcomes come from the server, never worked out here. */
export default function SavedHypotheses({ onCount }: { onCount?: (n: number) => void }) {
  const [items, setItems] = useState<SavedHypothesis[] | null>(null)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    let live = true
    listSavedHypotheses()
      .then((rows) => {
        if (!live) return
        setItems(rows)
        onCount?.(rows.length)
      })
      .catch((err) => live && setError(err instanceof ApiError ? err.message : "Couldn't load saved hypotheses."))
    return () => {
      live = false
    }
  }, [onCount])

  const remove = async (id: string) => {
    const before = items
    const next = (items ?? []).filter((h) => h.id !== id)
    setItems(next)
    onCount?.(next.length)
    try {
      await deleteSavedHypothesis(id)
    } catch (err) {
      setItems(before)
      onCount?.(before?.length ?? 0)
      setError(err instanceof ApiError ? err.message : "Couldn't remove it. Please try again.")
    }
  }

  if (error) {
    return (
      <div className="flex items-center gap-2 rounded-xl border border-destructive/30 bg-destructive/10 p-3 text-xs text-destructive">
        <AlertTriangle className="h-4 w-4 shrink-0" />
        <span>{error}</span>
      </div>
    )
  }
  if (items === null) return <div className="h-24 animate-pulse rounded-xl bg-secondary/30" />
  if (items.length === 0) {
    return (
      <div className="flex flex-col items-center gap-3 py-14 text-center text-muted-foreground">
        <FlaskConical className="h-8 w-8 text-primary opacity-40" />
        <p className="max-w-sm text-[13.5px] leading-relaxed">
          No saved hypotheses. Test one in the chat - for example "Did UK inflation rise every
          month from August to October 2026?" - and choose Save and monitor. Talvrin re-tests it
          when new data arrives and flags any change here.
        </p>
      </div>
    )
  }

  return (
    <ul className="flex flex-col gap-3" data-testid="saved-hypotheses">
      {items.map((h) => {
        const status = savedHypothesisStatus(h)
        return (
          <li key={h.id} className="rounded-xl border border-border/80 bg-card/70 p-3.5 shadow-xs">
            <div className="flex items-start justify-between gap-3">
              <p className="text-[13px] font-medium leading-relaxed text-foreground">{h.proposition}</p>
              <button
                type="button"
                onClick={() => remove(h.id)}
                title="Stop monitoring and remove"
                className="shrink-0 cursor-pointer rounded-md p-1 text-muted-foreground transition hover:text-destructive"
              >
                <Trash2 className="h-3.5 w-3.5" />
              </button>
            </div>
            <div className="mt-2 flex flex-wrap items-center gap-2 text-[12px]">
              <span
                className={cn(
                  'rounded-full border px-2 py-0.5 font-medium',
                  status.result ? TONE[status.result] : 'border-border text-muted-foreground',
                )}
              >
                {status.current}
              </span>
              {status.changedFrom && (
                <span className="inline-flex items-center gap-1 rounded-full border border-amber-500/30 bg-amber-500/10 px-2 py-0.5 text-amber-600 dark:text-amber-400">
                  <AlertTriangle className="h-3 w-3" />
                  Evidence changed {h.evidenceChangedAt ? when(h.evidenceChangedAt) : ''} - saved as{' '}
                  {status.changedFrom}
                </span>
              )}
            </div>
            <div className="mt-2 text-[11.5px] text-muted-foreground">
              {h.seriesLabel ? `${h.seriesLabel} · ` : ''}
              {h.start} to {h.end} · saved {when(h.createdAt)}
              {h.lastCheckedAt ? ` · last re-tested ${when(h.lastCheckedAt)}` : ' · not re-tested yet'}
            </div>
          </li>
        )
      })}
    </ul>
  )
}
