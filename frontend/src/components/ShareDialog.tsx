import { useEffect, useState } from 'react'
import { Check, Copy, Link2, Loader2, Trash2, X } from 'lucide-react'
import { toast } from 'sonner'
import {
  createShare,
  listShares,
  revokeShare,
  shareUrl,
  type CreatedShare,
  type ShareSummary,
} from '@/lib/api'

const EXPIRY_OPTIONS = [
  { label: 'Never expires', days: null },
  { label: 'Expires in 7 days', days: 7 },
  { label: 'Expires in 30 days', days: 30 },
] as const

const formatDate = (iso: string): string =>
  new Date(iso).toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' })

/** Creates, lists and revokes read-only links to one chat (item 1.8). A link
 * shows the chat as it is when the link is made. Source rights are
 * rechecked by the server every time the link is opened. */
export default function ShareDialog({
  chatId,
  onClose,
}: {
  /** The backend id of the chat. */
  chatId: string
  onClose: () => void
}) {
  const [shares, setShares] = useState<ShareSummary[] | null>(null)
  const [expiryDays, setExpiryDays] = useState<number | null>(null)
  const [creating, setCreating] = useState(false)
  const [created, setCreated] = useState<CreatedShare | null>(null)
  const [copied, setCopied] = useState(false)
  const [revoking, setRevoking] = useState<string | null>(null)

  useEffect(() => {
    let cancelled = false
    listShares(chatId)
      .then((rows) => {
        if (!cancelled) setShares(rows)
      })
      .catch(() => {
        if (!cancelled) {
          setShares([])
          toast.error("Couldn't load this chat's links.")
        }
      })
    return () => {
      cancelled = true
    }
  }, [chatId])

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [onClose])

  const handleCreate = async () => {
    setCreating(true)
    try {
      const expiresAt =
        expiryDays === null ? null : new Date(Date.now() + expiryDays * 86_400_000).toISOString()
      const share = await createShare(chatId, expiresAt)
      setCreated(share)
      setCopied(false)
      setShares((prev) => [
        { id: share.id, createdAt: new Date().toISOString(), expiresAt: share.expiresAt },
        ...(prev ?? []),
      ])
    } catch {
      toast.error("Couldn't create a link. Please try again.")
    } finally {
      setCreating(false)
    }
  }

  const handleCopy = async () => {
    if (!created) return
    try {
      await navigator.clipboard.writeText(shareUrl(created.token))
      setCopied(true)
      toast.success('Link copied')
    } catch {
      toast.error("Couldn't copy. Select the link and copy it instead.")
    }
  }

  const handleRevoke = async (shareId: string) => {
    setRevoking(shareId)
    try {
      await revokeShare(shareId)
      setShares((prev) => (prev ?? []).filter((s) => s.id !== shareId))
      if (created?.id === shareId) setCreated(null)
      toast.success('Link revoked. It no longer opens.')
    } catch {
      toast.error("Couldn't revoke that link. Please try again.")
    } finally {
      setRevoking(null)
    }
  }

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4 backdrop-blur-sm animate-in fade-in duration-150"
      onMouseDown={(e) => {
        if (e.target === e.currentTarget) onClose()
      }}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-labelledby="share-dialog-title"
        className="w-full max-w-md space-y-4 rounded-2xl border border-border/80 bg-card p-5 shadow-2xl"
      >
        <div className="flex items-start justify-between gap-3 border-b border-border/60 pb-3">
          <div>
            <h3 id="share-dialog-title" className="text-base font-semibold text-foreground">
              Share this chat
            </h3>
            <p className="mt-0.5 text-xs text-muted-foreground">
              Anyone with the link can read the chat as it is now, without signing in. Messages
              you add later are not included.
            </p>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="Close"
            className="rounded-lg p-1.5 text-muted-foreground hover:bg-accent hover:text-foreground"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        {created ? (
          <div className="space-y-2">
            <div className="flex items-center gap-2">
              <input
                readOnly
                value={shareUrl(created.token)}
                onFocus={(e) => e.currentTarget.select()}
                aria-label="Share link"
                className="min-w-0 flex-1 rounded-md border border-border/70 bg-background px-2 py-1.5 font-mono text-[11.5px] text-foreground"
              />
              <button
                type="button"
                onClick={handleCopy}
                className="inline-flex items-center gap-1 rounded-md border border-primary/30 bg-primary/10 px-2.5 py-1.5 text-xs font-medium text-primary hover:bg-primary/20"
              >
                {copied ? <Check className="h-3.5 w-3.5" /> : <Copy className="h-3.5 w-3.5" />}
                {copied ? 'Copied' : 'Copy'}
              </button>
            </div>
            <p className="text-[11px] text-muted-foreground">
              Copy it now: for security, Talvrin cannot show this link again.
              {created.expiresAt ? ` It stops working on ${formatDate(created.expiresAt)}.` : ''}
            </p>
            {created.withheldAnswers > 0 && (
              <p className="rounded-md border border-amber-500/30 bg-amber-500/10 px-2.5 py-1.5 text-[11.5px] text-amber-600 dark:text-amber-400">
                {created.withheldAnswers === 1 ? '1 answer' : `${created.withheldAnswers} answers`} will
                not be shown in the link: a source{' '}
                {created.withheldAnswers === 1 ? 'it cites' : 'they cite'} does not allow its data to
                be shared outside your account.
              </p>
            )}
          </div>
        ) : (
          <div className="flex items-center gap-2">
            <select
              value={expiryDays ?? ''}
              onChange={(e) => setExpiryDays(e.target.value === '' ? null : Number(e.target.value))}
              aria-label="Link expiry"
              className="flex-1 rounded-md border border-border/70 bg-background px-2 py-1.5 text-xs text-foreground focus:outline-none focus:ring-1 focus:ring-primary"
            >
              {EXPIRY_OPTIONS.map((o) => (
                <option key={o.label} value={o.days ?? ''}>
                  {o.label}
                </option>
              ))}
            </select>
            <button
              type="button"
              onClick={handleCreate}
              disabled={creating}
              className="inline-flex items-center gap-1.5 rounded-md bg-primary px-3 py-1.5 text-xs font-medium text-primary-foreground hover:bg-primary/90 disabled:opacity-60"
            >
              {creating ? (
                <Loader2 className="h-3.5 w-3.5 animate-spin" />
              ) : (
                <Link2 className="h-3.5 w-3.5" />
              )}
              Create link
            </button>
          </div>
        )}

        <div className="border-t border-border/60 pt-3">
          <div className="mb-2 text-[11px] font-medium uppercase tracking-wider text-muted-foreground">
            Active links
          </div>
          {shares === null ? (
            <div className="text-xs text-muted-foreground">Loading…</div>
          ) : shares.length === 0 ? (
            <div className="text-xs text-muted-foreground">This chat has no active links.</div>
          ) : (
            <ul className="max-h-48 space-y-1.5 overflow-y-auto scrollbar-slim">
              {shares.map((s) => (
                <li
                  key={s.id}
                  className="flex items-center justify-between gap-2 rounded-lg border border-border/60 bg-background/50 px-2.5 py-1.5"
                >
                  <div className="min-w-0 text-[11.5px]">
                    <div className="text-foreground">Created {formatDate(s.createdAt)}</div>
                    <div className="text-muted-foreground">
                      {s.expiresAt ? `Expires ${formatDate(s.expiresAt)}` : 'Never expires'}
                    </div>
                  </div>
                  <button
                    type="button"
                    onClick={() => handleRevoke(s.id)}
                    disabled={revoking === s.id}
                    className="inline-flex shrink-0 items-center gap-1 rounded-md px-2 py-1 text-[11px] font-medium text-red-500 hover:bg-red-500/10 disabled:opacity-60"
                  >
                    {revoking === s.id ? (
                      <Loader2 className="h-3 w-3 animate-spin" />
                    ) : (
                      <Trash2 className="h-3 w-3" />
                    )}
                    Revoke
                  </button>
                </li>
              ))}
            </ul>
          )}
        </div>
      </div>
    </div>
  )
}
