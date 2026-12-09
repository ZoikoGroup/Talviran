import React from 'react'
import ReactDOM from 'react-dom/client'
import {
  BrowserRouter,
  Navigate,
  Route,
  Routes,
  useLocation,
} from 'react-router-dom'
import App from '@/App'
import Login from '@/pages/Login'
import Signup from '@/pages/Signup'
import ForgotPassword from '@/pages/ForgotPassword'
import ResetPassword from '@/pages/ResetPassword'
import Privacy from '@/pages/Privacy'
import Terms from '@/pages/Terms'
import Contact from '@/pages/Contact'
import Cookies from '@/pages/Cookies'
import Disclaimers from '@/pages/Disclaimers'
import AcceptableUse from '@/pages/AcceptableUse'
import Accessibility from '@/pages/Accessibility'
import DataProcessingAddendum from '@/pages/DataProcessingAddendum'
import AiTerms from '@/pages/AiTerms'
import DataTerms from '@/pages/DataTerms'
import LegalNotices from '@/pages/LegalNotices'
import Help from '@/pages/Help'
import Guides from '@/pages/Guides'
import Join from '@/pages/Join'
import AuthCallback from '@/pages/AuthCallback'
import Onboarding from '@/pages/Onboarding'
import SharedChat from '@/pages/SharedChat'
import { getOnboardingStatus } from '@/lib/api'
import { AuthProvider, useAuth } from '@/auth/AuthContext'
import { ThemeProvider } from '@/theme/ThemeContext'
import { LiveMarketProvider } from '@/hooks/useLiveMarket'
import { EntitlementProvider } from '@/context/EntitlementContext'
import '@/index.css'

/** Sends signed-out visitors to sign in, remembering where they were going
 * ONLY if they deliberately navigated to a specific URL (e.g. /settings).
 * Generic visitors are routed to home after login. */
function RequireAuth({ children }: { children: React.ReactNode }) {
  const { session, loading } = useAuth()
  const location = useLocation()
  if (loading) return null
  if (!session) {
    const isSpecificPath =
      location.pathname !== '/' || Boolean(location.search) || Boolean(location.hash)
    return (
      <Navigate
        to="/login"
        replace
        state={
          isSpecificPath
            ? { from: location.pathname + location.search + location.hash }
            : undefined
        }
      />
    )
  }
  return <>{children}</>
}

/** Sends signed-in users who haven't finished onboarding to /onboarding.
 * Checked once per principal; a failed check never blocks the app. */
function RequireOnboarded({ children }: { children: React.ReactNode }) {
  const { session } = useAuth()
  const [state, setState] = React.useState<{ id: string; done: boolean } | null>(null)
  const id = session?.email ?? ''
  React.useEffect(() => {
    if (!id) return
    let live = true
    getOnboardingStatus()
      .then((s) => live && setState({ id, done: s.completed }))
      .catch(() => live && setState({ id, done: true }))
    return () => {
      live = false
    }
  }, [id])
  if (!state || state.id !== id) return null
  return state.done ? <>{children}</> : <Navigate to="/onboarding" replace />
}

/** Signed-in users have no business on the auth screens. */
function RedirectIfSignedIn({ children }: { children: React.ReactNode }) {
  const { session, loading } = useAuth()
  if (loading) return null
  return session ? <Navigate to="/" replace /> : <>{children}</>
}

ReactDOM.createRoot(document.getElementById('root')!).render(
  <React.StrictMode>
    <ThemeProvider>
      <AuthProvider>
        <LiveMarketProvider>
          <EntitlementProvider>
            <BrowserRouter>
              <Routes>
                <Route
                  path="/login"
                  element={
                    <RedirectIfSignedIn>
                      <Login />
                    </RedirectIfSignedIn>
                  }
                />
                <Route
                  path="/signup"
                  element={
                    <RedirectIfSignedIn>
                      <Signup />
                    </RedirectIfSignedIn>
                  }
                />
                <Route
                  path="/forgot-password"
                  element={
                    <RedirectIfSignedIn>
                      <ForgotPassword />
                    </RedirectIfSignedIn>
                  }
                />
                <Route path="/reset-password" element={<ResetPassword />} />
                <Route path="/privacy" element={<Privacy />} />
                <Route path="/terms" element={<Terms />} />
                <Route path="/cookies" element={<Cookies />} />
                <Route path="/disclaimers" element={<Disclaimers />} />
                <Route path="/acceptable-use" element={<AcceptableUse />} />
                <Route path="/accessibility" element={<Accessibility />} />
                <Route path="/dpa" element={<DataProcessingAddendum />} />
                <Route path="/ai-terms" element={<AiTerms />} />
                <Route path="/data-terms" element={<DataTerms />} />
                <Route path="/legal-notices" element={<LegalNotices />} />
                <Route path="/contact" element={<Contact />} />
                <Route path="/help" element={<Help />} />
                <Route path="/guides" element={<Guides />} />
                <Route path="/join" element={<Join />} />
                {/* Public: a share link opens signed out. */}
                <Route path="/shared/:token" element={<SharedChat />} />
                <Route path="/auth/callback" element={<AuthCallback />} />
                <Route
                  path="/onboarding"
                  element={
                    <RequireAuth>
                      <Onboarding />
                    </RequireAuth>
                  }
                />

                {/* Explicit deep-link routes wrapped with RequireAuth */}
                {['/', '/settings', '/markets', '/watchlists', '/monitoring', '/compare', '/research'].map((p) => (
                  <Route
                    key={p}
                    path={p}
                    element={
                      <RequireAuth>
                        <RequireOnboarded>
                          <App />
                        </RequireOnboarded>
                      </RequireAuth>
                    }
                  />
                ))}

                {/* Unknown paths fall back to the app, which itself requires auth. */}
                <Route
                  path="*"
                  element={
                    <RequireAuth>
                      <RequireOnboarded>
                        <App />
                      </RequireOnboarded>
                    </RequireAuth>
                  }
                />
              </Routes>
            </BrowserRouter>
          </EntitlementProvider>
        </LiveMarketProvider>
      </AuthProvider>
    </ThemeProvider>
  </React.StrictMode>
)
