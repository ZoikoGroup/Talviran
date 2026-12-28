import { useState, useRef, useEffect, useCallback } from 'react'
import { PanelLeft, Share2 } from 'lucide-react'
import { useNavigate } from 'react-router-dom'
import { Toaster, toast } from 'sonner'
import Sidebar, { type Chat, type Project } from '@/components/Sidebar'
import Message from '@/components/Message'
import Composer from '@/components/Composer'
import SettingsPage from '@/components/SettingsPage'
import SavedResearchPage from '@/components/SavedResearchPage'
import MonitoringPage from '@/components/MonitoringPage'
import WatchlistsPage from '@/components/WatchlistsPage'
import MarketsPage, { GLOBAL_MARKET_ASSETS } from '@/components/MarketsPage'
import HomeDashboard from '@/components/HomeDashboard'
import { ComparisonPage } from '@/components/ComparisonPage'
import SearchModal from '@/components/SearchModal'
import ShareDialog from '@/components/ShareDialog'
import GuidesPanel from '@/components/GuidesPanel'
import TalvrinMoonChat from '@/components/ui/talvrin-moon-chat'
import { buildReply, type ChatMessage, type TaggedAsset } from '@/data/mockReply'
import { DEFAULT_MODEL, type ModelId } from '@/data/models'
import { useTheme } from '@/theme/ThemeContext'
import {
  ApiError,
  createChat,
  createProject as apiCreateProject,
  deleteChat as apiDeleteChat,
  cancelResearchJob,
  cancelResearchRun,
  createResearchRun,
  deleteProject as apiDeleteProject,
  getChat,
  getResearchJob,
  getResearchRun,
  listResearchRunEvents,
  listChats,
  listProjects,
  patchChat,
  patchProject,
  postResearchJob,
  RESEARCH_RUN_ANSWER_OPERATORS,
  type ChatMessageWire,
  type ResearchJob,
  type ResearchRun,
} from '@/lib/api'
import { isMultiPartQuestion } from '@/lib/questionParts'
import RunProgress from '@/components/RunProgress'
import { followResearchRun, writtenMessageIds, type ConnectionState } from '@/lib/runFollow'
import { useEntitlement } from '@/context/EntitlementContext'
import { useAlertSurveillance } from '@/hooks/useAlertSurveillance'
import brandIcon from '@/assets/brand/talvrin-icon.svg'
import wordmarkOnDark from '@/assets/brand/talvrin-wordmark-on-dark.svg'
import wordmarkOnLight from '@/assets/brand/talvrin-wordmark-on-light.svg'

interface ChatRecord extends Chat {
  messages: ChatMessage[]
  /** The real server-side conversation this local chat is backed by, once
   * it exists. Created lazily on the first message sent in a given chat -
   * a brand-new chat the user never types in never needs a backend row. */
  backendId?: string
  /** The model tier this chat's backend conversation was actually created
   * with — undefined only for a chat that has no backendId yet. The
   * backend reads `research.conversation.model` once, at creation, and
   * never again: every later message in this chat is routed through this
   * value regardless of the composer's global model picker, so once it's
   * set it must never be overwritten by that picker's current value. */
  model?: ModelId
  /** True once `messages` reflects this chat's real backend content (or the
   * chat has none yet, e.g. a fresh draft). A row fetched from `listChats()`
   * starts false — its history is only pulled down when it's opened. */
  messagesLoaded: boolean
}

// Set VITE_USE_MOCK=true for an offline dev fallback; never true in a
// production build even if the flag leaks into one (import.meta.env.PROD
// is baked in at build time, not runtime-configurable).
const USE_MOCK = !import.meta.env.PROD && import.meta.env.VITE_USE_MOCK === 'true'

const RESEARCH_JOB_POLL_INTERVAL_MS = 1200
const RESEARCH_JOB_MAX_POLLS = 150 // ~3 minutes at the interval above

/** UAT gap-analysis G15: polls a research job until it reaches a terminal
 * state (COMPLETED/FAILED/CANCELED), or gives up after a bounded number of
 * attempts rather than polling forever - "Long research uses stage
 * progress and an approved timeout" (TAL-UAT-GAP-001 §13). A timeout
 * resolves as FAILED with a safe, generic message: the job itself keeps
 * running server-side (this is a client giving up watching, not a
 * cancellation), so it is never silently lost. */
async function pollResearchJobToCompletion(jobId: string): Promise<ResearchJob> {
  for (let attempt = 0; attempt < RESEARCH_JOB_MAX_POLLS; attempt++) {
    const job = await getResearchJob(jobId)
    if (job.status === 'COMPLETED' || job.status === 'FAILED' || job.status === 'CANCELED') {
      return job
    }
    await new Promise((resolve) => setTimeout(resolve, RESEARCH_JOB_POLL_INTERVAL_MS))
  }
  return {
    jobId,
    status: 'FAILED',
    conversationId: '',
    result: null,
    error: "This is taking longer than expected. It's still running — check back shortly.",
  }
}

/** Why a run never started: its plan was rejected before any step ran. */
function planRejectedText(reasonCode: string | null): string {
  if (reasonCode === 'PLAN_TOO_LARGE') {
    return 'This question has more parts than one research run can take (at most 23). Please split it into smaller questions.'
  }
  return `This question couldn't be planned as a research run (${reasonCode ?? 'unknown reason'}). Please ask its parts separately.`
}

function errorMessageFor(err: unknown): string {
  if (err instanceof ApiError) {
    if (err.code === 'RATE_LIMITED') {
      return 'Too many requests right now. Please wait a moment and try again.'
    }
    if (err.code === 'POLICY_BLOCKED') return 'This response is not currently permitted.'
    return err.message
  }
  return "Talvrin couldn't reach the backend. Please check your connection and try again."
}

const uid = () =>
  typeof crypto !== 'undefined' && 'randomUUID' in crypto
    ? crypto.randomUUID()
    : Math.random().toString(36).slice(2) + Date.now().toString(36)

const newChat = (projectId: string | null = null): ChatRecord => ({
  id: uid(),
  title: 'New chat',
  hasMessages: false,
  messages: [],
  messagesLoaded: true,
  createdAt: Date.now(),
  projectId,
})

/** A reloaded message. Its facts and citations ride in the stored text's
 * trailing METADATA comment, which Message.tsx parses. An assistant message
 * keeps its id, the same id GET /research/{id}/evidence takes, so a dossier
 * exported from a reopened chat names the same evidence bundle as one
 * exported from the live answer. */
const toDisplayMessage = (m: ChatMessageWire): ChatMessage =>
  m.role.toLowerCase() === 'user'
    ? { role: 'user', text: m.content }
    : { role: 'assistant', text: m.content, messageId: m.id, correction: m.correction ?? null }

/** A reopened transcript, with each corrected answer carrying the question
 * before it so the correction notice can ask it again (plan item 2.3). */
const toDisplayMessages = (messages: ChatMessageWire[]): ChatMessage[] => {
  let lastQuestion: string | undefined
  return messages.map((m) => {
    const shown = toDisplayMessage(m)
    if (shown.role === 'user') lastQuestion = shown.text
    else if (shown.correction) shown.question = lastQuestion
    return shown
  })
}

export default function App() {
  const navigate = useNavigate()
  const [draftChat] = useState(() => newChat())
  const [chats, setChats] = useState<ChatRecord[]>([draftChat])
  const [projects, setProjects] = useState<Project[]>([])
  const [activeId, setActiveId] = useState<string>(draftChat.id)
  const [draft, setDraft] = useState('')
  const [attachments, setAttachments] = useState<File[]>([])
  const [model, setModel] = useState<ModelId>(
    () => (localStorage.getItem('talvrin-model') as ModelId) || DEFAULT_MODEL
  )
  const [thinking, setThinking] = useState(false)
  // UAT gap-analysis G15 - the in-flight research job, if any, so a
  // visible Cancel action has something real to cancel server-side rather
  // than just hiding the spinner client-side.
  const [activeJobId, setActiveJobId] = useState<string | null>(null)
  // Plan item 2.1 - the in-flight research run (a multi-part question), if
  // any: drives the step-by-step progress panel and its Cancel button.
  const [activeRun, setActiveRun] = useState<ResearchRun | null>(null)
  const [runConnection, setRunConnection] = useState<ConnectionState>('connected')
  // Screen readers hear when research starts and when its answer is in
  // (V37); focus lost while the view changed goes back to the composer.
  const [announcement, setAnnouncement] = useState('')
  const wasThinking = useRef(false)
  useEffect(() => {
    if (thinking && !wasThinking.current) setAnnouncement('Researching your question.')
    if (!thinking && wasThinking.current) {
      setAnnouncement('Answer ready, below your question.')
      requestAnimationFrame(() => {
        const focused = document.activeElement
        if (!focused || focused === document.body) {
          document.querySelector<HTMLTextAreaElement>('main textarea')?.focus()
        }
      })
    }
    wasThinking.current = thinking
  }, [thinking])
  const [collapsed, setCollapsed] = useState(
    () => localStorage.getItem('talvrin-sidebar') === 'collapsed'
  )
  // Below `lg` the sidebar is an off-canvas drawer, closed by default —
  // unlike `collapsed`, this is session state, not a device preference.
  const [mobileNavOpen, setMobileNavOpen] = useState(false)
  const { theme, setTheme } = useTheme()

  // Initialize transparent sidebar preference on body
  useEffect(() => {
    try {
      const isTransparent = localStorage.getItem('talvrin-transparent-sidebar') === 'true'
      document.body.classList.toggle('sidebar-transparent', isTransparent)
    } catch {
      // fallback
    }
  }, [])
  type NavView = 'home' | 'markets' | 'watchlists' | 'monitoring' | 'settings' | 'research' | 'compare' | 'saved'

  // Retrieve initial view on reload/refresh from history state, URL hash, or session storage
  const getInitialView = (): NavView => {
    if (typeof window === 'undefined') return 'home'
    const pathView = window.location.pathname.replace(/^\//, '').split('/')[0] as NavView
    const validViews: NavView[] = ['home', 'markets', 'watchlists', 'monitoring', 'settings', 'research', 'compare', 'saved']
    if (validViews.includes(pathView)) return pathView
    const hashView = window.location.hash.replace('#', '') as NavView
    if (validViews.includes(hashView)) return hashView
    const stateView = window.history.state?.talvrinView as NavView
    if (validViews.includes(stateView)) return stateView
    if (window.location.pathname === '/') return 'home'
    try {
      const saved = sessionStorage.getItem('talvrin_active_view') as NavView
      if (validViews.includes(saved)) return saved
    } catch {
      // fallback
    }
    return 'home'
  }

  const initialView = getInitialView()
  const [currentView, setCurrentView] = useState<NavView>(initialView)
  const [showSettings, setShowSettings] = useState(initialView === 'settings')
  const [showMonitoring, setShowMonitoring] = useState(initialView === 'monitoring')
  const [showWatchlists, setShowWatchlists] = useState(initialView === 'watchlists')
  const [showSaved, setShowSaved] = useState(initialView === 'saved')
  const [showMarkets, setShowMarkets] = useState(initialView === 'markets')
  const [showCompare, setShowCompare] = useState(initialView === 'compare')
  const [showHome, setShowHome] = useState(initialView === 'home')
  const [showSearch, setShowSearch] = useState(false)
  const [shareChatId, setShareChatId] = useState<string | null>(null)
  const [settingsInitialSection, setSettingsInitialSection] = useState<'account' | 'appearance' | 'security' | 'billing' | 'usage' | 'data'>('appearance')
  const [showGuides, setShowGuides] = useState(false)
  const [guidesTopicId, setGuidesTopicId] = useState<string | null>(null)
  const [guidesTab, setGuidesTab] = useState<'guides' | 'faq' | 'ticket'>('guides')
  const [monitoringInitialSymbol, setMonitoringInitialSymbol] = useState<string | null>(null)
  const [marketsInitialSymbol, setMarketsInitialSymbol] = useState<string | null>(null)
  const [taggedAsset, setTaggedAsset] = useState<TaggedAsset | null>(null)
  const { checkLimit } = useEntitlement()
  useAlertSurveillance()

  // Internal view navigation helper that syncs with browser history, hash and storage
  const navigateToView = useCallback((nextView: NavView, replace = false) => {
    setCurrentView(nextView)
    setShowHome(nextView === 'home')
    setShowMarkets(nextView === 'markets')
    setShowWatchlists(nextView === 'watchlists')
    setShowSaved(nextView === 'saved')
    setShowMonitoring(nextView === 'monitoring')
    setShowSettings(nextView === 'settings')
    setShowCompare(nextView === 'compare')

    try {
      sessionStorage.setItem('talvrin_active_view', nextView)
    } catch {
      // ignore
    }

    const stateObj = { talvrinView: nextView }
    const targetUrl = nextView === 'home' ? '/' : `/${nextView}`
    if (replace) {
      window.history.replaceState(stateObj, '', targetUrl)
    } else {
      window.history.pushState(stateObj, '', targetUrl)
    }
  }, [])

  const handleOpenPricing = useCallback(() => {
    setSettingsInitialSection('billing')
    navigateToView('settings')
  }, [navigateToView])

  // In-app Back action: goes back to previous view or returns to home
  const handleGoBack = useCallback(() => {
    if (currentView === 'home') return // Already on home, cannot go further back
    window.history.back()
  }, [currentView])

  // Hardware backing (Android back button/gestures, mouse button 3, Alt+Left, and browser back)
  useEffect(() => {
    // Prime initial history entry with current view (not unconditionally overriding to home on reload)
    const targetUrl = initialView === 'home' ? '/' : `/${initialView}`
    window.history.replaceState({ talvrinView: initialView, depth: 0 }, '', targetUrl)
    // Push an additional defensive buffer state so hardware back stays within Talvrin
    window.history.pushState({ talvrinView: initialView, depth: 1 }, '', targetUrl)

    const handlePopState = (e: PopStateEvent) => {
      const stateView: NavView = e.state?.talvrinView || getInitialView()
      setCurrentView(stateView)
      setShowHome(stateView === 'home')
      setShowMarkets(stateView === 'markets')
      setShowWatchlists(stateView === 'watchlists')
      setShowSaved(stateView === 'saved')
      setShowMonitoring(stateView === 'monitoring')
      setShowSettings(stateView === 'settings')
      setShowCompare(stateView === 'compare')

      try {
        sessionStorage.setItem('talvrin_active_view', stateView)
      } catch {
        // ignore
      }

      // Trap hardware back at home: if user triggers hardware back while on home,
      // prevent the browser from escaping to external history or closing.
      if (stateView === 'home') {
        window.history.pushState({ talvrinView: 'home', depth: 1 }, '', window.location.pathname)
      }
    }

    // Hardware mouse back button (button 3 / XButton1) & Alt+Left Arrow
    const handleMouseBack = (e: MouseEvent) => {
      if (e.button === 3) {
        // Physical back button on gaming / productivity mice
        e.preventDefault()
        e.stopPropagation()
        handleGoBack()
      }
    }

    const handleHardwareKeyBack = (e: KeyboardEvent) => {
      // Browser back key code on Android keyboards or Alt+Left on PC
      if (
        e.key === 'BrowserBack' ||
        (e.altKey && e.key === 'ArrowLeft') ||
        (e.key === 'Backspace' && !(e.target instanceof HTMLInputElement || e.target instanceof HTMLTextAreaElement))
      ) {
        if (currentView !== 'home') {
          e.preventDefault()
          handleGoBack()
        } else {
          // At home, consume the key so it never navigates away
          e.preventDefault()
        }
      }
    }

    window.addEventListener('popstate', handlePopState)
    window.addEventListener('mouseup', handleMouseBack, true)
    window.addEventListener('keydown', handleHardwareKeyBack, true)

    return () => {
      window.removeEventListener('popstate', handlePopState)
      window.removeEventListener('mouseup', handleMouseBack, true)
      window.removeEventListener('keydown', handleHardwareKeyBack, true)
    }
  }, [currentView, handleGoBack])

  const scrollRef = useRef<HTMLDivElement>(null)
  // Guards selectChat against firing a second GET for the same chat while
  // the first is still in flight (e.g. a double-click, or clicking away
  // and back before the first request resolves) - messagesLoaded only
  // flips to true once the response lands, so without this a rapid
  // re-select would otherwise start a duplicate request.
  const pendingChatLoads = useRef<Set<string>>(new Set())
  const active = chats.find((c) => c.id === activeId) ?? chats[0]
  const isLoadingActive = Boolean(active.backendId) && !active.messagesLoaded
  const isEmpty = !isLoadingActive && active.messages.length === 0

  // Load this account's real chats and projects once, on mount. There is no
  // account-keying logic here — the session cookie already scopes every one
  // of these requests server-side (RLS), so whoever is signed in only ever
  // sees their own rows. The app always opens on a fresh draft chat (the
  // hero screen) rather than resuming whatever was last open, so the sidebar
  // history is the only place a previous conversation reappears.
  useEffect(() => {
    let cancelled = false
    void (async () => {
      try {
        const [chatRows, projectRows] = await Promise.all([listChats(), listProjects()])
        if (cancelled) return
        const loaded: ChatRecord[] = chatRows.map((c) => ({
          id: c.id,
          backendId: c.id,
          model: c.model as ModelId,
          title: c.title ?? 'New chat',
          hasMessages: true,
          messages: [],
          messagesLoaded: false,
          createdAt: new Date(c.createdAt).getTime(),
          projectId: c.projectId,
          correctedAnswers: c.correctedAnswers,
        }))
        setChats((prev) => [...prev, ...loaded])
        setProjects(projectRows.map((p) => ({ id: p.id, name: p.name })))

        // Check if user came from a guide example query
        const pendingPrompt = sessionStorage.getItem('talvrin_pending_prompt')
        if (pendingPrompt) {
          setDraft(pendingPrompt)
          sessionStorage.removeItem('talvrin_pending_prompt')
        }
      } catch (err) {
        if (!cancelled && err instanceof ApiError && err.code === 'UNAUTHENTICATED') {
          navigate('/login', { replace: true })
        }
        // Any other failure (network hiccup) just leaves history empty for
        // this load — the composer still works, and reloading retries.
      }
    })()
    return () => {
      cancelled = true
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  useEffect(() => {
    localStorage.setItem('talvrin-model', model)
  }, [model])

  // Remember whether the sidebar was left open or closed.
  useEffect(() => {
    localStorage.setItem('talvrin-sidebar', collapsed ? 'collapsed' : 'open')
  }, [collapsed])

  // Keep the newest message in view.
  useEffect(() => {
    scrollRef.current?.scrollTo({
      top: scrollRef.current.scrollHeight,
      behavior: 'smooth',
    })
  }, [active.messages.length, thinking])

  // Global Command Palette / Search shortcut (⌘K or Ctrl+K)
  useEffect(() => {
    const handleKeyDown = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
        e.preventDefault()
        setShowSearch((prev) => !prev)
      }
    }
    window.addEventListener('keydown', handleKeyDown)
    return () => window.removeEventListener('keydown', handleKeyDown)
  }, [])


  const appendAssistantMessage = (chatId: string, message: ChatMessage) =>
    setChats((prev) =>
      prev.map((c) => (c.id === chatId ? { ...c, messages: [...c.messages, message] } : c))
    )

  /** Opens a chat, pulling down its real transcript the first time — a
   * sidebar row only ever carries metadata until it's actually opened. */
  const selectChat = (id: string) => {
    setActiveId(id)
    navigateToView('research')

    const target = chats.find((c) => c.id === id)
    if (!target?.backendId || target.messagesLoaded) return
    if (pendingChatLoads.current.has(id)) return
    pendingChatLoads.current.add(id)

    void (async () => {
      try {
        const detail = await getChat(target.backendId!)
        setChats((prev) =>
          prev.map((c) =>
            c.id === id
              ? {
                  ...c,
                  messagesLoaded: true,
                  title: detail.title ?? c.title,
                  model: detail.model as ModelId,
                  messages: toDisplayMessages(detail.messages),
                }
              : c
          )
        )
      } catch (err) {
        if (err instanceof DOMException && err.name === 'AbortError') {
          return
        }
        if (err instanceof ApiError && err.code === 'UNAUTHENTICATED') {
          navigate('/login', { replace: true })
          return
        }
        // Leave messagesLoaded false so reselecting the chat retries.
      } finally {
        pendingChatLoads.current.delete(id)
      }
    })()
  }

  /** Plan item 2.1: answers a multi-part question as a research run. The
   * worker writes the finished run into the chat (the question, then one
   * answer per part), so the answers are read back from the transcript:
   * what shows now is exactly what a reopened chat shows. */
  const answerWithResearchRun = async (
    chatId: string,
    backendId: string,
    question: string,
    effectiveModel: ModelId
  ) => {
    const created = await createResearchRun(backendId, question)
    setActiveRun(created)
    setRunConnection('connected')
    // Followed by its numbered events: a dropped connection is retried, a
    // missed event is recovered from a fresh snapshot, and a late, older
    // snapshot never replaces a newer one (V20).
    const finished = await followResearchRun(
      created.runId,
      { fetchRun: getResearchRun, fetchEvents: listResearchRunEvents },
      { onUpdate: setActiveRun, onConnection: setRunConnection }
    ).finally(() => setRunConnection('connected'))
    const note = (text: string) =>
      appendAssistantMessage(chatId, {
        role: 'assistant', model: effectiveModel, text, facts: null, citations: [], note: null,
      })
    if (finished === null) {
      note("This is taking longer than expected. It's still running — its answers will appear in this chat when it finishes.")
      return
    }
    if (finished.state === 'CANCELED') return
    const partCount = finished.steps.filter((s) =>
      RESEARCH_RUN_ANSWER_OPERATORS.has(s.operator)
    ).length
    if (partCount === 0) {
      note(planRejectedText(finished.reasonCode))
      return
    }
    // Exactly the messages this run wrote, by id - never "the last N" of the
    // chat, which another tab or a later answer could have added to (V20).
    const ids =
      writtenMessageIds(finished, []) ??
      writtenMessageIds(finished, (await listResearchRunEvents(finished.runId, 0)).events)
    const detail = await getChat(backendId)
    const byId = new Map(detail.messages.map((m) => [m.id, m]))
    const written = ids?.map((id) => byId.get(id)) ?? []
    if (!ids || written.length !== partCount || written.some((m) => m === undefined)) {
      note('The research run finished, but its answers could not be loaded. Reopen this chat to see them.')
      return
    }
    setChats((prev) =>
      prev.map((c) =>
        c.id === chatId
          ? {
              ...c,
              messages: [
                ...c.messages,
                ...written.map((m) => ({ ...toDisplayMessage(m!), model: effectiveModel })),
              ],
            }
          : c
      )
    )
  }

  const send = (text?: string, assetOverride?: TaggedAsset | null, targetChatId?: string) => {
    const currentAsset = assetOverride !== undefined ? assetOverride : taggedAsset
    let content = (text ?? draft).trim()
    if (!content && currentAsset) {
      content = `Provide institutional analysis, market drivers, and authoritative evidence for ${currentAsset.name} (${currentAsset.symbol}).`
    }
    if (!content || thinking) return

    // Quota gating check for monthly verified research runs
    const quota = checkLimit('verified_research_runs_per_month')
    if (quota.isExceeded) {
      toast.error(
        `Monthly research allowance reached (${quota.current} / ${quota.max} runs). Upgrade your plan to run unlimited institutional queries.`
      )
      handleOpenPricing()
      return
    }

    const chatId = targetChatId ?? activeId
    const before = chats.find((c) => c.id === chatId)
    const isFirstMessage = !before || before.messages.length === 0
    // Use the chat's current model or fallback to active picker selection
    const effectiveModel = before?.model ?? model

    setDraft('')
    setAttachments([])
    setThinking(true)

    const chatTitle = currentAsset
      ? `${currentAsset.symbol}: ${content.slice(0, 30)}`
      : content.slice(0, 40)

    setChats((prev) =>
      prev.map((c) =>
        c.id === chatId
          ? {
              ...c,
              // First message becomes the chat title in the sidebar.
              title: c.messages.length === 0 ? chatTitle : c.title,
              model: effectiveModel,
              hasMessages: true,
              messages: [...c.messages, { role: 'user', text: content, taggedAsset: currentAsset }],
            }
          : c
      )
    )

    if (USE_MOCK) {
      // Placeholder latency so the typing indicator is visible.
      setTimeout(() => {
        appendAssistantMessage(chatId, {
          role: 'assistant', model: effectiveModel, ...buildReply(content, currentAsset),
        })
        setThinking(false)
      }, 750)
      return
    }

    void (async () => {
      try {
        let backendId = before?.backendId
        if (!backendId) {
          const created = await createChat(
            effectiveModel,
            isFirstMessage ? chatTitle : before?.title,
            before?.projectId ?? null
          )
          backendId = created.id
          setChats((prev) =>
            prev.map((c) => (c.id === chatId ? { ...c, backendId, model: effectiveModel } : c))
          )
        }

        const wireQuery = currentAsset
          ? `[Context: Tagged Asset ${currentAsset.name} (${currentAsset.symbol}), Asset Class: ${currentAsset.assetClass || 'SOVEREIGN'}, Authoritative Source: ${currentAsset.source || 'Primary Market'}]. Query: ${content}`
          : content

        if (!currentAsset && isMultiPartQuestion(content)) {
          await answerWithResearchRun(chatId, backendId, content, effectiveModel)
          return
        }

        const job = await postResearchJob(backendId, wireQuery, effectiveModel)
        setActiveJobId(job.jobId)
        const finished = await pollResearchJobToCompletion(job.jobId)

        if (finished.status === 'CANCELED') {
          // The user asked to stop - nothing to show, not an error. The
          // worker guarantees no half-written reply exists to display even
          // if the cancel arrived mid-composition (UAT gap-analysis G15).
          return
        }
        if (finished.status === 'FAILED') {
          appendAssistantMessage(chatId, {
            role: 'assistant',
            model: effectiveModel,
            text: finished.error ?? 'Something went wrong composing this answer.',
            facts: null,
            citations: [],
            note: null,
          })
          return
        }
        const answer = finished.result
        if (!answer) return // COMPLETED always carries a result; defensive only
        appendAssistantMessage(chatId, {
          role: 'assistant',
          model: effectiveModel,
          text: answer.text,
          facts: answer.facts,
          citations: answer.citations,
          note: answer.note,
          messageId: answer.messageId,
        })
      } catch (err) {
        if (err instanceof DOMException && err.name === 'AbortError') {
          appendAssistantMessage(chatId, {
            role: 'assistant',
            model: effectiveModel,
            text: '_Research generation stopped by user._',
            facts: null,
            citations: [],
            note: null,
          })
          return
        }
        if (err instanceof ApiError && err.code === 'UNAUTHENTICATED') {
          navigate('/login', { replace: true })
          return
        }
        appendAssistantMessage(chatId, {
          role: 'assistant',
          model: effectiveModel,
          text: errorMessageFor(err),
          facts: null,
          citations: [],
          note: null,
        })
      } finally {
        setActiveJobId(null)
        setActiveRun(null)
        setThinking(false)
      }
    })()
  }

  // UAT gap-analysis G15: a real server-side cancel, not just hiding the
  // spinner. request_cancel is idempotent and safe to call even if the
  // job has already finished by the time this reaches the backend - the
  // worker's own cooperative check (and the compose/commit rollback it
  // guards) is what actually prevents a half-written reply from appearing,
  // this button only asks for that to happen.
  const cancelActiveResearch = () => {
    if (activeRun) {
      // Cancels at once server-side; the poll then sees CANCELED, and a
      // canceled run writes nothing to the chat.
      void cancelResearchRun(activeRun.runId).catch(() => {})
      return
    }
    if (!activeJobId) return
    void cancelResearchJob(activeJobId).catch(() => {
      // Best-effort: pollResearchJobToCompletion's own loop will still
      // resolve the job to whatever its real final state turns out to be.
    })
  }

  const startChat = (projectId: string | null = null, asset: TaggedAsset | null = null): ChatRecord => {
    const c = newChat(projectId)
    setChats((prev) => [c, ...prev])
    setActiveId(c.id)
    setDraft('')
    setAttachments([])
    if (asset !== undefined) {
      setTaggedAsset(asset)
    }
    navigateToView('research')
    return c
  }

  const handleStartResearch = (assetOrQuery?: string | TaggedAsset, prompt?: string) => {
    navigateToView('research')

    let targetAsset: TaggedAsset | null = null
    let queryText = prompt ? prompt.trim() : ''

    if (typeof assetOrQuery === 'object' && assetOrQuery !== null) {
      targetAsset = assetOrQuery
    } else if (typeof assetOrQuery === 'string' && assetOrQuery.trim()) {
      const q = assetOrQuery.trim()
      const qLower = q.toLowerCase()
      // Check if q matches any known market asset
      const matched = GLOBAL_MARKET_ASSETS.find(
        (a) =>
          a.symbol.toLowerCase() === qLower ||
          a.name.toLowerCase() === qLower ||
          a.symbol.toLowerCase().replace(/[^a-z0-9]/g, '') === qLower.replace(/[^a-z0-9]/g, '')
      )

      if (matched) {
        targetAsset = {
          symbol: matched.symbol,
          name: matched.name,
          assetClass: matched.assetClass,
          price: matched.price,
          change: matched.change,
          pctChange: matched.pctChange,
          direction: matched.direction,
          source: matched.source,
        }
      } else {
        const isTickerLike = !q.includes(' ') || q.split(/\s+/).length <= 2
        if (isTickerLike) {
          const upper = q.toUpperCase()
          const knownNames: Record<string, string> = {
            BSE: 'Bombay Stock Exchange (BSE)',
            NSE: 'National Stock Exchange of India (NSE)',
            SENSEX: 'S&P BSE SENSEX Index',
            NIFTY: 'NIFTY 50 Benchmark Index',
            RELIANCE: 'Reliance Industries Ltd.',
            TCS: 'Tata Consultancy Services Ltd.',
            INFY: 'Infosys Ltd.',
            HDFCBANK: 'HDFC Bank Ltd.',
            TSLA: 'Tesla, Inc.',
            GOOG: 'Alphabet Inc.',
            META: 'Meta Platforms, Inc.',
            BARC: 'Barclays PLC',
            BP: 'BP p.l.c.',
            DMO: 'UK Debt Management Office',
            BOE: 'Bank of England',
          }
          targetAsset = {
            symbol: upper,
            name: knownNames[upper] || `${upper} Market Instrument`,
            assetClass: 'MARKET',
            source: 'Primary Market',
          }
        }
      }
      queryText = queryText || q
    }

    const newSession = startChat(null, targetAsset)

    if (queryText) {
      setDraft(queryText)
      send(queryText, targetAsset, newSession.id)
    } else {
      setDraft('')
    }
  }

  // Creating a project drops you straight into an empty chat inside it. The
  // project itself — unlike a chat — is created on the backend immediately,
  // since an empty project is still meaningful and needs to survive a reload.
  const addProject = async (name: string): Promise<string> => {
    const project = await apiCreateProject(name)
    setProjects((prev) => [...prev, { id: project.id, name: project.name }])
    startChat(project.id)
    return project.id
  }

  /** Deletes every real chat and project this account has, then starts a
   * single empty draft. Genuinely permanent now that chats and projects are
   * backend-persisted rather than a local cache. */
  const clearWorkspace = () => {
    const chatIds = chats.filter((c) => c.backendId).map((c) => c.backendId!)
    const projectIds = projects.map((p) => p.id)
    const fresh = newChat()
    setChats([fresh])
    setProjects([])
    setActiveId(fresh.id)
    setDraft('')
    setAttachments([])
    void Promise.all([
      ...chatIds.map((id) => apiDeleteChat(id).catch(() => {})),
      ...projectIds.map((id) => apiDeleteProject(id).catch(() => {})),
    ])
    toast.success('Workspace cleared permanently')
  }

  /** Downloads everything this account has, pulling down any chat whose
   * transcript hasn't been opened (and so isn't loaded) yet. */
  const exportWorkspace = async () => {
    const started = chats.filter((c) => c.hasMessages)
    const full = await Promise.all(
      started.map(async (c) => {
        if (c.messagesLoaded || !c.backendId) return c
        try {
          const detail = await getChat(c.backendId)
          return { ...c, messages: detail.messages.map(toDisplayMessage) }
        } catch {
          return c
        }
      })
    )
    const payload = {
      exportedAt: new Date().toISOString(),
      projects,
      chats: full.map((c) => ({
        id: c.backendId ?? c.id,
        title: c.title,
        projectId: c.projectId,
        messages: c.messages,
      })),
    }
    const blob = new Blob([JSON.stringify(payload, null, 2)], {
      type: 'application/json',
    })
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = `talvrin-workspace-${new Date().toISOString().slice(0, 10)}.json`
    a.click()
    URL.revokeObjectURL(url)
    toast.success('Workspace exported successfully')
  }

  /** Move a chat into a project, or back out to the flat history (`null`). */
  const moveChat = (chatId: string, projectId: string | null) => {
    const target = chats.find((c) => c.id === chatId)
    const previousProjectId = target?.projectId ?? null
    setChats((prev) => prev.map((c) => (c.id === chatId ? { ...c, projectId } : c)))
    if (!target?.backendId) return
    void patchChat(target.backendId, { projectId }).catch(() => {
      setChats((prev) =>
        prev.map((c) => (c.id === chatId ? { ...c, projectId: previousProjectId } : c))
      )
      toast.error("Couldn't move that chat. Please try again.")
    })
  }

  const renameChat = (chatId: string, title: string) => {
    const target = chats.find((c) => c.id === chatId)
    const previousTitle = target?.title
    setChats((prev) => prev.map((c) => (c.id === chatId ? { ...c, title } : c)))
    if (!target?.backendId) return
    void patchChat(target.backendId, { title }).catch(() => {
      setChats((prev) =>
        prev.map((c) =>
          c.id === chatId && previousTitle !== undefined ? { ...c, title: previousTitle } : c
        )
      )
      toast.error("Couldn't rename that chat. Please try again.")
    })
  }

  const deleteChat = (chatId: string) => {
    const target = chats.find((c) => c.id === chatId)
    const previousChats = chats
    const previousActiveId = activeId
    const next = chats.filter((c) => c.id !== chatId)
    // The app always needs somewhere to type, so never leave zero chats.
    if (next.length === 0) {
      const fresh = newChat()
      setChats([fresh])
      setActiveId(fresh.id)
    } else {
      setChats(next)
      if (chatId === activeId) setActiveId(next[0].id)
    }
    if (!target?.backendId) return
    void apiDeleteChat(target.backendId).catch(() => {
      setChats(previousChats)
      setActiveId(previousActiveId)
      toast.error("Couldn't delete that chat. Please try again.")
    })
  }

  const renameProject = (projectId: string, name: string) => {
    const previousName = projects.find((p) => p.id === projectId)?.name
    setProjects((prev) => prev.map((p) => (p.id === projectId ? { ...p, name } : p)))
    void patchProject(projectId, name).catch(() => {
      setProjects((prev) =>
        prev.map((p) => (p.id === projectId && previousName ? { ...p, name: previousName } : p))
      )
      toast.error("Couldn't rename that project. Please try again.")
    })
  }

  /** Deleting a project keeps its chats — they fall back to the flat history. */
  const deleteProject = (projectId: string) => {
    const previousProjects = projects
    const previousChats = chats
    setProjects((prev) => prev.filter((p) => p.id !== projectId))
    setChats((prev) =>
      prev.map((c) => (c.projectId === projectId ? { ...c, projectId: null } : c))
    )
    void apiDeleteProject(projectId).catch(() => {
      setProjects(previousProjects)
      setChats(previousChats)
      toast.error("Couldn't delete that project. Please try again.")
    })
  }

  return (
    <div className="relative flex h-full overflow-hidden bg-background">
      {/* Painted first so the sidebar's backdrop-filter samples it. */}
      <div aria-hidden className="app-ambient" />
      
      <a
        href="#main-content"
        onClick={(e) => {
          e.preventDefault()
          document.getElementById('main-content')?.focus()
        }}
        className="sr-only focus:not-sr-only focus:fixed focus:left-3 focus:top-3 focus:z-[100] focus:rounded-lg focus:bg-primary focus:px-3 focus:py-2 focus:text-[13px] focus:font-medium focus:text-primary-foreground"
      >
        Skip to main content
      </a>
      <div role="status" aria-live="polite" className="sr-only">
        {announcement}
      </div>
      <Toaster position="top-center" theme={theme === 'dark' ? 'dark' : 'light'} closeButton richColors />
      {shareChatId && (
        <ShareDialog chatId={shareChatId} onClose={() => setShareChatId(null)} />
      )}

      <Sidebar
        collapsed={collapsed}
        chats={chats}
        projects={projects}
        activeId={activeId}
        onSelect={selectChat}
        onNew={(projectId) => {
          startChat(projectId ?? null)
        }}
        onNewProject={addProject}
        onMoveChat={moveChat}
        onRenameChat={renameChat}
        onDeleteChat={deleteChat}
        onRenameProject={renameProject}
        onDeleteProject={deleteProject}
        onCollapse={() => setCollapsed(true)}
        onExpand={() => setCollapsed(false)}
        onOpenHome={() => navigateToView('home')}
        activeNav={currentView}
        onOpenMarkets={() => navigateToView('markets')}
        onOpenWatchlists={() => navigateToView('watchlists')}
        onOpenSaved={() => navigateToView('saved')}
        onOpenCompare={() => navigateToView('compare')}
        onOpenSettings={() => navigateToView('settings')}
        onOpenMonitoring={() => navigateToView('monitoring')}
        onOpenSearch={() => setShowSearch(true)}
        onOpenPricing={handleOpenPricing}
        onOpenGuides={(topicId) => {
          setGuidesTopicId(topicId || null)
          setShowGuides(true)
        }}
        mobileOpen={mobileNavOpen}
        onMobileClose={() => setMobileNavOpen(false)}
      />

      <main id="main-content" tabIndex={-1} className="relative flex min-w-0 flex-1 flex-col overflow-hidden focus:outline-none">
        {/* Mobile-only top bar: the sidebar is off-canvas below `lg`, so this
            is the only way to reach it once a chat is open. Hidden on
            desktop, where the sidebar is already a permanent column. */}
        <div className="flex shrink-0 items-center gap-1 border-b border-border/60 px-2 py-2 lg:hidden">
          <button
            onClick={() => setMobileNavOpen(true)}
            aria-label="Open sidebar"
            className="grid h-9 w-9 shrink-0 place-items-center rounded-lg text-muted-foreground transition-colors hover:bg-accent hover:text-foreground"
          >
            <PanelLeft className="h-[18px] w-[18px]" />
          </button>
          <img src={wordmarkOnDark} alt="Talvrin" className="brand-on-dark ml-1 h-[22px] w-auto" />
          <img src={wordmarkOnLight} alt="Talvrin" className="brand-on-light ml-1 h-[22px] w-auto" />
        </div>

        {/* Sized against what's left after the mobile top bar above, not the
            whole of `main` — each branch below fills this via its own
            flex-1/h-full, and without this wrapper that percentage would
            resolve against main's full height and overflow by the bar's
            height under `overflow-hidden`. */}
        <div key={currentView} className="flex min-h-0 flex-1 flex-col view-transition">
        {showSettings ? (
          <SettingsPage
            onBack={handleGoBack}
            theme={theme}
            onThemeChange={setTheme}
            stats={{
              chats: chats.filter((c) => c.hasMessages).length,
              projects: projects.length,
              messages: chats.reduce((n, c) => n + c.messages.length, 0),
            }}
            onClearWorkspace={clearWorkspace}
            onExportWorkspace={exportWorkspace}
            initialSection={settingsInitialSection}
          />
        ) : showMonitoring ? (
          <MonitoringPage
            onBack={() => {
              setMonitoringInitialSymbol(null)
              handleGoBack()
            }}
            initialRuleSymbol={monitoringInitialSymbol}
            onOpenPricing={handleOpenPricing}
          />
        ) : showMarkets ? (
          <MarketsPage
            initialSymbol={marketsInitialSymbol}
            onBack={handleGoBack}
            onStartResearch={handleStartResearch}
            onOpenPricing={handleOpenPricing}
            onOpenMonitoringForRule={(symbol) => {
              setMarketsInitialSymbol(null)
              setMonitoringInitialSymbol(symbol)
              navigateToView('monitoring')
            }}
            onOpenWatchlists={() => {
              setMarketsInitialSymbol(null)
              navigateToView('watchlists')
            }}
          />
        ) : showSaved ? (
          <SavedResearchPage
            onBack={handleGoBack}
            onOpenChat={(chatId) => {
              setActiveId(chatId)
              navigateToView('research')
            }}
          />
        ) : showWatchlists ? (
          <WatchlistsPage
            onBack={handleGoBack}
            onStartResearch={handleStartResearch}
            onOpenMonitoringForRule={(symbol) => {
              setMonitoringInitialSymbol(symbol)
              navigateToView('monitoring')
            }}
            onOpenPricing={handleOpenPricing}
          />
        ) : showCompare ? (
          <ComparisonPage
            onBackToHome={handleGoBack}
            onOpenMonitoringForRule={(symbol) => {
              setMonitoringInitialSymbol(symbol)
              navigateToView('monitoring')
            }}
            onOpenGuides={(topicId) => {
              setGuidesTopicId(topicId || null)
              setShowGuides(true)
            }}
            onOpenPricing={handleOpenPricing}
          />
        ) : showHome ? (
          <HomeDashboard
            chats={chats.filter((c) => c.hasMessages)}
            onSelectChat={(chatId) => {
              setActiveId(chatId)
              navigateToView('research')
            }}
            onSearch={(query) => {
              handleStartResearch(query)
            }}
            onStartResearch={() => {
              setTaggedAsset(null)
              startChat(null, null)
            }}
            onOpenMonitoring={() => {
              navigateToView('monitoring')
            }}
            onOpenWatchlists={() => {
              navigateToView('watchlists')
            }}
            onOpenMarkets={(symbol) => {
              setMarketsInitialSymbol(symbol ?? null)
              navigateToView('markets')
            }}
            onOpenGuides={(topicId) => {
              setGuidesTopicId(topicId || null)
              setShowGuides(true)
            }}
          />
        ) : isLoadingActive ? (
          <div className="flex flex-1 flex-col items-center justify-center p-8">
            <div className="flex flex-col items-center gap-3">
              <div className="h-6 w-6 institutional-spinner" />
              <div className="text-[12.5px] font-medium text-foreground tracking-tight">Syncing conversation state…</div>
              <div className="text-[11px] text-muted-foreground">Verifying canonical bitemporal fact record</div>
            </div>
            {/* Shimmer placeholders */}
            <div className="w-full max-w-xl mt-8 space-y-4 opacity-50">
              <div className="h-14 rounded-xl shimmer-skeleton border border-border/40" />
              <div className="h-28 rounded-xl shimmer-skeleton border border-border/40" />
            </div>
          </div>
        ) : isEmpty ? (
          <TalvrinMoonChat
            value={draft}
            onChange={setDraft}
            onSend={(text) => send(text)}
            disabled={thinking}
            theme={theme}
            attachments={attachments}
            onAttach={(files) => setAttachments((prev) => [...prev, ...files])}
            onRemoveAttachment={(i) =>
              setAttachments((prev) => prev.filter((_, n) => n !== i))
            }
            model={model}
            onModelChange={setModel}
            taggedAsset={taggedAsset}
            onRemoveTaggedAsset={() => setTaggedAsset(null)}
            onOpenSearch={() => setShowSearch(true)}
          />
        ) : (
          <>
            {active.backendId && !USE_MOCK && (
              <div className="flex shrink-0 items-center justify-end px-4 pt-3 sm:px-6">
                <button
                  type="button"
                  onClick={() => setShareChatId(active.backendId ?? null)}
                  disabled={thinking}
                  title="Create a read-only link to this chat"
                  className="inline-flex items-center gap-1.5 rounded-lg border border-border/70 px-2.5 py-1 text-[12px] font-medium text-muted-foreground transition-colors hover:bg-accent hover:text-foreground disabled:opacity-50"
                >
                  <Share2 className="h-3.5 w-3.5" />
                  Share
                </button>
              </div>
            )}
            <div ref={scrollRef} className="flex-1 overflow-y-auto scrollbar-slim">
              <div className="mx-auto max-w-3xl px-4 pb-3 pt-6 sm:px-6 lg:pt-16">
                {active.messages.map((m, i) => (
                  <Message
                    key={i}
                    {...m}
                    isLatestAssistant={i === active.messages.length - 1 && m.role === 'assistant'}
                    onAsk={(question) => send(question)}
                    askDisabled={thinking}
                    saveable
                  />
                ))}

                {thinking && (
                  <div className="mb-7 flex items-start justify-between gap-3.5">
                    <div className="flex min-w-0 flex-1 gap-3.5">
                      <img src={brandIcon} alt="" className="h-7 w-7 shrink-0 rounded-lg" />
                      <div className="min-w-0 flex-1 pt-0.5">
                        <div className="mb-1.5 text-[13px] font-semibold">Talvrin</div>
                        {activeRun ? (
                          <>
                            <RunProgress run={activeRun} />
                            <p role="status" aria-live="polite" className="mt-1.5 text-[12px] text-amber-600 dark:text-amber-400">
                              {runConnection === 'reconnecting'
                                ? 'Connection lost - reconnecting. The research keeps running on the server.'
                                : ''}
                            </p>
                          </>
                        ) : (
                        <div className="flex gap-1.5 pt-1.5">
                          {[0, 1, 2].map((i) => (
                            <span
                              key={i}
                              className="h-1.5 w-1.5 animate-bounce rounded-full bg-muted-foreground/60"
                              style={{ animationDelay: `${i * 0.16}s` }}
                            />
                          ))}
                        </div>
                        )}
                      </div>
                    </div>
                    {(activeJobId || activeRun) && (
                      <button
                        type="button"
                        onClick={cancelActiveResearch}
                        className="shrink-0 rounded-lg border border-border/80 px-2.5 py-1 text-[11.5px] font-medium text-muted-foreground transition-colors hover:bg-accent hover:text-foreground"
                      >
                        Cancel
                      </button>
                    )}
                  </div>
                )}
              </div>
            </div>

            <Composer
              value={draft}
              onChange={setDraft}
              onSend={() => send()}
              onCancel={cancelActiveResearch}
              isGenerating={thinking}
              disabled={thinking}
              attachments={attachments}
              onAttach={(files) => setAttachments((prev) => [...prev, ...files])}
              onRemoveAttachment={(i) =>
                setAttachments((prev) => prev.filter((_, n) => n !== i))
              }
              model={active.model ?? model}
              onModelChange={(newModel) => {
                setModel(newModel)
                if (active) {
                  setChats((prev) =>
                    prev.map((c) => (c.id === active.id ? { ...c, model: newModel } : c))
                  )
                  if (active.backendId && !USE_MOCK) {
                    patchChat(active.backendId, { model: newModel }).catch(() => {
                      // Non-critical background sync
                    })
                  }
                }
              }}
              modelLocked={false}
              taggedAsset={taggedAsset}
              onRemoveTaggedAsset={() => setTaggedAsset(null)}
              onOpenSearch={() => setShowSearch(true)}
            />
          </>
        )}
        </div>
      </main>

      <SearchModal
        isOpen={showSearch}
        onClose={() => setShowSearch(false)}
        chats={chats}
        onSelectChat={(id) => {
          setShowSearch(false)
          selectChat(id)
        }}
        onStartResearch={(assetOrQuery, prompt) => {
          setShowSearch(false)
          handleStartResearch(assetOrQuery, prompt)
        }}
        onNavigate={(surface) => {
          setShowSearch(false)
          if (surface === 'new-chat') {
            startChat(null, null)
            setTaggedAsset(null)
          } else if (surface === 'home') {
            navigateToView('home')
          } else if (surface === 'markets') {
            navigateToView('markets')
          } else if (surface === 'watchlists') {
            navigateToView('watchlists')
          } else if (surface === 'monitoring') {
            navigateToView('monitoring')
          } else if (surface === 'settings') {
            navigateToView('settings')
          }
        }}
      />

      {/* Right Drawer Guides & Support Panel */}
      <GuidesPanel
        isOpen={showGuides}
        onClose={() => {
          setShowGuides(false)
          setGuidesTopicId(null)
          setGuidesTab('guides')
        }}
        initialTopicId={guidesTopicId}
        initialTab={guidesTab}
        onRunPrompt={(prompt) => {
          setDraft(prompt)
          navigateToView('home')
        }}
      />
    </div>
  )
}
