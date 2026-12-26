import { useEffect, useState, lazy, Suspense } from 'react'
import {
  ShieldCheck,
  Link2,
  FileText,
  BookOpen,
  ChevronDown,
  Info,
  Loader2,
  ExternalLink,
  Tag,
} from 'lucide-react'
import { cn } from '@/lib/utils'
import { ApiError, getExportPermission, getResearchEvidence, saveResearch, type EvidenceItem } from '@/lib/api'
import { buildDossierHtml, sha256Hex } from '@/lib/dossier'
import { scenarioTarget } from '@/lib/scenario'
import ScenarioEditor from './ScenarioEditor'
import HypothesisView from './HypothesisView'
import { hypothesisView } from '@/lib/hypothesis'
import CorrectionNotice from './CorrectionNotice'
import {
  Copy,
  Check,
  FileDown,
  Bookmark,
  BookmarkCheck,
} from 'lucide-react'
import { useEntitlement } from '@/context/EntitlementContext'
import { toast } from 'sonner'
import brandIcon from '@/assets/brand/talvrin-icon.svg'

import type {
  ChatMessage,
  Citation,
  Freshness,
} from '@/data/mockReply'

const Facts = lazy(() => import('./Facts'))

const CITE_ICON = { doc: FileText, book: BookOpen, link: Link2 } as const

const PILL_STYLE: Record<Freshness, string> = {
  CURRENT: 'bg-fresh/15 text-fresh',
  DELAYED: 'bg-delayed/15 text-delayed',
  STALE: 'bg-stale/15 text-stale',
  UNAVAILABLE: 'bg-unavailable/15 text-unavailable',
  SOURCE: 'bg-secondary text-muted-foreground',
}

/** Render headings (###, ##, #), bullets, and **bold** spans without breaking into raw markdown. */
function InlineFormatted({ text }: { text: string }) {
  return (
    <>
      {text.split(/(\*\*[^*]+\*\*)/g).map((p, i) =>
        p.startsWith('**') && p.endsWith('**') ? (
          <strong key={i} className="font-semibold text-foreground">
            {p.slice(2, -2)}
          </strong>
        ) : (
          <span key={i}>{p}</span>
        )
      )}
    </>
  )
}

export function RichText({ children }: { children: string }) {
  const lines = children.split('\n')

  return (
    <div className="space-y-2">
      {lines.map((line, idx) => {
        const trimmed = line.trim()
        if (!trimmed) {
          return <div key={idx} className="h-1.5" />
        }

        // Headings: ### H3, ## H2, # H1
        const h3Match = line.match(/^###\s+(.*)$/)
        if (h3Match) {
          return (
            <h3 key={idx} className="pt-1.5 pb-1 text-[15px] font-bold tracking-tight text-foreground/95">
              <InlineFormatted text={h3Match[1]} />
            </h3>
          )
        }

        const h2Match = line.match(/^##\s+(.*)$/)
        if (h2Match) {
          return (
            <h2 key={idx} className="pt-2 pb-1 text-[16px] font-bold tracking-tight text-foreground">
              <InlineFormatted text={h2Match[1]} />
            </h2>
          )
        }

        const h1Match = line.match(/^#\s+(.*)$/)
        if (h1Match) {
          return (
            <h1 key={idx} className="pt-2.5 pb-1 text-[17px] font-extrabold tracking-tight text-foreground">
              <InlineFormatted text={h1Match[1]} />
            </h1>
          )
        }

        // Unordered lists: • or - or *
        const bulletMatch = line.match(/^([•\-\*]|\d+\.)\s+(.*)$/)
        if (bulletMatch) {
          return (
            <div key={idx} className="flex items-start gap-2 pl-1 leading-relaxed">
              <span className="select-none text-muted-foreground/80">•</span>
              <div className="flex-1">
                <InlineFormatted text={bulletMatch[2]} />
              </div>
            </div>
          )
        }

        return (
          <p key={idx} className="leading-relaxed">
            <InlineFormatted text={line} />
          </p>
        )
      })}
    </div>
  )
}



/** The resolved fact/calculation behind a citation - fetched on demand from
 * GET /research/{id}/evidence, not embedded in the reply itself (that
 * endpoint didn't exist when the citation list was first built). Only
 * fetched once, the first time the panel opens, for a message that came
 * from the real backend (mock replies have no messageId to fetch with). */
function RawEvidence({ messageId }: { messageId: string }) {
  const [state, setState] = useState<
    { status: 'loading' } | { status: 'error' } | { status: 'ready'; items: EvidenceItem[] }
  >({ status: 'loading' })

  useEffect(() => {
    let cancelled = false
    getResearchEvidence(messageId)
      .then((detail) => {
        if (!cancelled) setState({ status: 'ready', items: detail.items })
      })
      .catch((err: unknown) => {
        // A message with no evidence bundle at all (e.g. an advice-redirect
        // reply) never renders this component in the first place - Evidence
        // only mounts once citations.length > 0 - so any failure here is a
        // genuine fetch problem, not the normal "nothing to show" case.
        if (!cancelled) {
          console.error('Failed to load evidence detail', err)
          setState({ status: 'error' })
        }
      })
    return () => {
      cancelled = true
    }
  }, [messageId])

  if (state.status === 'loading') {
    return (
      <div className="flex items-center gap-2 border-t border-border px-3.5 py-2.5 text-[12px] text-muted-foreground">
        <Loader2 className="h-3 w-3 animate-spin" />
        Loading resolved evidence…
      </div>
    )
  }

  if (state.status === 'error' || state.items.length === 0) {
    return null
  }

  return (
    <div className="border-t border-border bg-secondary/30 px-3.5 py-2.5">
      <div className="mb-1.5 text-[10.5px] font-semibold uppercase tracking-wider text-muted-foreground/70">
        Resolved values
      </div>
      <div className="flex flex-col gap-2">
        {state.items.map((item, i) => (
          <div key={i} className="flex flex-col gap-0.5 text-[12px]">
            <div className="flex flex-wrap items-baseline gap-x-2">
              <span className="font-mono text-muted-foreground">{item.metricId ?? item.kind}</span>
              {item.basis === 'MODEL_IMPLIED' && (
                <span className="rounded bg-secondary px-1 py-0.5 text-[9.5px] font-bold uppercase tracking-wider text-muted-foreground">
                  estimate
                </span>
              )}
              {item.source && <span className="text-muted-foreground/60">{item.source}</span>}
            </div>
            {(item.effectiveTime || item.asOf) && (
              <div className="flex flex-wrap items-baseline gap-x-2 text-muted-foreground/60">
                {item.effectiveTime && <span>market-effective {item.effectiveTime}</span>}
                {item.asOf && <span>known to Talvrin {item.asOf}</span>}
              </div>
            )}
            {item.permittedUse && (
              <div className="text-muted-foreground/50">{item.permittedUse}</div>
            )}
            {item.sourceConflict && (
              <div
                role="status"
                className="mt-0.5 rounded border border-amber-500/40 bg-amber-500/10 px-2 py-1 text-amber-700 dark:text-amber-300"
              >
                {item.sourceConflict}
              </div>
            )}
          </div>
        ))}
      </div>
    </div>
  )
}

function Evidence({
  citations,
  messageId,
}: {
  citations: Citation[]
  messageId?: string
}) {
  const [open, setOpen] = useState(false)

  return (
    <div className="mt-3.5 animate-rise overflow-hidden rounded-xl border border-border bg-card shadow-sm transition-all hover:shadow-md">
      <button
        onClick={() => setOpen((o) => !o)}
        aria-expanded={open}
        className="flex w-full items-center gap-2 px-3.5 py-2.5 text-[11.5px] font-semibold text-muted-foreground transition-all duration-200 hover:bg-secondary/80 hover:text-foreground active:scale-[0.99]"
      >
        <ShieldCheck className="h-3.5 w-3.5" />
        Evidence
        <span className="ml-auto flex items-center gap-1.5 text-[11px] font-medium text-muted-foreground/70">
          {citations.length} source{citations.length === 1 ? '' : 's'}
          <ChevronDown
            className={cn('h-3.5 w-3.5 transition-transform', open && 'rotate-180')}
          />
        </span>
      </button>

      {open && (
        <div className="border-t border-border">
          {citations.map((c, i) => {
            const Ico = CITE_ICON[c.kind] ?? Link2
            return (
              <div
                key={i}
                className="group flex animate-in fade-in slide-in-from-top-2 items-center gap-2.5 border-b border-border px-3.5 py-2.5 text-[13px] transition-colors hover:bg-secondary/40 last:border-b-0"
                style={{ animationDelay: `${i * 60}ms` }}
              >
                <span className="grid h-6 w-6 shrink-0 place-items-center rounded-md bg-primary/15 text-primary transition-transform group-hover:scale-110">
                  <Ico className="h-3.5 w-3.5" />
                </span>
                <span className="min-w-0 flex-1">
                  {c.url ? (
                    <a href={c.url} target="_blank" rel="noreferrer" className="block truncate font-medium text-indigo-400 transition-colors hover:text-indigo-300 hover:underline">
                      {c.label}
                    </a>
                  ) : (
                    <span className="block truncate font-medium transition-colors group-hover:text-primary">{c.label}</span>
                  )}
                  {c.meta && (
                    <span className="mt-0.5 block text-[11.5px] text-muted-foreground/70 transition-colors group-hover:text-muted-foreground">
                      {c.meta}
                    </span>
                  )}
                </span>
                <span
                  className={cn(
                    'shrink-0 rounded px-1.5 py-0.5 text-[10px] font-bold uppercase tracking-wider transition-all group-hover:brightness-110',
                    PILL_STYLE[c.pill]
                  )}
                >
                  {c.pill}
                </span>
              </div>
            )
          })}
          {messageId && <RawEvidence messageId={messageId} />}
        </div>
      )}
    </div>
  )
}

interface MessageProps extends ChatMessage {
  isLatestAssistant?: boolean
  /** Sends a follow-up question (the scenario editor); none in read-only views. */
  onAsk?: (question: string) => void
  askDisabled?: boolean
  /** Offers "Save" (plan item 2.6); only in the live chat, not read-only views. */
  saveable?: boolean
  /** A saved view's panel (plan item 2.6): the whole answer, or only its
   * facts table or only its evidence. */
  panel?: 'answer' | 'facts' | 'evidence'
}

export default function Message({
  role,
  text,
  model,
  facts,
  citations = [],
  note,
  messageId,
  taggedAsset,
  correction,
  question,
  isLatestAssistant = false,
  onAsk,
  askDisabled = false,
  saveable = false,
  panel = 'answer',
}: MessageProps) {
  const { checkLimit } = useEntitlement()
  const [copied, setCopied] = useState(false)
  const [isExporting, setIsExporting] = useState(false)
  const [saveState, setSaveState] = useState<'idle' | 'saving' | 'saved'>('idle')
  let displayContent = text
  let parsedFacts = facts
  let parsedCitations = citations || []
  let parsedNote = note
  let effectiveTaggedAsset = taggedAsset || null

  // If text contains context header, extract it cleanly
  if (displayContent) {
    const contextMatch = displayContent.match(/^\[Context: Tagged Asset ([^(\]]+)(?:\(([^)]+)\))?[^\]]*\]\.?\s*(?:Query:\s*)?([\s\S]*)$/i)
    if (contextMatch) {
      if (!effectiveTaggedAsset) {
        effectiveTaggedAsset = {
          name: contextMatch[1].trim(),
          symbol: contextMatch[2] ? contextMatch[2].trim() : contextMatch[1].trim(),
        }
      }
      displayContent = contextMatch[3].trim()
    }

    const metaMatch = displayContent.match(/<!--METADATA\n([\s\S]*?)\n-->/)
    if (metaMatch) {
      try {
        const meta = JSON.parse(metaMatch[1])
        if (meta.facts && !parsedFacts) parsedFacts = meta.facts
        if (meta.citations && parsedCitations.length === 0) parsedCitations = meta.citations
        // Persisted since 2026-12-05 (e.g. the backend's staleness
        // warning) so a reloaded chat shows the same note as the live one.
        if (typeof meta.note === 'string' && !parsedNote) parsedNote = meta.note
        displayContent = displayContent.replace(/<!--METADATA\n[\s\S]*?\n-->/, '').trim()
      } catch (e) {
        console.error("Failed to parse metadata", e)
      }
    }
  }

  // ChatGPT-style typing streaming state for newly received assistant messages
  const [typedLength, setTypedLength] = useState(() => (isLatestAssistant ? 0 : displayContent.length))
  const isTyping = isLatestAssistant && typedLength < displayContent.length

  useEffect(() => {
    if (!isLatestAssistant) {
      setTypedLength(displayContent.length)
      return
    }

    if (typedLength < displayContent.length) {
      // Dynamic chunk size and interval: faster on long prose, natural pacing on short answers
      const remaining = displayContent.length - typedLength
      const step = remaining > 180 ? 5 : remaining > 80 ? 3 : 2
      const timer = setTimeout(() => {
        setTypedLength((prev) => Math.min(prev + step, displayContent.length))
      }, 16)
      return () => clearTimeout(timer)
    }
  }, [isLatestAssistant, typedLength, displayContent.length])

  if (role === 'user') {
    return (
      <div className="mb-6 flex flex-col items-end animate-rise">
        {effectiveTaggedAsset && (
          <div className="mb-1.5 flex items-center gap-1.5">
            <span className="inline-flex items-center gap-1.5 rounded-full border border-primary/30 bg-primary/20 px-2.5 py-0.5 text-[11px] font-medium text-primary shadow-xs">
              <Tag className="h-3 w-3" />
              <span>{effectiveTaggedAsset.name}</span>
              <span className="font-mono text-[10px] opacity-80">({effectiveTaggedAsset.symbol})</span>
            </span>
          </div>
        )}
        <div className="max-w-[78%] whitespace-pre-wrap break-words rounded-2xl rounded-br-sm border border-border bg-secondary px-4 py-2.5 text-[14.75px] leading-relaxed">
          {displayContent}
        </div>
      </div>
    )
  }

  const visibleText = displayContent.slice(0, typedLength)
  // A dossier documents an answer's evidence. A reply with no facts and no
  // sources (the advice refusal, a greeting, an error) has none to export.
  const hasEvidence = parsedFacts != null || parsedCitations.length > 0

  // Plan item 2.6: keeps a reference to this stored answer, never a copy.
  const handleSave = async () => {
    if (!messageId || saveState !== 'idle') return
    setSaveState('saving')
    try {
      await saveResearch(messageId)
      setSaveState('saved')
    } catch (err) {
      setSaveState('idle')
      toast.error(err instanceof ApiError ? err.message : "Couldn't save this answer. Please try again.")
    }
  }

  const handleCopyMarkdown = () => {
    const assetHeader = effectiveTaggedAsset ? `### TARGET ASSET: ${effectiveTaggedAsset.name} (${effectiveTaggedAsset.symbol})\n\n` : ''
    const citationFooter = parsedCitations.length > 0 ? `\n\n### SOURCES:\n` + parsedCitations.map(c => `- ${c.label} [${c.pill}]: ${c.url || c.meta || ''}`).join('\n') : ''
    const fullText = `${assetHeader}${displayContent}${citationFooter}\n\n---\n*Talvrin source-linked research. Factual information only, not investment advice.*`
    navigator.clipboard.writeText(fullText)
    setCopied(true)
    toast.success('Answer copied to clipboard with its sources')
    setTimeout(() => setCopied(false), 2000)
  }

  const generateDossierHtml = async () => {
    // The evidence bundle id comes from the stored message, so a chat
    // reloaded later exports the same identifier as the live answer.
    let evidenceBundleId: string | null = null
    if (messageId) {
      try {
        evidenceBundleId = (await getResearchEvidence(messageId)).evidenceBundleId
      } catch (err) {
        console.error('Failed to load evidence bundle for export', err)
      }
    }
    const subject = effectiveTaggedAsset
      ? `${effectiveTaggedAsset.name} (${effectiveTaggedAsset.symbol})`
      : parsedFacts?.title ?? null

    return buildDossierHtml({
      findings: displayContent,
      subject,
      model: model ?? null,
      facts: parsedFacts ?? null,
      citations: parsedCitations,
      note: parsedNote ?? null,
      evidenceBundleId,
      contentSha256: await sha256Hex(displayContent),
      exportedAt: new Date().toISOString(),
    })
  }

  const handleExportPDF = async () => {
    const quota = checkLimit('evidence_dossier_exports_per_month')
    if (quota.isExceeded) {
      toast.error(`Export limit reached (${quota.current} / ${quota.max}). Upgrade your tier for unlimited dossiers.`)
      return
    }

    // Source rights are rechecked by the server at the moment of export:
    // a licence can be withdrawn after the answer was given (item 1.8).
    if (!messageId) {
      toast.error('This answer was not saved, so it cannot be exported.')
      return
    }
    setIsExporting(true)
    try {
      const permission = await getExportPermission(messageId)
      if (!permission.permitted) {
        toast.error(permission.reason ?? 'This answer cannot be exported.')
        return
      }
      const html = await generateDossierHtml()
      const printWindow = window.open('', '_blank')

      if (printWindow) {
        printWindow.document.open()
        printWindow.document.write(html)
        printWindow.document.close()
        toast.success('Dossier opened for printing')
      } else {
        // Fallback: If popup was blocked by browser policy (Safari/Firefox/iOS), use hidden sandboxed iframe
        const iframe = document.createElement('iframe')
        iframe.style.position = 'fixed'
        iframe.style.right = '0'
        iframe.style.bottom = '0'
        iframe.style.width = '0'
        iframe.style.height = '0'
        iframe.style.border = '0'
        document.body.appendChild(iframe)

        const doc = iframe.contentWindow?.document || iframe.contentDocument
        if (doc && iframe.contentWindow) {
          doc.open()
          doc.write(html)
          doc.close()
          setTimeout(() => {
            iframe.contentWindow?.focus()
            iframe.contentWindow?.print()
            setTimeout(() => {
              document.body.removeChild(iframe)
            }, 1000)
          }, 300)
          toast.success('Dossier opened for printing')
        } else {
          toast.error('Pop-up blocked. Please allow pop-ups for Talvrin to export PDF dossiers.')
        }
      }
    } catch (e) {
      console.error('Failed to export PDF dossier', e)
      toast.error('Failed to generate PDF dossier')
    } finally {
      setIsExporting(false)
    }
  }

  return (
    <div className="mb-7 flex animate-rise gap-3.5">
      <img
        src={brandIcon}
        alt=""
        className="h-7 w-7 shrink-0 rounded-lg shadow-lg shadow-indigo-500/25"
      />

      <div className="min-w-0 flex-1 pt-0.5">
        <div className="mb-1.5 flex items-baseline gap-2 text-[13px] font-semibold">
          Talvrin
          {model && (
            <span className="font-normal text-[11.5px] text-muted-foreground">
              {model}
            </span>
          )}
        </div>
        {correction && (
          <CorrectionNotice
            notice={correction}
            question={question}
            onAsk={onAsk}
            disabled={askDisabled}
          />
        )}
        {panel === 'answer' && (
        <div className="whitespace-pre-wrap break-words text-[14.75px] leading-relaxed">
          <RichText>{visibleText}</RichText>
          {isTyping && <span className="typing-cursor" aria-hidden="true" />}
        </div>
        )}

        {/* Dossier export, copy and save toolbar */}
        {!isTyping && panel === 'answer' && (
          <div className="mt-2.5 flex items-center gap-1.5 pt-1.5">
            <button
              onClick={handleCopyMarkdown}
              title="Copy full research response and audit trail to clipboard"
              className="inline-flex items-center gap-1 rounded-md border border-border/60 bg-secondary/40 hover:bg-secondary px-2 py-0.5 text-[11px] font-medium text-muted-foreground hover:text-foreground transition cursor-pointer"
            >
              {copied ? <Check className="h-3 w-3 text-emerald-400" /> : <Copy className="h-3 w-3" />}
              <span>{copied ? 'Copied' : 'Copy'}</span>
            </button>

            {hasEvidence && (
            <button
              onClick={handleExportPDF}
              disabled={isExporting}
              title="Open this answer, its facts and its sources as a printable dossier"
              className="inline-flex items-center gap-1 rounded-md border border-primary/30 bg-primary/10 hover:bg-primary/20 px-2 py-0.5 text-[11px] font-medium text-primary hover:text-primary-foreground transition cursor-pointer"
            >
              <FileDown className="h-3 w-3" />
              <span>Export Dossier (PDF)</span>
            </button>
            )}

            {saveable && messageId && (
              <button
                type="button"
                onClick={handleSave}
                disabled={saveState !== 'idle'}
                title="Keep this answer, exactly as it is, under Saved research"
                className="inline-flex items-center gap-1 rounded-md border border-border/60 bg-secondary/40 hover:bg-secondary px-2 py-0.5 text-[11px] font-medium text-muted-foreground hover:text-foreground transition cursor-pointer disabled:cursor-default disabled:opacity-80"
              >
                {saveState === 'saved' ? <BookmarkCheck className="h-3 w-3 text-primary" /> : <Bookmark className="h-3 w-3" />}
                <span>{saveState === 'saved' ? 'Saved' : saveState === 'saving' ? 'Saving...' : 'Save'}</span>
              </button>
            )}
            <span role="status" aria-live="polite" className="sr-only">
              {saveState === 'saved' ? 'Answer saved to Saved research' : ''}
            </span>

            {effectiveTaggedAsset && (
              <span className="ml-auto text-[10.5px] font-mono text-muted-foreground/70 hidden sm:inline">
                Target: {effectiveTaggedAsset.symbol}
              </span>
            )}
          </div>
        )}

        {/* Immediate Trusted Primary Sources Link Bar */}
        {panel !== 'facts' && parsedCitations.some((c) => Boolean(c.url)) && (
          <div className="mt-3 flex flex-wrap items-center gap-1.5 pt-2 border-t border-border/40">
            <span className="inline-flex items-center gap-1 text-[11.5px] font-semibold text-emerald-400 mr-1">
              <ShieldCheck className="h-3.5 w-3.5" />
              Trusted Sources:
            </span>
            {parsedCitations
              .filter((c) => Boolean(c.url))
              .map((c, i) => (
                <a
                  key={i}
                  href={c.url}
                  target="_blank"
                  rel="noreferrer"
                  className="inline-flex items-center gap-1 rounded-lg border border-border bg-card/80 hover:bg-card px-2.5 py-1 text-[11.5px] font-medium text-indigo-400 hover:text-indigo-300 hover:border-primary/50 transition shadow-2xs"
                >
                  <span>{c.label.split('—')[0].trim()}</span>
                  <ExternalLink className="h-2.5 w-2.5 opacity-70" />
                </a>
              ))}
          </div>
        )}

        {panel !== 'facts' && parsedCitations.length > 0 && (
          <Evidence citations={parsedCitations} messageId={messageId} />
        )}
        {panel === 'evidence' && parsedCitations.length === 0 && (
          <p className="text-[13px] text-muted-foreground">This answer cites no sources.</p>
        )}
        {panel === 'facts' && !parsedFacts && (
          <p className="text-[13px] text-muted-foreground">This answer has no facts table.</p>
        )}
        {panel !== 'evidence' && parsedFacts &&
          (() => {
            const hypothesis = hypothesisView(parsedFacts)
            return hypothesis ? (
              <HypothesisView view={hypothesis} messageId={messageId} />
            ) : (
              <Suspense fallback={<div className="mt-3.5 h-[280px] animate-pulse rounded-xl bg-secondary/30" />}>
                <Facts {...parsedFacts} />
              </Suspense>
            )
          })()}

        {(() => {
          const target = onAsk && !isTyping ? scenarioTarget(parsedFacts) : null
          return target && onAsk ? (
            <ScenarioEditor target={target} onAsk={onAsk} disabled={askDisabled} />
          ) : null
        })()}

        {parsedNote && (
          <div className="mt-3 flex items-start gap-2.5 rounded-xl border border-primary/25 bg-primary/10 px-3 py-2.5 text-[12.25px] leading-relaxed text-muted-foreground">
            <Info className="mt-0.5 h-3.5 w-3.5 shrink-0 text-primary" />
            <span>{parsedNote}</span>
          </div>
        )}
      </div>
    </div>
  )
}
