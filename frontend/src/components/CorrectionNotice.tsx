import { AlertTriangle, RotateCcw } from 'lucide-react'
import type { CorrectionNotice as Notice } from '@/lib/api'

const STATUS_TEXT: Record<Notice['recalculations'][number]['status'], string> = {
  RECALCULATED: 'recalculated',
  UNCHANGED: 'recalculated, no change',
  PENDING: 'waiting to be recalculated',
  NEEDS_REVIEW: 'not recalculated automatically; needs review',
  REVIEWED: 'reviewed; the original calculation was kept',
}

/** The sentence a reader sees for one notice, kept apart for testing. */
export function correctionSummary(notice: Notice): string {
  const values =
    notice.oldValue !== null && notice.newValue !== null
      ? ` from ${notice.oldValue} to ${notice.newValue}`
      : ''
  return `A ${notice.label} this answer used was corrected${values} on ${new Date(
    notice.correctedAt
  ).toLocaleDateString(undefined, { day: 'numeric', month: 'short', year: 'numeric' })}.`
}

interface CorrectionNoticeProps {
  notice: Notice
  question?: string
  onAsk?: (question: string) => void
  disabled?: boolean
}

/** Plan item 2.3: shown above a saved answer a material correction
 * reached. The answer below stays exactly as it was given; asking again
 * gives a new answer on the corrected figures. */
export default function CorrectionNotice({
  notice,
  question,
  onAsk,
  disabled = false,
}: CorrectionNoticeProps) {
  return (
    <div
      role="note"
      aria-label="Correction notice"
      className="mb-2.5 rounded-xl border border-amber-500/35 bg-amber-500/10 px-3 py-2.5 text-[12.5px] leading-relaxed"
    >
      <div className="flex items-start gap-2">
        <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-amber-500" />
        <div className="min-w-0 flex-1">
          <div>
            {correctionSummary(notice)} This answer is shown as it was given.
          </div>
          {notice.explanation && (
            <div className="mt-1 text-muted-foreground">{notice.explanation}</div>
          )}
          {notice.recalculations.length > 0 && (
            <ul className="mt-1 text-muted-foreground">
              {notice.recalculations.map((r) => (
                <li key={`${r.label}-${r.status}`}>
                  The {r.label}: {STATUS_TEXT[r.status]}.
                </li>
              ))}
            </ul>
          )}
          {question && onAsk && (
            <button
              type="button"
              disabled={disabled}
              onClick={() => onAsk(question)}
              className="mt-2 inline-flex items-center gap-1 rounded-md border border-border/60 bg-background/60 px-2 py-0.5 text-[11.5px] font-medium hover:bg-secondary disabled:opacity-50"
            >
              <RotateCcw className="h-3 w-3" />
              Ask again with corrected data
            </button>
          )}
        </div>
      </div>
    </div>
  )
}
