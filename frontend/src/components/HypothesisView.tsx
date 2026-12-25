import { useState } from 'react'
import { Bookmark, BookmarkCheck, CheckCircle2, CircleHelp, XCircle } from 'lucide-react'
import { ApiError, saveHypothesis } from '@/lib/api'
import type { HypothesisView as View } from '@/lib/hypothesis'

const BADGE = {
  supported: { Icon: CheckCircle2, cls: 'border-emerald-500/30 bg-emerald-500/10 text-emerald-600 dark:text-emerald-400' },
  contradicted: { Icon: XCircle, cls: 'border-rose-500/30 bg-rose-500/10 text-rose-600 dark:text-rose-400' },
  inconclusive: { Icon: CircleHelp, cls: 'border-amber-500/30 bg-amber-500/10 text-amber-600 dark:text-amber-400' },
} as const

function EvidenceColumn({ heading, count, items }: { heading: string; count: number; items: string[] }) {
  return (
    <div className="min-w-0 flex-1 rounded-lg border border-border/60 bg-background/40 p-2.5">
      <div className="mb-1.5 text-[11px] font-medium uppercase tracking-wide text-muted-foreground">
        {heading} ({count})
      </div>
      {items.length === 0 ? (
        <div className="text-[12px] text-muted-foreground">None</div>
      ) : (
        <ul className="space-y-1 text-[12px] leading-snug tabular-nums">
          {items.map((item, i) => (
            <li key={i} className="break-words">{item}</li>
          ))}
        </ul>
      )}
    </div>
  )
}

/** A hypothesis-test answer (plan item 2.4): the result, what was tested,
 * and the evidence for and against side by side. Every value shown is a row
 * of the answer's own facts table. */
export default function HypothesisView({ view, messageId }: { view: View; messageId?: string }) {
  const { Icon, cls } = BADGE[view.result]
  const [saving, setSaving] = useState<'idle' | 'saving' | 'saved'>('idle')
  const [saveError, setSaveError] = useState<string | null>(null)

  // Saved only on this explicit request; re-tested on every data refresh
  // and listed under Monitoring > Saved hypotheses (plan item 2.4).
  const save = async () => {
    if (!messageId || saving !== 'idle') return
    setSaving('saving')
    setSaveError(null)
    try {
      await saveHypothesis(messageId)
      setSaving('saved')
    } catch (err) {
      setSaving('idle')
      setSaveError(err instanceof ApiError ? err.message : "Couldn't save it. Please try again.")
    }
  }

  return (
    <div className="mt-3.5 rounded-xl border border-border/60 bg-secondary/20 p-3.5" data-testid="hypothesis-view">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className={`inline-flex items-center gap-1.5 rounded-full border px-2.5 py-1 text-[12px] font-medium ${cls}`}>
          <Icon className="h-3.5 w-3.5" />
          {view.resultTitle}
        </div>
        {messageId && (
          <button
            type="button"
            onClick={save}
            disabled={saving !== 'idle'}
            title="Keep this hypothesis; Talvrin re-tests it when new data arrives and flags any change"
            className="inline-flex cursor-pointer items-center gap-1.5 rounded-lg border border-border/70 px-2.5 py-1 text-[12px] text-muted-foreground transition hover:text-foreground disabled:cursor-default disabled:opacity-80"
          >
            {saving === 'saved' ? <BookmarkCheck className="h-3.5 w-3.5 text-primary" /> : <Bookmark className="h-3.5 w-3.5" />}
            {saving === 'saved' ? 'Saved - re-tested as data changes' : saving === 'saving' ? 'Saving...' : 'Save and monitor'}
          </button>
        )}
      </div>
      {saveError && <div className="mt-2 text-[12px] text-destructive">{saveError}</div>}
      <p className="mt-2.5 text-[13px] font-medium leading-relaxed">{view.proposition}</p>
      <dl className="mt-2.5 grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 text-[12px]">
        {view.details.map(([label, value]) => (
          <div key={label} className="contents">
            <dt className="text-muted-foreground">{label}</dt>
            <dd className="tabular-nums">{value}</dd>
          </div>
        ))}
      </dl>
      <div className="mt-3 flex flex-col gap-2 sm:flex-row">
        <EvidenceColumn heading="Evidence for" count={view.forCount} items={view.forItems} />
        <EvidenceColumn heading="Evidence against" count={view.againstCount} items={view.againstItems} />
      </div>
      {(view.missing || view.breaks) && (
        <div className="mt-2.5 space-y-1 text-[12px] text-muted-foreground">
          {view.missing && <div>No value held for: {view.missing}</div>}
          {view.breaks && <div>Different definition on: {view.breaks}</div>}
        </div>
      )}
    </div>
  )
}
