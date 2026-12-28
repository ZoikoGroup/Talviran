/**
 * Talvrin Commercial Estate Architecture (2026-10-23)
 * Chapter 5: Price Book & Billing Cadence
 * Chapter 7: Entitlement Engine & Feature Gating
 *
 * Every feature and limit line here must be true of the running product
 * (V40): a capability that is not live is not listed. Prices and numeric
 * limits mirror backend/app/modules/commercial/service.py PRICE_BOOK, whose
 * included_features carry the same wording. Checked claim by claim
 * 2026-12-27: no real-time or delayed intraday data (every source is
 * end-of-day or daily), no filing search yet, alerts in-app/email/web push
 * only, dossiers are a printable fingerprinted page.
 */

export type BillingCycle = 'monthly' | 'annual'

export interface PlanFeature {
  label: string
  included: boolean
  highlight?: boolean
}

export interface CommercialPlan {
  id: 'explorer' | 'research' | 'professional' | 'teams' | 'enterprise'
  name: string
  badge?: string
  tagline: string
  seats: string
  monthlyPrice: number // 0 for free or custom
  annualPricePerMonth: number // discounted monthly equivalent
  annualBilledTotal: number // upfront annual billed amount
  annualSavingsPercent: number // e.g. 17% (2 months free)
  isPopular?: boolean
  limits: {
    watchlists: string
    activeRules: string
    researchRuns: string
    evidenceExports: string
    filingHistory: string
    dataLatency: string
  }
  features: PlanFeature[]
  ctaText: string
  ctaVariant: 'outline' | 'primary' | 'team' | 'enterprise'
}

export const COMMERCIAL_PLANS: CommercialPlan[] = [
  {
    id: 'explorer',
    name: 'Explorer',
    badge: 'Evaluation Tier',
    tagline: 'Prove evidence-backed intelligence & verified calculation engine at zero risk.',
    seats: '1 Individual Seat',
    monthlyPrice: 0,
    annualPricePerMonth: 0,
    annualBilledTotal: 0,
    annualSavingsPercent: 0,
    limits: {
      watchlists: '2 saved watchlists',
      activeRules: '3 monitoring rules',
      researchRuns: '10 verified runs / mo',
      evidenceExports: '2 dossier exports / mo',
      filingHistory: '1 year of filings (filing data not yet live)',
      dataLatency: 'End-of-day prices, daily curves',
    },
    features: [
      { label: 'Versioned, golden-tested calculation engine', included: true },
      { label: 'Point-in-time replay (what was known, what was public)', included: true },
      { label: 'Compare dashboard for curves, FX and covered shares', included: true },
      { label: 'Monitoring alerts in-app, by email and web push', included: true },
      { label: 'Evidence dossier export (printable, fingerprinted)', included: true },
      { label: 'Team seats on one account', included: false },
    ],
    ctaText: 'Current Plan',
    ctaVariant: 'outline',
  },
  {
    id: 'research',
    name: 'Research',
    badge: 'Serious Private Investor',
    tagline: 'More research runs, monitoring rules and dossier exports for regular use.',
    seats: '1 Named Seat',
    monthlyPrice: 29,
    annualPricePerMonth: 24, // $290 / 12
    annualBilledTotal: 290,
    annualSavingsPercent: 17,
    limits: {
      watchlists: '10 saved watchlists',
      activeRules: '25 monitoring rules',
      researchRuns: '100 verified runs / mo',
      evidenceExports: '25 dossier exports / mo',
      filingHistory: '5 years of filings (filing data not yet live)',
      dataLatency: 'End-of-day prices, daily curves',
    },
    features: [
      { label: 'Versioned, golden-tested calculation engine', included: true },
      { label: 'Point-in-time replay (what was known, what was public)', included: true },
      { label: 'Compare dashboard for curves, FX and covered shares', included: true },
      { label: 'Monitoring alerts in-app, by email and web push', included: true },
      { label: 'Evidence dossier export (printable, fingerprinted)', included: true, highlight: true },
      { label: 'Team seats on one account', included: false },
    ],
    ctaText: 'Upgrade to Research',
    ctaVariant: 'outline',
  },
  {
    id: 'professional',
    name: 'Professional',
    badge: 'Most Popular',
    tagline: 'Heavy research use, with multi-part research runs and a large monitoring allowance.',
    seats: '1 Named Seat',
    monthlyPrice: 79,
    annualPricePerMonth: 65, // $790 / 12
    annualBilledTotal: 790,
    annualSavingsPercent: 17,
    isPopular: true,
    limits: {
      watchlists: 'Unlimited watchlists',
      activeRules: '125 monitoring rules',
      researchRuns: '400 verified runs / mo',
      evidenceExports: '125 dossier exports / mo',
      filingHistory: 'Full filing history (filing data not yet live)',
      dataLatency: 'End-of-day prices, daily curves',
    },
    features: [
      { label: 'Versioned, golden-tested calculation engine', included: true },
      { label: 'Point-in-time replay (what was known, what was public)', included: true },
      { label: 'Compare dashboard for curves, FX and covered shares', included: true },
      { label: 'Monitoring alerts in-app, by email and web push', included: true },
      { label: 'Evidence dossier export (printable, fingerprinted)', included: true, highlight: true },
      { label: 'Multi-part research runs with step-by-step evidence', included: true, highlight: true },
      { label: 'Team seats on one account', included: false },
    ],
    ctaText: 'Upgrade to Professional',
    ctaVariant: 'primary',
  },
  {
    id: 'teams',
    name: 'Teams',
    badge: 'Multi-Seat Pod',
    tagline: 'Three seats on one account, with quotas pooled across the team.',
    seats: '3 Named Seats Included (+ $49/mo extra seat)',
    monthlyPrice: 249,
    annualPricePerMonth: 207, // $2,490 / 12
    annualBilledTotal: 2490,
    annualSavingsPercent: 17,
    limits: {
      watchlists: 'Unlimited pooled watchlists',
      activeRules: '400 active rules (pooled)',
      researchRuns: '1,200 verified runs / mo',
      evidenceExports: '350 dossier exports / mo',
      filingHistory: 'Full filing history (filing data not yet live)',
      dataLatency: 'End-of-day prices, daily curves',
    },
    features: [
      { label: 'All Professional plan entitlements', included: true },
      { label: '3 team seats included on one account', included: true, highlight: true },
      { label: 'Quotas pooled across the team account', included: true },
      { label: 'Content-hashed sources and immutable evidence bundles', included: true },
      { label: 'One bill for the team', included: true },
    ],
    ctaText: 'Start Teams Trial',
    ctaVariant: 'team',
  },
]

export const ENTERPRISE_TIER = {
  name: 'Enterprise',
  tagline: 'Contracted seats and capacity, scoped with our team.',
  seats: 'Contracted seats',
  features: [
    'Custom seat volume & negotiated capacity',
    'Master services agreement & invoicing',
    'Single sign-on, deployment and data needs scoped per contract',
  ],
  ctaText: 'Contact Institutional Sales',
}
