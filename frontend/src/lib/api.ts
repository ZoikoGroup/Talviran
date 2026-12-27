/**
 * Thin fetch wrapper for the real backend (P1 week 14).
 *
 * The session lives in an HttpOnly cookie the browser manages on its own —
 * this file never reads or stores a token itself (SEC-001 §41 forbids
 * exactly that). Every request sends credentials; every non-2xx response
 * becomes a typed ApiError instead of a raw Response the caller has to
 * unwrap by hand.
 */

import type { CiteKind, Freshness } from '@/data/mockReply'

export const API_BASE = import.meta.env.VITE_API_BASE_URL ?? 'http://localhost:8000'

export interface ApiValidationIssue {
  loc: (string | number)[]
  msg: string
}

export class ApiError extends Error {
  code: string
  status: number
  retryAfterSeconds?: number
  validationIssues?: ApiValidationIssue[]

  constructor(
    code: string,
    message: string,
    status: number,
    retryAfterSeconds?: number,
    validationIssues?: ApiValidationIssue[]
  ) {
    super(message)
    this.code = code
    this.status = status
    this.retryAfterSeconds = retryAfterSeconds
    this.validationIssues = validationIssues
  }
}

interface ErrorEnvelope {
  error?: {
    code?: string
    message?: string
    retry_after_seconds?: number
    details?: { errors?: ApiValidationIssue[] }
  }
}

async function apiFetch<T>(path: string, init: RequestInit = {}): Promise<T> {
  const res = await fetch(`${API_BASE}${path}`, {
    ...init,
    credentials: 'include',
    headers: { 'Content-Type': 'application/json', ...init.headers },
  })

  if (res.status === 204) return undefined as T

  const body = (await res.json().catch(() => null)) as (T & ErrorEnvelope) | null

  if (!res.ok) {
    const err = body?.error
    throw new ApiError(
      err?.code ?? 'INTERNAL_ERROR',
      err?.message ?? 'Something went wrong. Please try again.',
      res.status,
      err?.retry_after_seconds,
      err?.details?.errors
    )
  }

  return body as T
}

// ------------------------------------------------------------------- auth

export interface Principal {
  principalId: string
  accountId: string
  email: string
  totpEnabled: boolean
  /** Always resolved server-side (bug T10) - never empty. */
  name: string
}

interface PrincipalWire {
  principal_id: string
  account_id: string
  email: string
  totp_enabled?: boolean
  name?: string
}

export interface TotpSetupResponse {
  secret: string
  provisioning_uri: string
  qr_code_data_url: string
}

export interface TotpStatusResponse {
  success: boolean
  message: string
}

const toPrincipal = (p: PrincipalWire): Principal => ({
  principalId: p.principal_id,
  accountId: p.account_id,
  email: p.email,
  totpEnabled: Boolean(p.totp_enabled),
  name: p.name || p.email,
})

export const signup = (email: string, password: string): Promise<Principal> =>
  apiFetch<PrincipalWire>('/api/v1/auth/signup', {
    method: 'POST',
    body: JSON.stringify({ email, password }),
  }).then(toPrincipal)

export const login = (email: string, password: string, totpCode?: string): Promise<Principal> =>
  apiFetch<PrincipalWire>('/api/v1/auth/login', {
    method: 'POST',
    body: JSON.stringify({ email, password, totp_code: totpCode }),
  }).then(toPrincipal)

export const logout = (): Promise<void> =>
  apiFetch<void>('/api/v1/auth/logout', { method: 'POST' })

export const me = (): Promise<Principal> =>
  apiFetch<PrincipalWire>('/api/v1/auth/me').then(toPrincipal)

export const deleteAccount = (): Promise<void> =>
  apiFetch<void>('/api/v1/auth/me', { method: 'DELETE' })

export const setupTwoFactor = (): Promise<TotpSetupResponse> =>
  apiFetch<TotpSetupResponse>('/api/v1/auth/2fa/setup', { method: 'POST' })

export const enableTwoFactor = (code: string): Promise<TotpStatusResponse> =>
  apiFetch<TotpStatusResponse>('/api/v1/auth/2fa/enable', {
    method: 'POST',
    body: JSON.stringify({ code }),
  })

export const disableTwoFactor = (code: string): Promise<TotpStatusResponse> =>
  apiFetch<TotpStatusResponse>('/api/v1/auth/2fa/disable', {
    method: 'POST',
    body: JSON.stringify({ code }),
  })

/** Always resolves — the backend itself never reveals whether the address
 * has an account (SEC-001 §7.1). A thrown ApiError means the request itself
 * failed, not that the email was rejected. */
export const requestPasswordReset = (email: string): Promise<void> =>
  apiFetch<void>('/api/v1/auth/forgot-password', {
    method: 'POST',
    body: JSON.stringify({ email }),
  })

/** Throws ApiError('UNAUTHENTICATED') for an invalid/expired/already-used
 * link, or ApiError('VALIDATION_ERROR') for a password Supabase rejects.
 * On success the backend has already set the new HttpOnly session cookie —
 * callers still need AuthContext.refresh() to pick that up client-side. */
export const resetPassword = (accessToken: string, newPassword: string): Promise<Principal> =>
  apiFetch<PrincipalWire>('/api/v1/auth/reset-password', {
    method: 'POST',
    body: JSON.stringify({ access_token: accessToken, new_password: newPassword }),
  }).then(toPrincipal)

/** Settings → Security → Change password, for the signed-in user. Throws
 * ApiError('UNAUTHENTICATED') for a wrong current password, or
 * ApiError('VALIDATION_ERROR') for a new password Supabase rejects. */
export const changePassword = (currentPassword: string, newPassword: string): Promise<void> =>
  apiFetch<void>('/api/v1/auth/change-password', {
    method: 'POST',
    body: JSON.stringify({ current_password: currentPassword, new_password: newPassword }),
  })

/** Settings → Account → Display name (bug T10) - persists server-side,
 * scoped to the signed-in principal only. */
export const updateDisplayName = (name: string): Promise<Principal> =>
  apiFetch<PrincipalWire>('/api/v1/auth/display-name', {
    method: 'PATCH',
    body: JSON.stringify({ name }),
  }).then(toPrincipal)

// ------------------------------------------------------------------- oauth (google)

export type OAuthProvider = 'google'

export const getOAuthProviders = (): Promise<Record<OAuthProvider, boolean>> =>
  apiFetch<Record<OAuthProvider, boolean>>('/api/v1/auth/oauth/providers')

/** Full-page navigation target; the backend 302s on to Supabase -> Google. */
export const oauthStartUrl = (provider: OAuthProvider): string =>
  `${API_BASE}/api/v1/auth/oauth/${provider}/start`

/** Swaps the Supabase access token from the redirect fragment for our own
 * HttpOnly session cookie. Throws ApiError('PRECONDITION_FAILED','2FA_REQUIRED'). */
export const exchangeOAuthToken = (accessToken: string, totpCode?: string): Promise<Principal> =>
  apiFetch<PrincipalWire>('/api/v1/auth/oauth/session', {
    method: 'POST',
    body: JSON.stringify({ access_token: accessToken, totp_code: totpCode }),
  }).then(toPrincipal)

// ------------------------------------------------------------------- onboarding

export interface OnboardingStatus {
  completed: boolean
  full_name: string | null
  email: string
  organization_name: string | null
}

export interface OnboardingPayload {
  full_name: string
  job_title?: string
  organization_name?: string
  organization_type: string
  team_size: string
  country_code: string
  timezone: string
  asset_classes: string[]
  regions: string[]
  use_cases: string[]
  starter_tickers: string[]
  default_model: 'talvrin-go' | 'talvrin-pro'
  alert_email_opt_in: boolean
  product_updates_opt_in: boolean
  acknowledged_not_advice: boolean
}

export const getOnboardingStatus = (): Promise<OnboardingStatus> =>
  apiFetch<OnboardingStatus>('/api/v1/onboarding')

export const completeOnboarding = (body: OnboardingPayload): Promise<OnboardingStatus> =>
  apiFetch<OnboardingStatus>('/api/v1/onboarding', {
    method: 'PUT',
    body: JSON.stringify(body),
  })

// ------------------------------------------------------------------- chats

interface ChatWire {
  id: string
  title: string | null
  model: string
  project_id: string | null
  created_at: string
  last_message_at: string
  corrected_answers?: number
}

export interface ChatSummary {
  id: string
  title: string | null
  model: string
  projectId: string | null
  createdAt: string
  lastMessageAt: string
  correctedAnswers: number
}

const toChatSummary = (c: ChatWire): ChatSummary => ({
  id: c.id,
  title: c.title,
  model: c.model,
  projectId: c.project_id,
  createdAt: c.created_at,
  lastMessageAt: c.last_message_at,
  correctedAnswers: c.corrected_answers ?? 0,
})

export const createChat = (
  model: string,
  title?: string,
  projectId?: string | null
): Promise<ChatSummary> =>
  apiFetch<ChatWire>('/api/v1/chats', {
    method: 'POST',
    body: JSON.stringify({ model, title, project_id: projectId ?? undefined }),
  }).then(toChatSummary)

/** Every real conversation the signed-in account owns — scoped server-side
 * by the session cookie and RLS, so this never needs an account id. */
export const listChats = (): Promise<ChatSummary[]> =>
  apiFetch<ChatWire[]>('/api/v1/chats').then((rows) => rows.map(toChatSummary))

/** Plan item 2.3: shown beside a saved answer a material correction
 * reached. The answer itself is never rewritten. Values are null when a
 * source behind the corrected figure does not allow display. */
export interface CorrectionNotice {
  correctedAt: string
  label: string
  oldValue: string | null
  newValue: string | null
  explanation: string | null
  recalculations: { label: string; status: 'RECALCULATED' | 'UNCHANGED' | 'PENDING' | 'NEEDS_REVIEW' | 'REVIEWED' }[]
}

interface CorrectionNoticeWire {
  corrected_at: string
  label: string
  old_value: string | null
  new_value: string | null
  explanation: string | null
  recalculations: CorrectionNotice['recalculations']
}

const toCorrectionNotice = (w: CorrectionNoticeWire): CorrectionNotice => ({
  correctedAt: w.corrected_at,
  label: w.label,
  oldValue: w.old_value,
  newValue: w.new_value,
  explanation: w.explanation,
  recalculations: w.recalculations,
})

export interface ChatMessageWire {
  id: string
  seq: number
  role: string
  content: string
  createdAt: string
  correction?: CorrectionNotice | null
}

export interface ChatDetail extends ChatSummary {
  messages: ChatMessageWire[]
}

interface ChatDetailWire extends ChatWire {
  messages: {
    id: string
    seq: number
    role: string
    content: string
    created_at: string
    correction?: CorrectionNoticeWire | null
  }[]
}

/** Full message history for one chat. Fetched lazily — only when a chat is
 * actually opened, not for every row the sidebar lists. */
export const getChat = (chatId: string): Promise<ChatDetail> =>
  apiFetch<ChatDetailWire>(`/api/v1/chats/${chatId}`).then((c) => ({
    ...toChatSummary(c),
    messages: c.messages.map((m) => ({
      id: m.id,
      seq: m.seq,
      role: m.role,
      content: m.content,
      createdAt: m.created_at,
      correction: m.correction ? toCorrectionNotice(m.correction) : null,
    })),
  }))

export const patchChat = (
  chatId: string,
  patch: { title?: string; projectId?: string | null; model?: string }
): Promise<void> =>
  apiFetch<void>(`/api/v1/chats/${chatId}`, {
    method: 'PATCH',
    body: JSON.stringify({
      ...(patch.title !== undefined ? { title: patch.title } : {}),
      ...(patch.model !== undefined ? { model: patch.model } : {}),
      // `undefined` (omitted) means "leave the project alone"; `null` means
      // "remove from its project" — the backend distinguishes the two by
      // whether the key is present at all, not by its value.
      ...(patch.projectId !== undefined ? { project_id: patch.projectId } : {}),
    }),
  })

export const deleteChat = (chatId: string): Promise<void> =>
  apiFetch<void>(`/api/v1/chats/${chatId}`, { method: 'DELETE' })

// ------------------------------------------------------------------- shares

export interface CreatedShare {
  id: string
  /** Returned once, at creation. The server keeps only its hash. */
  token: string
  expiresAt: string | null
  /** Answers the link will not show, because a source they cite does not
   * allow sharing. Rechecked every time the link is opened. */
  withheldAnswers: number
}

export interface ShareSummary {
  id: string
  createdAt: string
  expiresAt: string | null
}

export interface SharedChat {
  title: string | null
  createdAt: string
  messages: ChatMessageWire[]
}

/** The link a viewer opens. Built from the current origin, so it points at
 * whichever Talvrin deployment the owner is using. */
export const shareUrl = (token: string): string =>
  `${window.location.origin}/shared/${encodeURIComponent(token)}`

export const createShare = (chatId: string, expiresAt?: string | null): Promise<CreatedShare> =>
  apiFetch<{ id: string; token: string; expires_at: string | null; withheld_answers?: number }>(
    `/api/v1/chats/${chatId}/share`,
    { method: 'POST', body: JSON.stringify({ expires_at: expiresAt ?? null }) }
  ).then((s) => ({
    id: s.id,
    token: s.token,
    expiresAt: s.expires_at,
    withheldAnswers: s.withheld_answers ?? 0,
  }))

export const listShares = (chatId: string): Promise<ShareSummary[]> =>
  apiFetch<{ id: string; created_at: string; expires_at: string | null }[]>(
    `/api/v1/chats/${chatId}/shares`
  ).then((rows) => rows.map((r) => ({ id: r.id, createdAt: r.created_at, expiresAt: r.expires_at })))

export const revokeShare = (shareId: string): Promise<void> =>
  apiFetch<void>(`/api/v1/shares/${shareId}`, { method: 'DELETE' })

/** Public: works signed out. Sends no session on purpose. */
export const getSharedChat = async (token: string): Promise<SharedChat> => {
  const res = await fetch(`${API_BASE}/api/v1/shared/${encodeURIComponent(token)}`, {
    credentials: 'omit',
  })
  const body = await res.json().catch(() => null)
  if (!res.ok) {
    throw new ApiError(
      body?.error?.code ?? 'INTERNAL_ERROR',
      body?.error?.message ?? 'This link could not be opened.',
      res.status
    )
  }
  return {
    title: body.title,
    createdAt: body.created_at,
    messages: (body.messages as { id: string; seq: number; role: string; content: string; created_at: string }[]).map(
      (m) => ({ id: m.id, seq: m.seq, role: m.role, content: m.content, createdAt: m.created_at })
    ),
  }
}

export interface ExportPermission {
  permitted: boolean
  reason: string | null
}

/** Asked at the moment of export, never cached: a source's rights can be
 * withdrawn between the answer and the export. A permitted dossier counts
 * against the plan's monthly dossier exports; a facts-table CSV does not. */
export const getExportPermission = (
  messageId: string,
  purpose: 'dossier' | 'csv' = 'dossier',
): Promise<ExportPermission> =>
  apiFetch<{ permitted: boolean; reason: string | null }>(
    `/api/v1/research/${messageId}/export-permission?purpose=${purpose}`,
    { cache: 'no-store' },
  ).then((r) => ({ permitted: r.permitted, reason: r.reason }))

// ----------------------------------------------------------------- projects

interface ProjectWire {
  id: string
  name: string
  created_at: string
}

export interface ProjectSummary {
  id: string
  name: string
  createdAt: string
}

const toProjectSummary = (p: ProjectWire): ProjectSummary => ({
  id: p.id,
  name: p.name,
  createdAt: p.created_at,
})

export const listProjects = (): Promise<ProjectSummary[]> =>
  apiFetch<ProjectWire[]>('/api/v1/projects').then((rows) => rows.map(toProjectSummary))

export const createProject = (name: string): Promise<ProjectSummary> =>
  apiFetch<ProjectWire>('/api/v1/projects', {
    method: 'POST',
    body: JSON.stringify({ name }),
  }).then(toProjectSummary)

export const patchProject = (projectId: string, name: string): Promise<void> =>
  apiFetch<void>(`/api/v1/projects/${projectId}`, {
    method: 'PATCH',
    body: JSON.stringify({ name }),
  })

export const deleteProject = (projectId: string): Promise<void> =>
  apiFetch<void>(`/api/v1/projects/${projectId}`, { method: 'DELETE' })

// ---------------------------------------------------------------- research

export interface ResearchCitation {
  label: string
  meta?: string
  pill: Freshness
  kind: CiteKind
  url?: string
}

export interface ResearchFacts {
  title: string
  rows: [string, string][]
}

export interface ResearchAnswer {
  requestId: string
  generatedAt: string
  evidenceBundleId: string | null
  allowedOutputType: string
  messageId: string
  text: string
  facts: ResearchFacts | null
  citations: ResearchCitation[]
  note: string | null
}

interface ResearchWire {
  request_id: string
  generated_at: string
  evidence_bundle_id: string | null
  allowed_output_type: string
  message_id: string
  text: string
  facts: { title: string; rows: [string, string][] } | null
  citations: { label: string; meta: string | null; pill: string; kind: string; url: string | null }[]
  note: string | null
}

// ------------------------------------------------------------ research jobs

/** UAT gap-analysis G15 - the async, cancellable counterpart to
 * postResearch. "queued"/"running" are states this app can actually show
 * accurately (and cancel for real) while a request is in flight, instead
 * of an opaque loading spinner on an open connection. */
export type ResearchJobStatus =
  | 'QUEUED'
  | 'RUNNING'
  | 'COMPLETED'
  | 'FAILED'
  | 'CANCEL_REQUESTED'
  | 'CANCELED'

export interface ResearchJob {
  jobId: string
  status: ResearchJobStatus
  conversationId: string
  result: ResearchAnswer | null
  error: string | null
}

interface ResearchJobWire {
  job_id: string
  status: ResearchJobStatus
  conversation_id: string
  created_at: string
  started_at: string | null
  completed_at: string | null
  result: ResearchWire | null
  error: string | null
}

function fromResearchJobWire(r: ResearchJobWire): ResearchJob {
  return {
    jobId: r.job_id,
    status: r.status,
    conversationId: r.conversation_id,
    result: r.result
      ? {
          requestId: r.result.request_id,
          generatedAt: r.result.generated_at,
          evidenceBundleId: r.result.evidence_bundle_id,
          allowedOutputType: r.result.allowed_output_type,
          messageId: r.result.message_id,
          text: r.result.text,
          facts: r.result.facts,
          citations: r.result.citations.map((c) => ({
            label: c.label,
            meta: c.meta ?? undefined,
            pill: c.pill as Freshness,
            kind: c.kind as CiteKind,
            url: c.url ?? undefined,
          })),
          note: r.result.note,
        }
      : null,
    error: r.error,
  }
}

export const postResearchJob = (
  conversationId: string,
  query: string,
  model?: string
): Promise<ResearchJob> =>
  apiFetch<ResearchJobWire>('/api/v1/research/jobs', {
    method: 'POST',
    headers: { 'Idempotency-Key': crypto.randomUUID() },
    body: JSON.stringify({
      conversation_id: conversationId,
      query,
      ...(model ? { model } : {}),
    }),
  }).then(fromResearchJobWire)

export const getResearchJob = (jobId: string): Promise<ResearchJob> =>
  apiFetch<ResearchJobWire>(`/api/v1/research/jobs/${jobId}`).then(fromResearchJobWire)

export const cancelResearchJob = (jobId: string): Promise<ResearchJob> =>
  apiFetch<ResearchJobWire>(`/api/v1/research/jobs/${jobId}/cancel`, { method: 'POST' }).then(
    fromResearchJobWire
  )

// ------------------------------------------------------------ research runs

/** Plan item 2.1: a question with several parts runs as a research run, a
 * fixed plan of checked steps (one per part, then a publication check).
 * The worker writes the finished run into the chat as ordinary messages,
 * so the chat reloads its transcript when a run ends. */
export type ResearchRunState =
  | 'RECEIVED'
  | 'QUEUED'
  | 'RUNNING'
  | 'PUBLISHED'
  | 'PARTIAL'
  | 'FAILED'
  | 'CANCELED'

export const RESEARCH_RUN_TERMINAL: ReadonlySet<ResearchRunState> = new Set([
  'PUBLISHED',
  'PARTIAL',
  'FAILED',
  'CANCELED',
])

/** Steps whose result is an answer shown in the chat (one per part of
 * the question); mirrors research/runs/operators.py ANSWER_OPERATORS. */
export const RESEARCH_RUN_ANSWER_OPERATORS: ReadonlySet<string> = new Set([
  'retrieve_evidence',
  'calculate_metric',
  'compare_series',
  'run_scenario',
])

export type ResearchRunStepState =
  | 'PENDING'
  | 'READY'
  | 'LEASED'
  | 'SUCCEEDED'
  | 'FAILED'
  | 'BLOCKED'
  | 'CANCELED'

export interface ResearchRunStep {
  key: string
  operator: string
  state: ResearchRunStepState
  attempts: number
  reasonCode: string | null
  /** The part of the question this step answers; null for the check step. */
  question: string | null
}

export interface ResearchRun {
  runId: string
  conversationId: string
  state: ResearchRunState
  reasonCode: string | null
  steps: ResearchRunStep[]
  /** The run's newest event number; a snapshot with a lower one is older. */
  lastEventSeq: number
  /** Once finished with a result: the chat message written for each part,
   * in order (null where none was). Null before then, and for a FAILED run,
   * which keeps them in its finish event instead. */
  messageIds: (string | null)[] | null
}

interface ResearchRunWire {
  run_id: string
  conversation_id: string
  state: ResearchRunState
  reason_code: string | null
  steps: {
    key: string
    operator: string
    state: ResearchRunStepState
    attempts: number
    reason_code: string | null
    question: string | null
  }[]
  last_event_seq: number
  result: { parts?: { message_id?: string | null }[] } | null
}

function fromResearchRunWire(r: ResearchRunWire): ResearchRun {
  return {
    runId: r.run_id,
    conversationId: r.conversation_id,
    state: r.state,
    reasonCode: r.reason_code,
    steps: r.steps.map((s) => ({
      key: s.key,
      operator: s.operator,
      state: s.state,
      attempts: s.attempts,
      reasonCode: s.reason_code,
      question: s.question,
    })),
    lastEventSeq: r.last_event_seq,
    messageIds: r.result?.parts ? r.result.parts.map((p) => p.message_id ?? null) : null,
  }
}

export const createResearchRun = (conversationId: string, question: string): Promise<ResearchRun> =>
  apiFetch<ResearchRunWire>('/api/v1/research/runs', {
    method: 'POST',
    headers: { 'Idempotency-Key': crypto.randomUUID() },
    body: JSON.stringify({ conversation_id: conversationId, question }),
  }).then(fromResearchRunWire)

export const getResearchRun = (runId: string): Promise<ResearchRun> =>
  apiFetch<ResearchRunWire>(`/api/v1/research/runs/${runId}`).then(fromResearchRunWire)

export interface ResearchRunEvent {
  seq: number
  kind: string
  detail: Record<string, unknown> | null
}

export interface ResearchRunEventPage {
  state: ResearchRunState
  lastEventSeq: number
  events: ResearchRunEvent[]
}

/** A run's numbered events after `after` (plan item 2.1; V20 reconnection). */
export const listResearchRunEvents = (runId: string, after: number): Promise<ResearchRunEventPage> =>
  apiFetch<{
    state: ResearchRunState
    last_event_seq: number
    events: { seq: number; kind: string; detail: Record<string, unknown> | null }[]
  }>(`/api/v1/research/runs/${runId}/events?after=${after}&limit=500`).then((r) => ({
    state: r.state,
    lastEventSeq: r.last_event_seq,
    events: r.events.map((e) => ({ seq: e.seq, kind: e.kind, detail: e.detail })),
  }))

export const cancelResearchRun = (runId: string): Promise<ResearchRun> =>
  apiFetch<ResearchRunWire>(`/api/v1/research/runs/${runId}/cancel`, { method: 'POST' }).then(
    fromResearchRunWire
  )

// --------------------------------------------------------- research evidence

export interface EvidenceItem {
  kind: string
  subjectType: string | null
  metricId: string | null
  value: Record<string, unknown> | null
  basis: string | null
  /** When Talvrin came to hold this exact value (knowledge/ingestion time) -
   * never the real-world date/period it describes (see effectiveTime). */
  asOf: string | null
  /** The real-world market date/period this value describes - can differ
   * from asOf (an ingestion lag, or a historical reconstruction). */
  effectiveTime: string | null
  /** Plain publisher/computation attribution, e.g. "Bank of England" or
   * "Talvrin calculation (gilt_price_yield_v1 v1)" - never a raw
   * rights-profile code or policy-engine identifier. */
  source: string | null
  /** Plain-language summary of what may be done with this fact beyond
   * viewing it (export/redistribution/AI-composed use) - null when no
   * governing rights profile could be resolved at all. */
  permittedUse: string | null
  /** Which sources currently disagree about this fact and what each says -
   * null when nothing disputes it. */
  sourceConflict: string | null
}

export interface EvidenceDetail {
  evidenceBundleId: string | null
  purposeType: string | null
  status: string | null
  items: EvidenceItem[]
}

interface EvidenceWire {
  evidence_bundle_id: string | null
  purpose_type: string | null
  status: string | null
  items: {
    kind: string
    subject_type: string | null
    metric_id: string | null
    value: Record<string, unknown> | null
    basis: string | null
    as_of: string | null
    effective_time: string | null
    source: string | null
    permitted_use: string | null
    source_conflict?: string | null
  }[]
}

export const getResearchEvidence = (messageId: string): Promise<EvidenceDetail> =>
  apiFetch<EvidenceWire>(`/api/v1/research/${messageId}/evidence`).then((r) => ({
    evidenceBundleId: r.evidence_bundle_id,
    purposeType: r.purpose_type,
    status: r.status,
    items: r.items.map((i) => ({
      kind: i.kind,
      subjectType: i.subject_type,
      metricId: i.metric_id,
      value: i.value,
      basis: i.basis,
      asOf: i.as_of,
      effectiveTime: i.effective_time,
      source: i.source,
      permittedUse: i.permitted_use,
      sourceConflict: i.source_conflict ?? null,
    })),
  }))

// -------------------------------------------------------------- monitoring

// The only two watchable metrics today (monitoring/rule_engine.py's own
// SCALAR_VALUE_KEYS/CALCULATION_SCALAR_VALUE_KEYS) - a rule for anything
// else is rejected server-side, so the picker only ever offers these two.
export const WATCHABLE_METRICS = [
  {
    id: 'UK_GILT_NOMINAL_SPOT_CURVE',
    label: 'UK gilt nominal spot curve (yield at a tenor)',
    needs: 'tenor' as const,
  },
  {
    id: 'EQUITY_EOD_PRICE',
    label: 'Equity EOD / Realtime price (by ticker or ISIN)',
    needs: 'ticker' as const,
  },
  {
    id: 'MODEL_IMPLIED_CLEAN_PRICE',
    label: 'Model-implied clean price (an instrument, by ISIN)',
    needs: 'isin' as const,
  },
] as const

export type WatchableMetricId = (typeof WATCHABLE_METRICS)[number]['id']

interface PageWire<T> {
  items: T[]
  next_cursor: string | null
  has_more: boolean
}

export interface Page<T> {
  items: T[]
  nextCursor: string | null
  hasMore: boolean
}

interface RuleWire {
  id: string
  status: string
  subject_type: string
  subject_id: string
  metric_id: string
  predicate: string
  threshold_value: string
  rearm_threshold: string | null
  debounce_seconds: number
  notify_email: string | null
  effective_from: string
  created_at: string
  coverage_state?: string | null
  last_evaluated_at?: string | null
}

export interface Rule {
  id: string
  status: string
  subjectType: string
  subjectId: string
  metricId: string
  predicate: string
  thresholdValue: string
  rearmThreshold: string | null
  debounceSeconds: number
  notifyEmail: string | null
  effectiveFrom: string
  createdAt: string
  /** HEALTHY, AT_RISK, LAPSED or SUSPENDED; null until first evaluated. */
  coverageState: string | null
  lastEvaluatedAt: string | null
}

const toRule = (r: RuleWire): Rule => ({
  id: r.id,
  status: r.status,
  subjectType: r.subject_type,
  subjectId: r.subject_id,
  metricId: r.metric_id,
  predicate: r.predicate,
  thresholdValue: r.threshold_value,
  rearmThreshold: r.rearm_threshold,
  debounceSeconds: r.debounce_seconds,
  notifyEmail: r.notify_email,
  effectiveFrom: r.effective_from,
  createdAt: r.created_at,
  coverageState: r.coverage_state ?? null,
  lastEvaluatedAt: r.last_evaluated_at ?? null,
})

export interface CreateRuleInput {
  metricId: WatchableMetricId
  predicate: 'CROSSES_ABOVE' | 'CROSSES_BELOW'
  thresholdValue: string
  instrumentIsin?: string
  instrumentTicker?: string
  tenorYears?: string
  rearmThreshold?: string
  debounceSeconds?: number
  notifyEmail?: string
}

export const createRule = (input: CreateRuleInput): Promise<Rule> =>
  apiFetch<RuleWire>('/api/v1/monitoring-rules', {
    method: 'POST',
    body: JSON.stringify({
      metric_id: input.metricId,
      predicate: input.predicate,
      threshold_value: input.thresholdValue,
      instrument_isin: input.instrumentIsin ?? null,
      instrument_ticker: input.instrumentTicker ?? null,
      tenor_years: input.tenorYears ?? null,
      rearm_threshold: input.rearmThreshold ?? null,
      debounce_seconds: input.debounceSeconds ?? 0,
      notify_email: input.notifyEmail ?? null,
    }),
  }).then(toRule)

export const listRules = (cursor?: string): Promise<Page<Rule>> =>
  apiFetch<PageWire<RuleWire>>(
    `/api/v1/monitoring-rules${cursor ? `?cursor=${encodeURIComponent(cursor)}` : ''}`
  ).then((p) => ({
    items: p.items.map(toRule),
    nextCursor: p.next_cursor,
    hasMore: p.has_more,
  }))


export interface MonitoringHealth {
  /** RUNNING, STOPPED or NEVER_RAN - read from the evaluator's heartbeat. */
  evaluator: string
  lastHeartbeatAt: string | null
}

export const getMonitoringHealth = (): Promise<MonitoringHealth> =>
  apiFetch<{ evaluator: string; last_heartbeat_at: string | null }>(
    '/api/v1/monitoring-rules/health'
  ).then((h) => ({ evaluator: h.evaluator, lastHeartbeatAt: h.last_heartbeat_at }))

export const deleteRule = (ruleId: string): Promise<void> =>
  apiFetch<void>(`/api/v1/monitoring-rules/${encodeURIComponent(ruleId)}`, {
    method: 'DELETE',
  })
interface AlertWire {
  id: string
  rule_id: string
  rule_version_id: string
  evaluation_id: string
  alert_type: string
  subject_id: string
  metric_id: string
  observed_value: string
  threshold_value: string
  knowledge_time: string
  evidence_bundle_id: string | null
  status: string
  created_at: string
  email_delivery?: string | null
  email_attempts?: number
  reassessment_correction_id?: string | null
  corrected_value?: string | null
  correction_explanation?: string | null
}

export interface Alert {
  id: string
  ruleId: string
  alertType: string
  subjectId: string
  metricId: string
  observedValue: string
  thresholdValue: string
  knowledgeTime: string
  status: string
  createdAt: string
  /** null when no email applies; DELIVERED, RETRYING or DEAD_LETTER. */
  emailDelivery: string | null
  emailAttempts: number
  /** Set when the value behind this alert was later corrected. */
  correctionId: string | null
  correctedValue: string | null
  correctionExplanation: string | null
}

const toAlert = (a: AlertWire): Alert => ({
  id: a.id,
  ruleId: a.rule_id,
  alertType: a.alert_type,
  subjectId: a.subject_id,
  metricId: a.metric_id,
  observedValue: a.observed_value,
  thresholdValue: a.threshold_value,
  knowledgeTime: a.knowledge_time,
  status: a.status,
  createdAt: a.created_at,
  emailDelivery: a.email_delivery ?? null,
  emailAttempts: a.email_attempts ?? 0,
  correctionId: a.reassessment_correction_id ?? null,
  correctedValue: a.corrected_value ?? null,
  correctionExplanation: a.correction_explanation ?? null,
})

export const listAlerts = (cursor?: string): Promise<Page<Alert>> =>
  apiFetch<PageWire<AlertWire>>(
    `/api/v1/alerts${cursor ? `?cursor=${encodeURIComponent(cursor)}` : ''}`
  ).then((p) => ({
    items: p.items.map(toAlert),
    nextCursor: p.next_cursor,
    hasMore: p.has_more,
  }))

// dispatchTriggeredAlert/TriggerAlertPayload used to live here, calling
// POST /api/v1/alerts/trigger - a caller-controlled email dispatcher with
// no verification against any real Alert/MonitoringRule row, removed from
// the backend alongside this, its only caller (MonitoringPage.tsx's
// client-side crossing-detection). See backend/app/modules/api/v1/alerts.py
// (2026-11-10 UAT gap analysis G11 remediation).

// ------------------------------------------------------------------- watchlists

export interface WatchlistItem {
  id: string
  watchlistId: string
  symbol: string
  name: string
  assetClass: string
  instrumentId?: string | null
  sortOrder: number
  createdAt: string
}

export interface Watchlist {
  id: string
  name: string
  description?: string | null
  isDefault: boolean
  /** One of the lists every account is given; not counted in the plan's quota. */
  isStarter: boolean
  createdAt: string
  updatedAt: string
  items: WatchlistItem[]
}

interface WatchlistItemWire {
  id: string
  watchlist_id: string
  symbol: string
  name: string
  asset_class: string
  instrument_id: string | null
  sort_order: number
  created_at: string
}

interface WatchlistWire {
  id: string
  name: string
  description: string | null
  is_default: boolean
  is_starter?: boolean
  created_at: string
  updated_at: string
  items: WatchlistItemWire[]
}

const toWatchlistItem = (w: WatchlistItemWire): WatchlistItem => ({
  id: w.id,
  watchlistId: w.watchlist_id,
  symbol: w.symbol,
  name: w.name,
  assetClass: w.asset_class,
  instrumentId: w.instrument_id,
  sortOrder: w.sort_order,
  createdAt: w.created_at,
})

const toWatchlist = (w: WatchlistWire): Watchlist => ({
  id: w.id,
  name: w.name,
  description: w.description,
  isDefault: w.is_default,
  isStarter: w.is_starter ?? false,
  createdAt: w.created_at,
  updatedAt: w.updated_at,
  items: (w.items || []).map(toWatchlistItem),
})

export const listWatchlists = (): Promise<Watchlist[]> =>
  apiFetch<WatchlistWire[]>('/api/v1/watchlists').then((arr) => arr.map(toWatchlist))

export const createWatchlist = (data: {
  name: string
  description?: string
  isDefault?: boolean
  items?: Array<{ symbol: string; name: string; assetClass: string; instrumentId?: string }>
}): Promise<Watchlist> =>
  apiFetch<WatchlistWire>('/api/v1/watchlists', {
    method: 'POST',
    body: JSON.stringify({
      name: data.name,
      description: data.description ?? null,
      is_default: data.isDefault ?? false,
      items: (data.items || []).map((it) => ({
        symbol: it.symbol,
        name: it.name,
        asset_class: it.assetClass,
        instrument_id: it.instrumentId ?? null,
      })),
    }),
  }).then(toWatchlist)

export const deleteWatchlist = (id: string): Promise<void> =>
  apiFetch<void>(`/api/v1/watchlists/${id}`, { method: 'DELETE' })

export const addWatchlistItem = (
  watchlistId: string,
  item: { symbol: string; name: string; assetClass: string; instrumentId?: string }
): Promise<WatchlistItem> =>
  apiFetch<WatchlistItemWire>(`/api/v1/watchlists/${watchlistId}/items`, {
    method: 'POST',
    body: JSON.stringify({
      symbol: item.symbol,
      name: item.name,
      asset_class: item.assetClass,
      instrument_id: item.instrumentId ?? null,
    }),
  }).then(toWatchlistItem)

export const removeWatchlistItem = (watchlistId: string, itemId: string): Promise<void> =>
  apiFetch<void>(`/api/v1/watchlists/${watchlistId}/items/${itemId}`, {
    method: 'DELETE',
  })

// ------------------------------------------------------------------- reference instruments

export interface ReferenceInstrument {
  id: string
  issuerId: string
  instrumentType: string
  name: string
  currencyCode: string
  status: string
}

interface InstrumentWire {
  id: string
  issuer_id: string
  instrument_type: string
  name: string
  currency_code: string
  status: string
}

// ------------------------------------------------------------------- live equity quotes

export interface EquityQuote {
  ticker: string
  available: boolean
  name: string | null
  closePrice: string | null
  currencyCode: string | null
  asOf: string | null
  freshness: string | null
  source: string | null
}

interface EquityQuoteWire {
  ticker: string
  available: boolean
  name: string | null
  close_price: string | null
  currency_code: string | null
  as_of: string | null
  freshness: string | null
  source: string | null
}

/** Reads the same accepted_fact chat's equity-price answers already read
 * (EQUITY_EOD_PRICE) - never calls Twelve Data live itself (there is no
 * scheduler; ingestion is a manual backend script), so this is a plain,
 * cheap read with no rate-limit concern of its own. `tickers` are plain
 * symbols ("BP") or exchange-qualified ones ("NYSE:BP"); the backend
 * resolves them as chat does and echoes each one back as sent. */
export const getEquityQuotes = (tickers: string[]): Promise<EquityQuote[]> =>
  apiFetch<EquityQuoteWire[]>(
    `/api/v1/market/quotes?tickers=${encodeURIComponent(tickers.join(','))}`
  ).then((rows) =>
    rows.map((r) => ({
      ticker: r.ticker,
      available: r.available,
      name: r.name,
      closePrice: r.close_price,
      currencyCode: r.currency_code,
      asOf: r.as_of,
      freshness: r.freshness,
      source: r.source,
    }))
  )

// ------------------------------------------------------------------- benchmarks

export interface BenchmarkQuote {
  symbol: string
  available: boolean
  value: string | null
  displayValue: string | null
  unit: string | null
  asOf: string | null
  freshness: string | null
  source: string | null
  change: string | null
  direction: 'up' | 'down' | 'flat' | null
}

interface BenchmarkQuoteWire {
  symbol: string
  available: boolean
  value: string | null
  display_value: string | null
  unit: string | null
  as_of: string | null
  freshness: string | null
  source: string | null
  change: string | null
  direction: 'up' | 'down' | 'flat' | null
}

/** The gilt and Treasury curve points and GBP/USD that the Markets catalog
 * lists as live, keyed by catalog symbol ("UK 10Y Gilt"), from the same
 * facts Home's tickers and chat read. `displayValue` and `change` are
 * already formatted by the backend, the one spelling every page shows. */
export const getBenchmarkQuotes = (): Promise<BenchmarkQuote[]> =>
  apiFetch<BenchmarkQuoteWire[]>('/api/v1/market/benchmarks').then((rows) =>
    rows.map((r) => ({
      symbol: r.symbol,
      available: r.available,
      value: r.value,
      displayValue: r.display_value,
      unit: r.unit,
      asOf: r.as_of,
      freshness: r.freshness,
      source: r.source,
      change: r.change,
      direction: r.direction,
    }))
  )

// ------------------------------------------------------------------- series

export interface SeriesPoint {
  date: string
  value: string
}

export interface MarketSeries {
  key: string
  available: boolean
  unit: string | null
  currencyCode: string | null
  source: string | null
  points: SeriesPoint[]
}

interface MarketSeriesWire {
  key: string
  available: boolean
  unit: string | null
  currency_code: string | null
  source: string | null
  points: SeriesPoint[]
}

/** Daily history from the same facts chat and the quote overlays read.
 * `keys` are benchmark symbols ("UK 10Y Gilt") or exchange tickers
 * ("NASDAQ:AAPL"); a day with no fact is absent, never filled in. */
export const getMarketSeries = (keys: string[], days: number): Promise<MarketSeries[]> =>
  apiFetch<MarketSeriesWire[]>(
    `/api/v1/market/series?keys=${encodeURIComponent(keys.join(','))}&days=${days}`
  ).then((rows) =>
    rows.map((r) => ({
      key: r.key,
      available: r.available,
      unit: r.unit,
      currencyCode: r.currency_code,
      source: r.source,
      points: r.points,
    }))
  )

export const listInstruments = (cursor?: string): Promise<Page<ReferenceInstrument>> =>
  apiFetch<PageWire<InstrumentWire>>(
    `/api/v1/instruments${cursor ? `?cursor=${encodeURIComponent(cursor)}` : ''}`
  ).then((p) => ({
    items: p.items.map((i) => ({
      id: i.id,
      issuerId: i.issuer_id,
      instrumentType: i.instrument_type,
      name: i.name,
      currencyCode: i.currency_code,
      status: i.status,
    })),
    nextCursor: p.next_cursor,
    hasMore: p.has_more,
  }))

// ------------------------------------------------------------------- live provider auto-sync

export interface SyncedAssetRecord {
  symbol: string
  name: string
  asset_class: string
  price: string
  source: string
  freshness: string
  bitemporal_status: string
}

export interface SyncResponse {
  status: string
  provider: string
  synced_at: string
  total_synced: number
  assets: SyncedAssetRecord[]
}

export const triggerExternalSync = (provider = 'all', limit = 50): Promise<SyncResponse> =>
  apiFetch<SyncResponse>('/api/v1/sync/trigger', {
    method: 'POST',
    body: JSON.stringify({ provider, limit }),
  })

export const getLiveSyncedAssets = (): Promise<SyncedAssetRecord[]> =>
  apiFetch<SyncedAssetRecord[]>('/api/v1/sync/live-feed')

// ------------------------------------------------------------------- dashboard overview

export interface DashboardTicker {
  title: string
  value: string
  change: string
  is_up: boolean
  is_bps: boolean
  sparkline: number[]
}

export interface DashboardAlert {
  id: string
  title: string
  time_ago: string
  status: string
  metric_id: string
}

export interface DashboardEconomicEvent {
  date: string
  time: string
  flag: string
  code: string
  event: string
}

export interface DashboardWatchlistSummary {
  id: string
  title: string
  detail: string
  change: string
  is_up: boolean
}

export interface DashboardOverviewResponse {
  tickers: DashboardTicker[]
  alerts: DashboardAlert[]
  economic_calendar: DashboardEconomicEvent[]
  watchlists: DashboardWatchlistSummary[]
  as_of: string
}

export const getDashboardOverview = (): Promise<DashboardOverviewResponse> =>
  apiFetch<DashboardOverviewResponse>('/api/v1/dashboard/overview')

// ------------------------------------------------------------------- support & data tickets

export interface CreateSupportTicketPayload {
  category: 'data_discrepancy' | 'calculation_error' | 'missing_instrument' | 'platform_glitch' | 'general_inquiry'
  severity?: 'critical_data_error' | 'standard' | 'low'
  subject: string
  description: string
  contact_email?: string
  instrument_symbol?: string
  evidence_bundle_id?: string
  chat_id?: string
  reported_figure?: string
  expected_figure?: string
}

export interface SupportTicketResult {
  ticket_id: string
  status: string
  category: string
  severity: string
  created_at: string
  reference_code: string
  message: string
}

export const submitSupportTicket = (
  payload: CreateSupportTicketPayload
): Promise<SupportTicketResult> =>
  apiFetch<SupportTicketResult>('/api/v1/support/tickets', {
    method: 'POST',
    body: JSON.stringify(payload),
  })

// ------------------------------------------------------------------- commercial & entitlements

export type PlanTier = 'explorer' | 'research' | 'professional' | 'teams' | 'enterprise'
export type BillingCadence = 'monthly' | 'annual'

export interface QuotaLimits {
  watchlists: number | 'unlimited'
  active_monitoring_rules: number | 'unlimited'
  verified_research_runs_per_month: number | 'unlimited'
  evidence_dossier_exports_per_month: number | 'unlimited'
  filing_history_years: number | 'unlimited'
  tick_level_realtime: boolean
  team_workspaces: boolean
  seat_count: number
}

export interface AccountUsage {
  watchlists_count: number
  active_rules_count: number
  research_runs_this_month: number
  evidence_exports_this_month: number
}

export interface AccountEntitlement {
  account_id: string
  account_name?: string | null
  plan_tier: PlanTier
  billing_cadence: BillingCadence
  is_active: boolean
  current_period_end: string
  cancel_at_period_end?: boolean
  seat_count: number
  stripe_customer_id?: string | null
  stripe_subscription_id?: string | null
  stripe_configured?: boolean
  quotas: QuotaLimits
  usage: AccountUsage
}

export interface PlanDefinition {
  id: PlanTier
  name: string
  badge: string
  tagline: string
  seats_included: number
  monthly_price_usd: number
  annual_price_per_month_usd: number
  annual_total_usd: number
  annual_savings_percent: number
  is_popular?: boolean
  limits: QuotaLimits
  included_features: string[]
}

export interface CheckoutSessionPayload {
  plan_tier: PlanTier
  billing_cadence?: BillingCadence
  additional_seats?: number
  success_url?: string
  cancel_url?: string
}

export interface CheckoutSessionResult {
  session_id: string
  checkout_url: string
  plan_tier: PlanTier
  billing_cadence: BillingCadence
  total_amount_usd: number
}

export const getAccountEntitlement = (): Promise<AccountEntitlement> =>
  apiFetch<AccountEntitlement>('/api/v1/commercial/entitlement')

export const getCommercialPlans = (): Promise<PlanDefinition[]> =>
  apiFetch<PlanDefinition[]>('/api/v1/commercial/plans')

export const startCheckoutSession = (
  payload: CheckoutSessionPayload
): Promise<CheckoutSessionResult> =>
  apiFetch<CheckoutSessionResult>('/api/v1/commercial/checkout', {
    method: 'POST',
    body: JSON.stringify(payload),
  })

export const getBillingPortalSession = (): Promise<{ portal_url: string }> =>
  apiFetch<{ portal_url: string }>('/api/v1/commercial/portal', {
    method: 'POST',
  })

export const updateAccountPlan = (payload: {
  plan_tier: PlanTier
  billing_cadence?: BillingCadence
  additional_seats?: number
}): Promise<AccountEntitlement> =>
  apiFetch<AccountEntitlement>('/api/v1/commercial/plan', {
    method: 'PATCH',
    body: JSON.stringify(payload),
  })

export interface InvoiceRecord {
  id: string
  invoice_number?: string
  amount_paid_usd: number
  currency: string
  status: string
  created_at: string
  period_start?: string
  period_end?: string
  hosted_invoice_url?: string
  invoice_pdf?: string
  description?: string
}

export interface CancelSubscriptionResult {
  success: boolean
  message: string
  plan_tier: PlanTier
  effective_date: string
  cancel_at_period_end: boolean
  retained_access: string
}

export const getAccountInvoices = (): Promise<InvoiceRecord[]> =>
  apiFetch<InvoiceRecord[]>('/api/v1/commercial/invoices')

export const cancelSubscriptionApi = (): Promise<CancelSubscriptionResult> =>
  apiFetch<CancelSubscriptionResult>('/api/v1/commercial/cancel', {
    method: 'POST',
  })

// ------------------------------------------------------------------- organization & team

export interface MemberRecord {
  id: string
  email: string
  role: 'admin' | 'analyst' | 'viewer'
  status: string
  created_at: string
  is_current_user: boolean
}

export interface InvitationRecord {
  id: string
  email: string
  role: 'admin' | 'analyst' | 'viewer'
  status: string
  created_at: string
  expires_at: string
  invite_url?: string
}

export interface OrganizationOverview {
  account_id: string
  account_name: string
  plan_tier: string
  seat_count: number
  used_seats: number
  available_seats: number
  can_invite: boolean
  members: MemberRecord[]
  invitations: InvitationRecord[]
}

export const getOrganizationOverview = (): Promise<OrganizationOverview> =>
  apiFetch<OrganizationOverview>('/api/v1/organization')

export const createInvitation = (payload: {
  email: string
  role: 'admin' | 'analyst' | 'viewer'
}): Promise<InvitationRecord> =>
  apiFetch<InvitationRecord>('/api/v1/organization/invitations', {
    method: 'POST',
    body: JSON.stringify(payload),
  })

export const revokeInvitation = (invitationId: string): Promise<void> =>
  apiFetch<void>(`/api/v1/organization/invitations/${invitationId}`, {
    method: 'DELETE',
  })

export const updateMemberRole = (
  memberId: string,
  role: 'admin' | 'analyst' | 'viewer'
): Promise<MemberRecord> =>
  apiFetch<MemberRecord>(`/api/v1/organization/members/${memberId}/role`, {
    method: 'PATCH',
    body: JSON.stringify({ role }),
  })

export const removeMember = (memberId: string): Promise<void> =>
  apiFetch<void>(`/api/v1/organization/members/${memberId}`, {
    method: 'DELETE',
  })

export interface InvitationDetails {
  account_name: string
  email: string
  role: string
  status: string
  is_valid: boolean
}

export const getInvitationDetails = (token: string): Promise<InvitationDetails> =>
  apiFetch<InvitationDetails>(`/api/v1/organization/join/${token}/details`)

export const acceptInvitation = (payload: {
  token: string
  password: string
}): Promise<MemberRecord> =>
  apiFetch<MemberRecord>('/api/v1/organization/join/accept', {
    method: 'POST',
    body: JSON.stringify(payload),
  })



// ------------------------------------------------------------ saved hypotheses

/** A hypothesis the user saved from a chat answer (plan item 2.4). Each
 * market-data refresh re-tests it; evidenceChangedAt is when a re-test
 * first found different evidence. An outcome is NOT_DISPLAYABLE while a
 * source behind it does not allow display. */
export interface SavedHypothesis {
  id: string
  proposition: string
  messageId: string | null
  seriesLabel: string | null
  start: string
  end: string
  savedOutcome: string
  currentOutcome: string
  evidenceChangedAt: string | null
  lastCheckedAt: string | null
  createdAt: string
}

interface SavedHypothesisWire {
  id: string
  proposition: string
  message_id: string | null
  series_label: string | null
  start: string
  end: string
  saved_outcome: string
  current_outcome: string
  evidence_changed_at: string | null
  last_checked_at: string | null
  created_at: string
}

const toSavedHypothesis = (w: SavedHypothesisWire): SavedHypothesis => ({
  id: w.id,
  proposition: w.proposition,
  messageId: w.message_id,
  seriesLabel: w.series_label,
  start: w.start,
  end: w.end,
  savedOutcome: w.saved_outcome,
  currentOutcome: w.current_outcome,
  evidenceChangedAt: w.evidence_changed_at,
  lastCheckedAt: w.last_checked_at,
  createdAt: w.created_at,
})

export const listSavedHypotheses = (): Promise<SavedHypothesis[]> =>
  apiFetch<SavedHypothesisWire[]>('/api/v1/hypotheses').then((rows) => rows.map(toSavedHypothesis))

// ---------------------------------------------------------- saved research

/** Plan item 2.6: how a saved answer was being looked at. A closed set - the
 * backend refuses any other field. */
export interface SavedResearchView {
  panel: 'answer' | 'facts' | 'evidence'
  sort_column?: string | null
  sort_direction?: 'asc' | 'desc' | null
  row_filter?: string | null
  units?: '%' | 'bp' | null
  comparison_start?: string | null
  comparison_end?: string | null
  scenario_result_id?: string | null
}

export interface SavedResearch {
  id: string
  conversationId: string
  messageId: string
  question: string | null
  answeredAt: string
  /** Quoted back in If-Match when changing the view or adding a revision. */
  version: number
  revisionOfId: string | null
  /** A later answer saved as a revision: offered beside this one, never shown in its place. */
  newerRevisionId: string | null
  corrected: boolean
  createdAt: string
  updatedAt: string
}

export interface SavedResearchDetail extends SavedResearch {
  /** The saved answer exactly as stored, or the withheld text when a source no longer allows display. */
  answer: string
  displayable: boolean
  view: SavedResearchView
  correction: CorrectionNotice | null
}

interface SavedResearchWire {
  id: string
  conversation_id: string
  message_id: string
  question: string | null
  answered_at: string
  version: number
  revision_of_id: string | null
  newer_revision_id: string | null
  corrected: boolean
  created_at: string
  updated_at: string
}

interface SavedResearchDetailWire extends SavedResearchWire {
  answer: string
  displayable: boolean
  view: SavedResearchView
  correction: CorrectionNoticeWire | null
}

const toSavedResearch = (w: SavedResearchWire): SavedResearch => ({
  id: w.id,
  conversationId: w.conversation_id,
  messageId: w.message_id,
  question: w.question,
  answeredAt: w.answered_at,
  version: w.version,
  revisionOfId: w.revision_of_id,
  newerRevisionId: w.newer_revision_id,
  corrected: w.corrected,
  createdAt: w.created_at,
  updatedAt: w.updated_at,
})

const toSavedResearchDetail = (w: SavedResearchDetailWire): SavedResearchDetail => ({
  ...toSavedResearch(w),
  answer: w.answer,
  displayable: w.displayable,
  view: w.view,
  correction: w.correction ? toCorrectionNotice(w.correction) : null,
})

export const listSavedResearch = (): Promise<SavedResearch[]> =>
  apiFetch<SavedResearchWire[]>('/api/v1/research/saved').then((rows) => rows.map(toSavedResearch))

/** Saving the same answer twice returns the item already saved. */
export const saveResearch = (
  messageId: string,
  view: SavedResearchView = { panel: 'answer' }
): Promise<SavedResearch> =>
  apiFetch<SavedResearchWire>('/api/v1/research/saved', {
    method: 'POST',
    body: JSON.stringify({ message_id: messageId, view }),
  }).then(toSavedResearch)

export const getSavedResearch = (id: string): Promise<SavedResearchDetail> =>
  apiFetch<SavedResearchDetailWire>(`/api/v1/research/saved/${encodeURIComponent(id)}`).then(
    toSavedResearchDetail
  )

/** Throws ApiError with status 412 when someone changed it since `version`. */
export const updateSavedResearchView = (
  id: string,
  view: SavedResearchView,
  version: number
): Promise<SavedResearchDetail> =>
  apiFetch<SavedResearchDetailWire>(`/api/v1/research/saved/${encodeURIComponent(id)}/view`, {
    method: 'PUT',
    body: JSON.stringify(view),
    headers: { 'If-Match': `"${version}"` },
  }).then(toSavedResearchDetail)

export interface SavedResearchExport extends SavedResearchDetail {
  /** The evidence bundle behind the answer; null when it cites none. */
  evidenceBundleId: string | null
  /** When the server authorized this export (ISO-8601 UTC). */
  exportedAt: string
}

interface SavedResearchExportWire extends SavedResearchDetailWire {
  evidence_bundle_id: string | null
  exported_at: string
}

/**
 * Everything an export of one saved item prints, bound to `version` - the
 * version on screen (V38). Rights are rechecked by the server now. Throws
 * ApiError 412 if the item changed since (nothing is exported; reopen and
 * export again) and 403 if a source no longer allows export. Never cached.
 */
export const exportSavedResearch = (id: string, version: number): Promise<SavedResearchExport> =>
  apiFetch<SavedResearchExportWire>(`/api/v1/research/saved/${encodeURIComponent(id)}/export`, {
    cache: 'no-store',
    headers: { 'If-Match': `"${version}"` },
  }).then((w) => ({
    ...toSavedResearchDetail(w),
    evidenceBundleId: w.evidence_bundle_id,
    exportedAt: w.exported_at,
  }))

export const deleteSavedResearch = (id: string): Promise<void> =>
  apiFetch<void>(`/api/v1/research/saved/${encodeURIComponent(id)}`, { method: 'DELETE' })

export const saveHypothesis = (messageId: string): Promise<SavedHypothesis> =>
  apiFetch<SavedHypothesisWire>('/api/v1/hypotheses', {
    method: 'POST',
    body: JSON.stringify({ message_id: messageId }),
  }).then(toSavedHypothesis)

export const deleteSavedHypothesis = (id: string): Promise<void> =>
  apiFetch<void>(`/api/v1/hypotheses/${encodeURIComponent(id)}`, { method: 'DELETE' })
