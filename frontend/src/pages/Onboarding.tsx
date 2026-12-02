import React, { useEffect, useMemo, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { AlertCircle, ArrowLeft, ArrowRight, Check, Loader2, X } from 'lucide-react'
import { useAuth } from '@/auth/AuthContext'
import { ApiError, completeOnboarding, getOnboardingStatus, type OnboardingPayload } from '@/lib/api'

/**
 * Post-signup onboarding. Every question maps to something the platform
 * uses: country -> jurisdiction policy (policy.pdp), org/team size -> plan
 * & seats, coverage -> dashboard/watchlist defaults, timezone -> alerts.
 * No risk-tolerance / suitability questions: Talvrin never gives advice.
 */

const ORG_TYPES: [string, string][] = [
  ['asset_manager', 'Asset manager'],
  ['hedge_fund', 'Hedge fund'],
  ['bank', 'Bank / broker-dealer'],
  ['insurance_pension', 'Insurance / pension'],
  ['wealth_management', 'Wealth management'],
  ['corporate_treasury', 'Corporate treasury'],
  ['research_consultancy', 'Research / consultancy'],
  ['academic', 'University / academic'],
  ['media', 'Media / journalism'],
  ['public_sector', 'Public sector / regulator'],
  ['individual', 'Individual (no organisation)'],
  ['other', 'Other'],
]
const TEAM_SIZES = ['1', '2-10', '11-50', '51-200', '201+']
const COUNTRIES: [string, string][] = [
  ['GB', 'United Kingdom'], ['US', 'United States'], ['IN', 'India'], ['IE', 'Ireland'],
  ['DE', 'Germany'], ['FR', 'France'], ['NL', 'Netherlands'], ['CH', 'Switzerland'],
  ['SG', 'Singapore'], ['HK', 'Hong Kong'], ['AE', 'United Arab Emirates'], ['JP', 'Japan'],
  ['AU', 'Australia'], ['CA', 'Canada'], ['ZA', 'South Africa'], ['OT', 'Other'],
]
const ASSET_CLASSES: [string, string, string][] = [
  ['uk_gilts', 'UK Gilts', 'DMO & Tradeweb prices'],
  ['us_treasuries', 'US Treasuries', 'Treasury securities'],
  ['yield_curves', 'Yield curves', 'BoE & US Treasury curves'],
  ['fx', 'FX', 'BoE & ECB reference rates'],
  ['macro', 'Macro', 'Rates, inflation, GDP series'],
  ['equities', 'Equities', 'Global listed equities'],
  ['ipos', 'IPOs', 'Upcoming & recent listings'],
]
const REGIONS = ['United Kingdom', 'United States', 'Europe', 'Asia-Pacific', 'India', 'Middle East', 'Emerging markets', 'Global']
const USE_CASES: [string, string][] = [
  ['market_monitoring', 'Daily market monitoring'],
  ['fixed_income_research', 'Fixed income research'],
  ['company_research', 'Company & equity research'],
  ['macro_research', 'Macro & rates analysis'],
  ['alerts', 'Price & threshold alerts'],
  ['reporting', 'Reports & evidence exports'],
  ['academic_research', 'Academic research'],
  ['learning', 'Learning about markets'],
]

const STEPS = ['About you', 'Organisation', 'Coverage', 'Preferences']

const guessCountry = (): string => {
  const region = (navigator.language.split('-')[1] ?? '').toUpperCase()
  return COUNTRIES.some(([c]) => c === region) ? region : 'GB'
}

function Chip({ on, onClick, children }: { on: boolean; onClick: () => void; children: React.ReactNode }) {
  return (
    <button
      type="button"
      onClick={onClick}
      aria-pressed={on}
      className={`flex items-center gap-1.5 rounded-xl border px-3 py-2 text-left text-xs font-medium transition ${
        on
          ? 'border-[#6046f2] bg-[#6046f2]/10 text-[#4b35d6]'
          : 'border-slate-200 bg-white text-slate-700 hover:border-slate-300'
      }`}
    >
      {on && <Check className="h-3.5 w-3.5 shrink-0" />}
      {children}
    </button>
  )
}

const inputCls =
  'w-full rounded-xl border border-slate-200 px-3 py-2 text-sm text-slate-900 placeholder:text-slate-400 focus:border-[#6046f2] focus:outline-none focus:ring-2 focus:ring-[#6046f2]/20'

function Field({ label, hint, children }: { label: string; hint?: string; children: React.ReactNode }) {
  return (
    <label className="block">
      <span className="mb-1 block text-xs font-semibold text-slate-700">{label}</span>
      {children}
      {hint && <span className="mt-1 block text-[11px] text-slate-500">{hint}</span>}
    </label>
  )
}

export default function Onboarding() {
  const { session, refresh } = useAuth()
  const navigate = useNavigate()
  const [step, setStep] = useState(0)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [tickerDraft, setTickerDraft] = useState('')

  const [form, setForm] = useState<OnboardingPayload>(() => ({
    full_name: session?.name ?? '',
    job_title: '',
    organization_name: '',
    organization_type: '',
    team_size: '1',
    country_code: guessCountry(),
    timezone: Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC',
    asset_classes: [],
    regions: [],
    use_cases: [],
    starter_tickers: [],
    default_model: 'talvrin-go',
    alert_email_opt_in: true,
    product_updates_opt_in: false,
    acknowledged_not_advice: false,
  }))

  const set = <K extends keyof OnboardingPayload>(k: K, v: OnboardingPayload[K]) =>
    setForm((f) => ({ ...f, [k]: v }))
  const toggle = (k: 'asset_classes' | 'regions' | 'use_cases', v: string) =>
    setForm((f) => ({ ...f, [k]: f[k].includes(v) ? f[k].filter((x) => x !== v) : [...f[k], v] }))

  useEffect(() => {
    getOnboardingStatus()
      .then((s) => {
        if (s.completed) navigate('/', { replace: true })
        setForm((f) => ({
          ...f,
          full_name: s.full_name ?? f.full_name,
          organization_name: s.organization_name ?? f.organization_name,
        }))
      })
      .catch(() => {})
  }, [navigate])

  const timezones = useMemo(() => {
    try {
      return (Intl as unknown as { supportedValuesOf: (k: string) => string[] }).supportedValuesOf('timeZone')
    } catch {
      return [form.timezone]
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  const stepError = (): string | null => {
    if (step === 0 && !form.full_name.trim()) return 'Please enter your name.'
    if (step === 1) {
      if (!form.organization_type) return 'Please choose an organisation type.'
      if (form.organization_type !== 'individual' && !form.organization_name?.trim())
        return 'Please enter your organisation name.'
    }
    if (step === 2 && form.asset_classes.length === 0) return 'Pick at least one asset class to follow.'
    if (step === 3 && !form.acknowledged_not_advice) return 'Please confirm the acknowledgement to continue.'
    return null
  }

  const addTicker = () => {
    const t = tickerDraft.trim().toUpperCase()
    if (t && !form.starter_tickers.includes(t) && form.starter_tickers.length < 20)
      set('starter_tickers', [...form.starter_tickers, t])
    setTickerDraft('')
  }

  const next = async () => {
    const problem = stepError()
    setError(problem)
    if (problem) return
    if (step < STEPS.length - 1) {
      setStep(step + 1)
      return
    }
    setBusy(true)
    try {
      await completeOnboarding(form)
      await refresh()
      try { sessionStorage.removeItem('talvrin_active_view') } catch {}
      navigate('/', { replace: true })
    } catch (err) {
      setError(err instanceof ApiError && err.message ? err.message : 'Could not save your details. Please try again.')
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="flex min-h-screen items-center justify-center bg-gradient-to-br from-[#070b1a] via-[#1a1450] to-[#070b1a] p-4">
      <div className="w-full max-w-xl rounded-[26px] bg-white p-6 text-slate-900 shadow-2xl sm:p-8">
        {/* Progress */}
        <div className="flex items-center gap-2">
          {STEPS.map((s, i) => (
            <div key={s} className="flex-1">
              <div className={`h-1.5 rounded-full ${i <= step ? 'bg-[#6046f2]' : 'bg-slate-200'}`} />
              <span className={`mt-1 hidden text-[10.5px] font-medium sm:block ${i === step ? 'text-[#6046f2]' : 'text-slate-400'}`}>
                {s}
              </span>
            </div>
          ))}
        </div>

        <h1 className="mt-5 text-xl font-bold tracking-tight">
          {['Welcome to Talvrin', 'Your organisation', 'What do you want to follow?', 'Final touches'][step]}
        </h1>
        <p className="mt-1 text-sm text-slate-500">
          {[
            'Tell us a little about yourself so we can set up your workspace.',
            'This sets your jurisdiction, team workspace and plan options.',
            'We use this to tailor your dashboard, watchlists and research.',
            'Set your defaults. You can change any of these later in Settings.',
          ][step]}
        </p>

        {error && (
          <div className="mt-4 flex items-start gap-1.5 rounded-xl border border-red-200 bg-red-50 p-2.5 text-xs font-medium text-red-600">
            <AlertCircle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
            <span>{error}</span>
          </div>
        )}

        <div className="mt-5 space-y-4">
          {step === 0 && (
            <>
              <Field label="Full name">
                <input className={inputCls} value={form.full_name} onChange={(e) => set('full_name', e.target.value)} autoFocus />
              </Field>
              <Field label="Job title" hint="Optional">
                <input className={inputCls} placeholder="e.g. Fixed Income Analyst" value={form.job_title} onChange={(e) => set('job_title', e.target.value)} />
              </Field>
              <Field label="Work email">
                <input className={`${inputCls} bg-slate-50 text-slate-500`} value={session?.email ?? ''} disabled />
              </Field>
            </>
          )}

          {step === 1 && (
            <>
              <Field label="Organisation type">
                <select className={inputCls} value={form.organization_type} onChange={(e) => set('organization_type', e.target.value)}>
                  <option value="">Select…</option>
                  {ORG_TYPES.map(([v, l]) => <option key={v} value={v}>{l}</option>)}
                </select>
              </Field>
              {form.organization_type !== 'individual' && (
                <Field label="Organisation name">
                  <input className={inputCls} placeholder="e.g. Zoiko Capital" value={form.organization_name} onChange={(e) => set('organization_name', e.target.value)} />
                </Field>
              )}
              <div className="grid gap-4 sm:grid-cols-2">
                <Field label="Team size">
                  <select className={inputCls} value={form.team_size} onChange={(e) => set('team_size', e.target.value)}>
                    {TEAM_SIZES.map((s) => <option key={s} value={s}>{s === '1' ? 'Just me' : `${s} people`}</option>)}
                  </select>
                </Field>
                <Field label="Country" hint="Determines which data and content rules apply.">
                  <select className={inputCls} value={form.country_code} onChange={(e) => set('country_code', e.target.value)}>
                    {COUNTRIES.map(([c, n]) => <option key={c} value={c}>{n}</option>)}
                  </select>
                </Field>
              </div>
            </>
          )}

          {step === 2 && (
            <>
              <div>
                <span className="mb-2 block text-xs font-semibold text-slate-700">Asset classes</span>
                <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                  {ASSET_CLASSES.map(([v, l, d]) => (
                    <Chip key={v} on={form.asset_classes.includes(v)} onClick={() => toggle('asset_classes', v)}>
                      <span>
                        <span className="block">{l}</span>
                        <span className="block text-[10.5px] font-normal text-slate-500">{d}</span>
                      </span>
                    </Chip>
                  ))}
                </div>
              </div>
              <div>
                <span className="mb-2 block text-xs font-semibold text-slate-700">Regions of interest</span>
                <div className="flex flex-wrap gap-2">
                  {REGIONS.map((r) => <Chip key={r} on={form.regions.includes(r)} onClick={() => toggle('regions', r)}>{r}</Chip>)}
                </div>
              </div>
              <div>
                <span className="mb-2 block text-xs font-semibold text-slate-700">What will you use Talvrin for?</span>
                <div className="flex flex-wrap gap-2">
                  {USE_CASES.map(([v, l]) => <Chip key={v} on={form.use_cases.includes(v)} onClick={() => toggle('use_cases', v)}>{l}</Chip>)}
                </div>
              </div>
              <Field label="Tickers or instruments to watch" hint="Optional. Press Enter to add, e.g. AAPL, LSE:VOD, GB00BM8Z2S21.">
                <input
                  className={inputCls}
                  value={tickerDraft}
                  onChange={(e) => setTickerDraft(e.target.value)}
                  onKeyDown={(e) => { if (e.key === 'Enter' || e.key === ',') { e.preventDefault(); addTicker() } }}
                  onBlur={addTicker}
                />
              </Field>
              {form.starter_tickers.length > 0 && (
                <div className="flex flex-wrap gap-1.5">
                  {form.starter_tickers.map((t) => (
                    <span key={t} className="flex items-center gap-1 rounded-lg bg-slate-100 px-2 py-1 text-xs font-medium text-slate-700">
                      {t}
                      <button type="button" aria-label={`Remove ${t}`} onClick={() => set('starter_tickers', form.starter_tickers.filter((x) => x !== t))}>
                        <X className="h-3 w-3" />
                      </button>
                    </span>
                  ))}
                </div>
              )}
            </>
          )}

          {step === 3 && (
            <>
              <div className="grid gap-4 sm:grid-cols-2">
                <Field label="Timezone" hint="Used for alerts and market-hours display.">
                  <select className={inputCls} value={form.timezone} onChange={(e) => set('timezone', e.target.value)}>
                    {timezones.map((t) => <option key={t} value={t}>{t}</option>)}
                  </select>
                </Field>
                <Field label="Default research model">
                  <select className={inputCls} value={form.default_model} onChange={(e) => set('default_model', e.target.value as OnboardingPayload['default_model'])}>
                    <option value="talvrin-go">Talvrin Go (fast)</option>
                    <option value="talvrin-pro">Talvrin Pro (deeper)</option>
                  </select>
                </Field>
              </div>
              <label className="flex cursor-pointer items-start gap-2 text-sm text-slate-700">
                <input type="checkbox" className="mt-1" checked={form.alert_email_opt_in} onChange={(e) => set('alert_email_opt_in', e.target.checked)} />
                Email me when my monitoring alerts trigger
              </label>
              <label className="flex cursor-pointer items-start gap-2 text-sm text-slate-700">
                <input type="checkbox" className="mt-1" checked={form.product_updates_opt_in} onChange={(e) => set('product_updates_opt_in', e.target.checked)} />
                Send me occasional product updates
              </label>
              <label className="flex cursor-pointer items-start gap-2 rounded-xl border border-amber-200 bg-amber-50 p-3 text-xs leading-relaxed text-amber-900">
                <input type="checkbox" className="mt-0.5" checked={form.acknowledged_not_advice} onChange={(e) => set('acknowledged_not_advice', e.target.checked)} />
                I understand Talvrin provides source-linked information and calculations only. It does not provide investment advice,
                recommendations, price targets or suitability assessments.
              </label>
            </>
          )}
        </div>

        <div className="mt-7 flex items-center justify-between">
          <button
            type="button"
            onClick={() => { setError(null); setStep(step - 1) }}
            disabled={step === 0 || busy}
            className="flex items-center gap-1 text-sm font-semibold text-slate-500 hover:text-slate-800 disabled:invisible"
          >
            <ArrowLeft className="h-4 w-4" /> Back
          </button>
          <button
            type="button"
            onClick={() => void next()}
            disabled={busy}
            className="flex items-center gap-1.5 rounded-xl bg-[#6046f2] px-5 py-2.5 text-sm font-semibold text-white shadow-md shadow-[#6046f2]/25 hover:bg-[#5238e8] disabled:opacity-60"
          >
            {busy ? <Loader2 className="h-4 w-4 animate-spin" /> : null}
            {step === STEPS.length - 1 ? 'Finish setup' : 'Continue'}
            {!busy && <ArrowRight className="h-4 w-4" />}
          </button>
        </div>
      </div>
    </div>
  )
}
