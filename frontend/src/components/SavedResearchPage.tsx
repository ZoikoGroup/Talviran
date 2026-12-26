import { useCallback, useEffect, useRef, useState } from 'react'
import { AlertTriangle, ArrowLeft, Bookmark, ExternalLink, FileDown, GitBranch, Loader2, Trash2 } from 'lucide-react'
import { toast } from 'sonner'
import {
  ApiError,
  deleteSavedResearch,
  exportSavedResearch,
  getSavedResearch,
  listSavedResearch,
  updateSavedResearchView,
  type SavedResearch,
  type SavedResearchDetail,
  type SavedResearchView,
} from '@/lib/api'
import { cn } from '@/lib/utils'
import { useEntitlement } from '@/context/EntitlementContext'
import { buildDossierHtml, openPrintableDossier, sha256Hex } from '@/lib/dossier'
import { parseStoredAnswer } from '@/lib/storedMessage'
import Message from './Message'

const PANELS: { id: SavedResearchView['panel']; label: string }[] = [
  { id: 'answer', label: 'Answer' },
  { id: 'facts', label: 'Facts' },
  { id: 'evidence', label: 'Evidence' },
]

const when = (iso: string) =>
  new Date(iso).toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' })

const errorText = (err: unknown, fallback: string) => (err instanceof ApiError ? err.message : fallback)

interface Props {
  onBack: () => void
  /** Opens the conversation the saved answer came from. */
  onOpenChat: (conversationId: string) => void
}

/** Saved research (plan item 2.6). Each item points at a stored answer - never
 * a copy - so opening it shows exactly that answer, rechecked for display
 * rights, with any correction notice beside it. A later answer saved as its
 * revision is offered, never shown in its place. The chosen panel is saved
 * with the version that was seen; if it changed elsewhere meanwhile, the
 * latest version is shown instead of overwriting it. */
export default function SavedResearchPage({ onBack, onOpenChat }: Props) {
  const [items, setItems] = useState<SavedResearch[] | null>(null)
  const [listError, setListError] = useState<string | null>(null)
  const [selectedId, setSelectedId] = useState<string | null>(null)
  const [detail, setDetail] = useState<SavedResearchDetail | null>(null)
  const [detailError, setDetailError] = useState<string | null>(null)
  const [loadingDetail, setLoadingDetail] = useState(false)
  const [notice, setNotice] = useState<string | null>(null)
  const [confirmRemove, setConfirmRemove] = useState(false)
  const [exporting, setExporting] = useState(false)
  const { checkLimit } = useEntitlement()
  const headingRef = useRef<HTMLHeadingElement>(null)
  // Set when an item is opened; the heading takes focus once it is shown,
  // so keyboard and screen-reader users land on what they opened.
  const focusOnOpen = useRef(false)
  useEffect(() => {
    if (focusOnOpen.current && !loadingDetail && (detail || detailError)) {
      focusOnOpen.current = false
      headingRef.current?.focus()
    }
  }, [detail, detailError, loadingDetail])

  useEffect(() => {
    let live = true
    listSavedResearch()
      .then((rows) => live && setItems(rows))
      .catch((err) => live && setListError(errorText(err, "Couldn't load saved research.")))
    return () => {
      live = false
    }
  }, [])

  const open = useCallback(async (id: string, message: string | null = null) => {
    setSelectedId(id)
    setLoadingDetail(true)
    setDetailError(null)
    setNotice(message)
    setConfirmRemove(false)
    focusOnOpen.current = true
    try {
      setDetail(await getSavedResearch(id))
    } catch (err) {
      setDetail(null)
      setDetailError(errorText(err, "Couldn't open this saved research."))
    } finally {
      setLoadingDetail(false)
    }
  }, [])

  const choosePanel = async (panel: SavedResearchView['panel']) => {
    if (!detail || detail.view.panel === panel) return
    const previous = detail
    setDetail({ ...detail, view: { ...detail.view, panel } })
    setNotice(null)
    try {
      const saved = await updateSavedResearchView(detail.id, { ...detail.view, panel }, detail.version)
      setDetail(saved)
      setItems((rows) => rows?.map((r) => (r.id === saved.id ? { ...r, version: saved.version } : r)) ?? rows)
    } catch (err) {
      if (err instanceof ApiError && err.status === 412) {
        // Changed in another window or device: show what is saved now.
        await open(detail.id, 'This saved research was changed elsewhere, so the latest version is shown.')
        return
      }
      setDetail(previous)
      setNotice(errorText(err, "Couldn't save that view. Please try again."))
    }
  }

  /** Prints the saved item exactly at the version on screen: the server
   * rechecks rights now and returns that one version, and the dossier is
   * built from what it returned - never from the copy on screen. */
  const exportDossier = async () => {
    if (!detail || exporting) return
    const quota = checkLimit('evidence_dossier_exports_per_month')
    if (quota.isExceeded) {
      setNotice(`Export limit reached (${quota.current} / ${quota.max}). Upgrade your plan to export more dossiers.`)
      return
    }
    // The window opens after the server answers; where a pop-up blocker
    // refuses that, openPrintableDossier prints from a hidden iframe.
    setExporting(true)
    setNotice(null)
    try {
      const snapshot = await exportSavedResearch(detail.id, detail.version)
      const parsed = parseStoredAnswer(snapshot.answer)
      const correction = snapshot.correction
        ? [
            snapshot.correction.label,
            snapshot.correction.oldValue && snapshot.correction.newValue
              ? `was ${snapshot.correction.oldValue}, now ${snapshot.correction.newValue}`
              : null,
            snapshot.correction.explanation,
          ]
            .filter(Boolean)
            .join(' - ')
        : null
      const html = buildDossierHtml({
        findings: parsed.findings,
        subject: parsed.facts?.title ?? null,
        model: null,
        facts: parsed.facts,
        citations: parsed.citations,
        note: parsed.note,
        evidenceBundleId: snapshot.evidenceBundleId,
        contentSha256: await sha256Hex(parsed.findings),
        exportedAt: snapshot.exportedAt,
        saved: { version: snapshot.version, answeredAt: snapshot.answeredAt, question: snapshot.question },
        correction,
      })
      if (openPrintableDossier(html)) {
        toast.success('Dossier opened for printing')
      } else {
        setNotice('Pop-up blocked. Please allow pop-ups for Talvrin to export dossiers.')
      }
    } catch (err) {
      if (err instanceof ApiError && err.status === 412) {
        await open(
          detail.id,
          'This saved research changed while you were exporting it, so nothing was exported. The latest version is shown - export again to print it.'
        )
        return
      }
      setNotice(errorText(err, "Couldn't export this saved research. Please try again."))
    } finally {
      setExporting(false)
    }
  }

  const remove = async () => {
    if (!detail) return
    if (!confirmRemove) {
      setConfirmRemove(true)
      return
    }
    try {
      await deleteSavedResearch(detail.id)
      setItems((rows) => rows?.filter((r) => r.id !== detail.id) ?? rows)
      setDetail(null)
      setSelectedId(null)
    } catch (err) {
      setNotice(errorText(err, "Couldn't remove it. Please try again."))
    }
  }

  const list = (
    <section aria-labelledby="saved-list-heading" className={cn('min-w-0 lg:w-80 lg:shrink-0', selectedId && 'hidden lg:block')}>
      <h2 id="saved-list-heading" className="sr-only">
        Saved answers
      </h2>
      {listError && <p className="text-[13px] text-destructive">{listError}</p>}
      {items === null && !listError && (
        <p className="flex items-center gap-2 text-[13px] text-muted-foreground">
          <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" /> Loading...
        </p>
      )}
      {items?.length === 0 && (
        <div className="rounded-xl border border-dashed border-border p-5 text-[13px] leading-relaxed text-muted-foreground">
          Nothing saved yet. Choose <span className="font-medium text-foreground">Save</span> under any answer in a
          chat to keep it here exactly as it was answered.
        </div>
      )}
      {items && items.length > 0 && (
        <ul className="space-y-1.5">
          {items.map((item) => (
            <li key={item.id}>
              <button
                type="button"
                onClick={() => open(item.id)}
                aria-current={item.id === selectedId ? 'true' : undefined}
                className={cn(
                  'w-full rounded-xl border px-3 py-2.5 text-left transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary',
                  item.id === selectedId
                    ? 'border-primary/40 bg-primary/10'
                    : 'border-border/60 bg-card/40 hover:bg-secondary/50'
                )}
              >
                <span className="line-clamp-2 text-[13px] font-medium leading-snug">
                  {item.question ?? 'Saved answer'}
                </span>
                <span className="mt-1 block text-[11.5px] text-muted-foreground">Answered {when(item.answeredAt)}</span>
                {(item.corrected || item.newerRevisionId) && (
                  <span className="mt-1.5 flex flex-wrap gap-1.5">
                    {item.corrected && (
                      <span className="rounded-full border border-amber-500/30 bg-amber-500/10 px-2 py-0.5 text-[10.5px] text-amber-600 dark:text-amber-400">
                        Corrected since
                      </span>
                    )}
                    {item.newerRevisionId && (
                      <span className="rounded-full border border-primary/30 bg-primary/10 px-2 py-0.5 text-[10.5px] text-primary">
                        Newer answer saved
                      </span>
                    )}
                  </span>
                )}
              </button>
            </li>
          ))}
        </ul>
      )}
    </section>
  )

  const reader = selectedId && (
    <section aria-labelledby="saved-item-heading" className="min-w-0 flex-1">
      <button
        type="button"
        onClick={() => {
          setSelectedId(null)
          setDetail(null)
        }}
        className="mb-3 inline-flex items-center gap-1.5 text-[12.5px] text-muted-foreground hover:text-foreground lg:hidden"
      >
        <ArrowLeft className="h-3.5 w-3.5" aria-hidden="true" /> All saved research
      </button>
      {loadingDetail && (
        <p className="flex items-center gap-2 text-[13px] text-muted-foreground">
          <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" /> Opening...
        </p>
      )}
      {detailError && <p className="text-[13px] text-destructive">{detailError}</p>}
      {detail && !loadingDetail && (
        <>
          <h2
            id="saved-item-heading"
            ref={headingRef}
            tabIndex={-1}
            className="text-[16px] font-semibold leading-snug focus:outline-none"
          >
            {detail.question ?? 'Saved answer'}
          </h2>
          <p className="mt-1 text-[12px] text-muted-foreground">
            Answered {when(detail.answeredAt)} · saved {when(detail.createdAt)}
          </p>

          <div role="status" aria-live="polite">
            {notice && (
              <p className="mt-3 rounded-lg border border-border bg-secondary/40 px-3 py-2 text-[12.5px]">{notice}</p>
            )}
          </div>

          {detail.newerRevisionId && (
            <button
              type="button"
              onClick={() => open(detail.newerRevisionId as string)}
              className="mt-3 flex w-full items-center gap-2 rounded-lg border border-primary/30 bg-primary/10 px-3 py-2 text-left text-[12.5px] text-primary hover:bg-primary/15"
            >
              <GitBranch className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
              A later answer was saved as a revision of this one. Open it - this one stays as it was.
            </button>
          )}

          <div className="mt-4 flex flex-wrap items-center gap-2">
            <div role="group" aria-label="Show" className="inline-flex rounded-lg border border-border/70 p-0.5">
              {PANELS.map((p) => (
                <button
                  key={p.id}
                  type="button"
                  aria-pressed={detail.view.panel === p.id}
                  onClick={() => choosePanel(p.id)}
                  disabled={!detail.displayable}
                  className={cn(
                    'rounded-md px-2.5 py-1 text-[12px] transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary disabled:opacity-50',
                    detail.view.panel === p.id ? 'bg-primary text-primary-foreground' : 'text-muted-foreground hover:text-foreground'
                  )}
                >
                  {p.label}
                </button>
              ))}
            </div>
            {detail.displayable && (
              <button
                type="button"
                onClick={exportDossier}
                disabled={exporting}
                title="Print this saved answer, its facts and its sources, exactly as saved"
                className="inline-flex items-center gap-1.5 rounded-lg border border-primary/30 bg-primary/10 px-2.5 py-1 text-[12px] text-primary hover:bg-primary/15 disabled:opacity-60"
              >
                {exporting ? (
                  <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />
                ) : (
                  <FileDown className="h-3.5 w-3.5" aria-hidden="true" />
                )}
                {exporting ? 'Exporting...' : 'Export (PDF)'}
              </button>
            )}
            <button
              type="button"
              onClick={() => onOpenChat(detail.conversationId)}
              className="inline-flex items-center gap-1.5 rounded-lg border border-border/70 px-2.5 py-1 text-[12px] text-muted-foreground hover:text-foreground"
            >
              <ExternalLink className="h-3.5 w-3.5" aria-hidden="true" /> Open conversation
            </button>
            <button
              type="button"
              onClick={remove}
              className={cn(
                'inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1 text-[12px]',
                confirmRemove
                  ? 'border-destructive/50 bg-destructive/10 text-destructive'
                  : 'border-border/70 text-muted-foreground hover:text-foreground'
              )}
            >
              <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
              {confirmRemove ? 'Remove from saved?' : 'Remove'}
            </button>
          </div>

          <div className="mt-5">
            {detail.displayable ? (
              <Message
                role="assistant"
                text={detail.answer}
                messageId={detail.messageId}
                correction={detail.correction}
                question={detail.question ?? undefined}
                panel={detail.view.panel}
                exportable={false}
              />
            ) : (
              <p className="flex items-start gap-2 rounded-xl border border-amber-500/30 bg-amber-500/10 px-3 py-2.5 text-[13px]">
                <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-amber-500" aria-hidden="true" />
                {detail.answer}
              </p>
            )}
          </div>
        </>
      )}
    </section>
  )

  return (
    <div className="flex h-full flex-col overflow-y-auto scrollbar-slim">
      <div className="mx-auto w-full max-w-6xl px-4 py-6 sm:px-6 lg:py-10">
        <div className="mb-6 flex items-center gap-3">
          <button
            type="button"
            onClick={onBack}
            aria-label="Back"
            className="grid h-8 w-8 place-items-center rounded-lg text-muted-foreground hover:bg-accent hover:text-foreground"
          >
            <ArrowLeft className="h-4 w-4" />
          </button>
          <div>
            <h1 className="flex items-center gap-2 text-[20px] font-semibold">
              <Bookmark className="h-5 w-5 text-primary" aria-hidden="true" /> Saved research
            </h1>
            <p className="text-[12.5px] text-muted-foreground">
              Answers you kept, exactly as they were answered. Corrections and later answers are shown beside them,
              never in their place.
            </p>
          </div>
        </div>
        <div className="flex flex-col gap-6 lg:flex-row">
          {list}
          {reader}
        </div>
      </div>
    </div>
  )
}
