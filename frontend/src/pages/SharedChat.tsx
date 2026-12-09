import { useEffect, useState } from 'react'
import { useParams } from 'react-router-dom'
import PageLayout from '@/components/layouts/PageLayout'
import { RichText } from '@/components/Message'
import { getSharedChat, type SharedChat as SharedChatData } from '@/lib/api'
import { splitStored } from '@/lib/storedMessage'

/** Read-only view of a shared chat. Public: opens signed out. The server
 * rechecks source rights on every open and replaces any answer whose source
 * does not allow sharing with a notice (item 1.8). */
export default function SharedChat() {
  const { token = '' } = useParams()
  const [chat, setChat] = useState<SharedChatData | null>(null)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    let cancelled = false
    getSharedChat(token)
      .then((c) => {
        if (!cancelled) setChat(c)
      })
      .catch((e: unknown) => {
        if (!cancelled) {
          setError(e instanceof Error ? e.message : 'This link could not be opened.')
        }
      })
    return () => {
      cancelled = true
    }
  }, [token])

  const title = chat?.title || 'Shared chat'
  const meta = chat
    ? `Shared from Talvrin · started ${new Date(chat.createdAt).toLocaleDateString(undefined, {
        dateStyle: 'medium',
      })} · read-only`
    : undefined

  return (
    <PageLayout title={error ? 'Link unavailable' : title} meta={meta}>
      {error ? (
        <p className="text-sm text-muted-foreground">{error}</p>
      ) : !chat ? (
        <p className="text-sm text-muted-foreground">Loading…</p>
      ) : (
        <div className="flex flex-col gap-6">
          {chat.messages.map((m) => {
            const { text, sources } = splitStored(m.content)
            return m.role.toLowerCase() === 'user' ? (
              <div key={m.id} className="flex justify-end">
                <div className="max-w-[78%] whitespace-pre-wrap break-words rounded-2xl rounded-br-sm border border-border bg-secondary px-4 py-2.5 text-[14.5px] leading-relaxed">
                  {text}
                </div>
              </div>
            ) : (
              <div key={m.id} className="text-[14.5px]">
                <div className="mb-1.5 text-[13px] font-semibold">Talvrin</div>
                <RichText>{text}</RichText>
                {sources.length > 0 && (
                  <div className="mt-2 text-[11.5px] text-muted-foreground">
                    Sources: {sources.join(' · ')}
                  </div>
                )}
              </div>
            )
          })}
          <p className="border-t border-border/60 pt-4 text-[11.5px] text-muted-foreground">
            Talvrin shows source-linked facts and calculations. It is factual information only, not
            investment advice.
          </p>
        </div>
      )}
    </PageLayout>
  )
}
