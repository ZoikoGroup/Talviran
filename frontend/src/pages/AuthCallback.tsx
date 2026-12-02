import { useEffect, useRef, useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { AlertCircle, Loader2 } from 'lucide-react'
import { useAuth } from '@/auth/AuthContext'
import { ApiError, exchangeOAuthToken } from '@/lib/api'

/**
 * Landing page for the Sign in with Google (OAuth 2.0) redirect.
 *
 * Supabase returns `#access_token=...` (or `#error_description=...`) in the
 * URL fragment. The token is posted once to the backend, which verifies it
 * with Supabase and sets this app's own HttpOnly session cookie; the
 * Supabase token is then wiped from the address bar and never stored.
 */
export default function AuthCallback() {
  const { refresh } = useAuth()
  const navigate = useNavigate()
  const [error, setError] = useState<string | null>(null)
  const [needs2FA, setNeeds2FA] = useState(false)
  const [code, setCode] = useState('')
  const [busy, setBusy] = useState(false)
  const tokenRef = useRef<string | null>(null)
  const started = useRef(false)

  const finish = async (totp?: string) => {
    if (!tokenRef.current) return
    setBusy(true)
    try {
      await exchangeOAuthToken(tokenRef.current, totp)
      tokenRef.current = null
      await refresh()
      navigate('/', { replace: true })
    } catch (err) {
      if (err instanceof ApiError && err.message === '2FA_REQUIRED') {
        setNeeds2FA(true)
      } else if (err instanceof ApiError && err.message) {
        setError(err.message)
      } else {
        setError('Sign-in could not be completed. Please try again.')
      }
    } finally {
      setBusy(false)
    }
  }

  useEffect(() => {
    if (started.current) return // StrictMode double-invoke guard
    started.current = true
    const params = new URLSearchParams(window.location.hash.replace(/^#/, ''))
    const query = new URLSearchParams(window.location.search)
    // Remove the token from the URL/history immediately.
    window.history.replaceState(null, '', window.location.pathname)

    const providerError =
      params.get('error_description') ?? query.get('error_description') ?? params.get('error')
    if (providerError) {
      setError(providerError.replace(/\+/g, ' '))
      return
    }
    const token = params.get('access_token')
    if (!token) {
      setError('No sign-in credentials were returned by the provider.')
      return
    }
    tokenRef.current = token
    void finish()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  return (
    <div className="flex min-h-screen items-center justify-center bg-[#070b1a] p-4">
      <div className="w-full max-w-sm rounded-2xl bg-white p-6 text-center shadow-2xl">
        {error ? (
          <>
            <AlertCircle className="mx-auto h-8 w-8 text-red-500" />
            <p className="mt-3 text-sm font-medium text-slate-800">{error}</p>
            <Link to="/login" className="mt-4 inline-block text-sm font-semibold text-[#6046f2] hover:underline">
              Back to sign in
            </Link>
          </>
        ) : needs2FA ? (
          <form
            onSubmit={(e) => {
              e.preventDefault()
              if (code.length === 6) void finish(code)
            }}
          >
            <p className="text-sm font-semibold text-slate-900">Two-factor authentication</p>
            <p className="mt-1 text-xs text-slate-500">Enter the 6-digit code from your authenticator app.</p>
            <input
              autoFocus
              value={code}
              onChange={(e) => setCode(e.target.value.replace(/\D/g, '').slice(0, 6))}
              className="mt-3 w-full rounded-xl border border-slate-200 px-3 py-2 text-center tracking-widest text-slate-900 focus:border-[#6046f2] focus:outline-none"
              placeholder="000000"
            />
            <button
              type="submit"
              disabled={busy || code.length !== 6}
              className="mt-3 w-full rounded-xl bg-[#6046f2] py-2 text-sm font-semibold text-white disabled:opacity-60"
            >
              {busy ? 'Verifying…' : 'Verify'}
            </button>
          </form>
        ) : (
          <>
            <Loader2 className="mx-auto h-8 w-8 animate-spin text-[#6046f2]" />
            <p className="mt-3 text-sm text-slate-600">Completing sign-in…</p>
          </>
        )}
      </div>
    </div>
  )
}
