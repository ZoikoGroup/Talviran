import { Check, CircleDashed, Loader2, MinusCircle, X } from 'lucide-react'
import { RESEARCH_RUN_ANSWER_OPERATORS, type ResearchRun, type ResearchRunStep } from '@/lib/api'

/** What a step's state means to the reader. A step waiting on another, or
 * on a free slot, is just "Waiting"; a skipped one names why. */
export function stepLabel(step: ResearchRunStep): string {
  switch (step.state) {
    case 'PENDING':
    case 'READY':
      return step.attempts > 0 ? 'Retrying' : 'Waiting'
    case 'LEASED':
      return step.attempts > 1 ? `Working (try ${step.attempts})` : 'Working'
    case 'SUCCEEDED':
      return 'Done'
    case 'FAILED':
      return 'Failed'
    case 'BLOCKED':
      return step.reasonCode === 'BUDGET_EXCEEDED' ? 'Skipped: budget used up' : 'Skipped'
    case 'CANCELED':
      return step.reasonCode === 'DEADLINE_EXCEEDED' ? 'Stopped: time limit' : 'Stopped'
  }
}

function StepIcon({ step }: { step: ResearchRunStep }) {
  const cls = 'h-3.5 w-3.5 shrink-0'
  if (step.state === 'LEASED') return <Loader2 className={`${cls} animate-spin text-primary`} />
  if (step.state === 'SUCCEEDED') return <Check className={`${cls} text-emerald-600`} />
  if (step.state === 'FAILED') return <X className={`${cls} text-destructive`} />
  if (step.state === 'BLOCKED' || step.state === 'CANCELED')
    return <MinusCircle className={`${cls} text-muted-foreground`} />
  return <CircleDashed className={`${cls} text-muted-foreground/70`} />
}

/** Live progress of a research run: one line per part of the question, then
 * the final source-and-citation check. Shown in place of the typing dots
 * while the run works; the answers themselves arrive as chat messages. */
export default function RunProgress({ run }: { run: ResearchRun }) {
  const parts = run.steps.filter((s) => RESEARCH_RUN_ANSWER_OPERATORS.has(s.operator))
  const lookups = run.steps.filter((s) => s.operator === 'resolve_instrument')
  const checks = run.steps.filter((s) => s.operator === 'validate_publication')
  const done = parts.filter((s) => s.state === 'SUCCEEDED').length
  if (run.steps.length === 0) {
    // Received, not yet planned: the worker is choosing the steps.
    return (
      <div className="w-full max-w-xl text-[12.5px] text-muted-foreground" aria-live="polite">
        Planning the steps…
      </div>
    )
  }
  return (
    <div className="w-full max-w-xl" aria-live="polite">
      <div className="mb-2 text-[12.5px] text-muted-foreground">
        Researching {parts.length} part{parts.length === 1 ? '' : 's'} — {done} of {parts.length}{' '}
        done
      </div>
      <ol className="space-y-1.5 rounded-xl border border-border/70 bg-card/60 px-3 py-2.5">
        {lookups.map((step) => (
          <li key={step.key} className="flex items-start gap-2 text-[12.5px]">
            <span className="pt-0.5">
              <StepIcon step={step} />
            </span>
            <span className="flex-1 text-muted-foreground">Finding the instrument</span>
            <span className="shrink-0 text-[11.5px] text-muted-foreground">{stepLabel(step)}</span>
          </li>
        ))}
        {parts.map((step, i) => (
          <li key={step.key} className="flex items-start gap-2 text-[12.5px]">
            <span className="pt-0.5">
              <StepIcon step={step} />
            </span>
            <span className="min-w-0 flex-1">
              <span className="text-muted-foreground">Part {i + 1}: </span>
              <span className="break-words">{step.question}</span>
            </span>
            <span className="shrink-0 text-[11.5px] text-muted-foreground">{stepLabel(step)}</span>
          </li>
        ))}
        {checks.map((step) => (
          <li
            key={step.key}
            className="flex items-start gap-2 border-t border-border/50 pt-1.5 text-[12.5px]"
          >
            <span className="pt-0.5">
              <StepIcon step={step} />
            </span>
            <span className="flex-1 text-muted-foreground">Checking sources and citations</span>
            <span className="shrink-0 text-[11.5px] text-muted-foreground">{stepLabel(step)}</span>
          </li>
        ))}
      </ol>
    </div>
  )
}
