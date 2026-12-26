import { useState } from 'react'
import { FlaskConical } from 'lucide-react'
import {
  scenarioQuestion,
  scenarioValueProblem,
  type ScenarioMove,
  type ScenarioTarget,
} from '@/lib/scenario'

interface ScenarioEditorProps {
  target: ScenarioTarget
  onAsk: (question: string) => void
  disabled?: boolean
}

/** Under a yield-scenario answer: change the shock and ask again about the
 * same bond (plan item 2.2). Sends an ordinary chat question, so the new
 * scenario is calculated, checked and stored exactly like a typed one. */
export default function ScenarioEditor({ target, onAsk, disabled = false }: ScenarioEditorProps) {
  const [move, setMove] = useState<ScenarioMove>('rise')
  const [value, setValue] = useState('')
  const [touched, setTouched] = useState(false)
  const problem = scenarioValueProblem(move, value)

  const submit = (event: React.FormEvent) => {
    event.preventDefault()
    setTouched(true)
    if (problem || disabled) return
    onAsk(scenarioQuestion(target, move, value))
    setValue('')
    setTouched(false)
  }

  return (
    <form
      onSubmit={submit}
      aria-label="Try another scenario"
      className="mt-3 rounded-xl border border-border/70 bg-card/60 px-3 py-2.5"
    >
      <div className="mb-2 flex items-center gap-1.5 text-[12px] font-semibold text-muted-foreground">
        <FlaskConical className="h-3.5 w-3.5 text-primary" />
        Try another scenario for {target.identifier}
      </div>
      <div className="flex flex-wrap items-center gap-2 text-[12.5px]">
        <label className="sr-only" htmlFor={`scenario-move-${target.identifier}`}>
          Change
        </label>
        <select
          id={`scenario-move-${target.identifier}`}
          value={move}
          onChange={(e) => setMove(e.target.value as ScenarioMove)}
          className="rounded-md border border-border bg-background px-2 py-1"
        >
          <option value="rise">Yield rises by</option>
          <option value="fall">Yield falls by</option>
          <option value="set">Yield is set to</option>
        </select>
        <label className="sr-only" htmlFor={`scenario-value-${target.identifier}`}>
          {move === 'set' ? 'Yield in percent' : 'Change in basis points'}
        </label>
        <input
          id={`scenario-value-${target.identifier}`}
          inputMode="decimal"
          value={value}
          onChange={(e) => setValue(e.target.value)}
          placeholder={move === 'set' ? '4.5' : '50'}
          className="w-20 rounded-md border border-border bg-background px-2 py-1"
          aria-invalid={touched && problem !== null}
          aria-describedby={`scenario-help-${target.identifier}`}
        />
        <span className="text-muted-foreground">{move === 'set' ? '%' : 'bp'}</span>
        <button
          type="submit"
          disabled={disabled}
          className="rounded-md border border-primary/40 bg-primary/15 px-2.5 py-1 font-medium text-primary transition hover:bg-primary/25 disabled:opacity-50"
        >
          Run
        </button>
      </div>
      <p
        id={`scenario-help-${target.identifier}`}
        role={touched && problem ? 'alert' : undefined}
        className="mt-1.5 text-[11.5px] text-muted-foreground"
      >
        {touched && problem
          ? problem
          : 'A conditional calculation, not a forecast. The answer before it stays as it is.'}
      </p>
    </form>
  )
}
