import { describe, expect, it } from 'vitest'
import {
  GLOBAL_MARKET_ASSETS,
  NO_VALUE,
  isVerifiedLiveAsset,
  withLiveQuoteOverrides,
  STATIC_FRESHNESS_LABEL,
  STATIC_STATUS_LABEL,
  UNVERIFIED_SOURCE_LABEL,
  UNVERIFIED_FRESHNESS_LABEL,
  UNVERIFIED_STATUS_LABEL,
} from './globalAssets'

// 2026-11-12 P0 remediation regression tests - guards against this catalog
// silently going back to labeling unconnected instruments as CANONICAL /
// RECONCILED (the original NIFTY 50 defect: a frozen literal price shown
// with real-sounding provenance and no backend connector at all).

describe('isVerifiedLiveAsset', () => {
  it('is false for NIFTY 50 - the exact instrument from the original P0 report', () => {
    expect(isVerifiedLiveAsset('NIFTY 50')).toBe(false)
  })

  it('is true for the genuinely connected pilot equities and sovereign tenors', () => {
    expect(isVerifiedLiveAsset('AAPL')).toBe(true)
    expect(isVerifiedLiveAsset('MSFT')).toBe(true)
    expect(isVerifiedLiveAsset('BP')).toBe(true)
    expect(isVerifiedLiveAsset('AZN')).toBe(true)
    expect(isVerifiedLiveAsset('VOD')).toBe(true)
    expect(isVerifiedLiveAsset('UK 10Y Gilt')).toBe(true)
    expect(isVerifiedLiveAsset('US 10Y Treasury')).toBe(true)
    expect(isVerifiedLiveAsset('GBP/USD')).toBe(true)
  })

  it('is false for every other asset class this platform has no connector for', () => {
    for (const symbol of ['S&P 500', 'Gold (XAU/USD)', 'BTC/USD', 'FTSE 100', 'BSE SENSEX', 'NVDA']) {
      expect(isVerifiedLiveAsset(symbol)).toBe(false)
    }
  })

  // 2026-12-03 remediation: the backend only ever ingests the US lines for
  // BP and AstraZeneca (capability_manifest.py / PILOT_EQUITIES: NYSE:BP,
  // NASDAQ:AZN - Twelve Data's code for AZN's now-NYSE ordinary shares),
  // never the LSE ordinary shares this catalog used to
  // label "Verified Live" under 'BP.L'/'AZN.L' - a different security from
  // the one chat/research actually answers questions about. Guards against
  // that mismatch coming back.
  it('is false for the old LSE spellings the ADR entries replaced', () => {
    expect(isVerifiedLiveAsset('BP.L')).toBe(false)
    expect(isVerifiedLiveAsset('AZN.L')).toBe(false)
  })
})

describe('GLOBAL_MARKET_ASSETS honesty labeling', () => {
  it('never claims CANONICAL/RECONCILED for an unverified instrument', () => {
    const offenders = GLOBAL_MARKET_ASSETS.filter(
      (a) => !isVerifiedLiveAsset(a.symbol) && a.bitemporalStatus !== UNVERIFIED_STATUS_LABEL
    )
    expect(offenders.map((a) => a.symbol)).toEqual([])
  })

  it('NIFTY 50 specifically carries the honest unverified labels, not a fabricated source', () => {
    const nifty = GLOBAL_MARKET_ASSETS.find((a) => a.symbol === 'NIFTY 50')
    expect(nifty).toBeDefined()
    expect(nifty?.source).toBe(UNVERIFIED_SOURCE_LABEL)
    expect(nifty?.freshness).toBe(UNVERIFIED_FRESHNESS_LABEL)
    expect(nifty?.bitemporalStatus).toBe(UNVERIFIED_STATUS_LABEL)
    // No frozen number either (2026-12-08): the row stays for search and
    // its chart, but shows no price, change or trend.
    expect(nifty?.price).toBe(NO_VALUE)
    expect(nifty?.pctChange).toBe(NO_VALUE)
    expect(nifty?.sparkline).toEqual([])
  })

  it('AAPL keeps its real source attribution, not the unverified placeholder', () => {
    const aapl = GLOBAL_MARKET_ASSETS.find((a) => a.symbol === 'AAPL')
    expect(aapl).toBeDefined()
    expect(aapl?.source).not.toBe(UNVERIFIED_SOURCE_LABEL)
    expect(aapl?.bitemporalStatus).not.toBe(UNVERIFIED_STATUS_LABEL)
  })

  // 2026-12-05 remediation: found live, the UK 10Y row read "12m ago •
  // CANONICAL" over a frozen literal, and GBP/USD "3m ago". A verified-live
  // symbol's static value must say it's static - only withLiveQuoteOverrides
  // (a real backend value) may mark a row RECONCILED.
  it('never shows a made-up freshness or a reconciled status on a static verified-live value', () => {
    const verified = GLOBAL_MARKET_ASSETS.filter((a) => isVerifiedLiveAsset(a.symbol))
    expect(verified.length).toBeGreaterThanOrEqual(15)
    for (const asset of verified) {
      expect(asset.freshness, asset.symbol).toBe(STATIC_FRESHNESS_LABEL)
      expect(asset.bitemporalStatus, asset.symbol).toBe(STATIC_STATUS_LABEL)
    }
    for (const symbol of ['UK 10Y Gilt', 'US 10Y Treasury', 'GBP/USD']) {
      const asset = GLOBAL_MARKET_ASSETS.find((a) => a.symbol === symbol)
      // No frozen number to disagree with the live one (G03).
      expect(asset?.price, symbol).toBe(NO_VALUE)
      expect(asset?.freshness, symbol).not.toMatch(/ago|real-time/i)
      expect(asset?.bitemporalStatus, symbol).not.toMatch(/CANONICAL|RECONCILED/)
    }
  })

  // 2026-12-05: AstraZeneca's US line moved from a Nasdaq ADR to NYSE-listed
  // ordinary shares; the old entry said "(ADR)" / NASDAQ with an ADR-scale
  // $78.40 price, against a ~$189 real close.
  it('lists AstraZeneca as its NYSE ordinary-share line, not the retired Nasdaq ADR', () => {
    const azn = GLOBAL_MARKET_ASSETS.find((a) => a.symbol === 'AZN')
    expect(azn?.name).toBe('AstraZeneca PLC')
    expect(azn?.source).toContain('NYSE')
    expect(azn?.source).not.toContain('NASDAQ')
    expect(azn?.price).not.toBe('$78.40')
  })

  it('every catalog entry still has a price field and a sparkline array', () => {
    // Since 2026-12-08 the price may be NO_VALUE, never an empty string.
    for (const asset of GLOBAL_MARKET_ASSETS) {
      expect(typeof asset.price).toBe('string')
      expect(asset.price.length).toBeGreaterThan(0)
      expect(Array.isArray(asset.sparkline)).toBe(true)
    }
  })
})

// 2026-12-04 remediation regression tests - guards against the real bug
// found live: BP showed one price in chat (backed by a real accepted_fact)
// and a completely different, frozen one on the Markets/Compare cards and
// the TradingView modal header (which just reads this catalog) - because
// this catalog's price field was a static literal never wired to any real
// source, despite being labeled "Real-time"/"RECONCILED" for BP. These
// cover withLiveQuoteOverrides, the one place GET /api/v1/market/quotes's
// response actually reaches the static catalog.
describe('withLiveQuoteOverrides', () => {
  it('overrides price/freshness/source for a symbol the live-quotes endpoint answered for', () => {
    const overridden = withLiveQuoteOverrides(GLOBAL_MARKET_ASSETS, {
      BP: { price: '$49.79', freshness: 'CURRENT', source: 'Twelve Data' },
    })
    const bp = overridden.find((a) => a.symbol === 'BP')
    expect(bp?.price).toBe('$49.79')
    expect(bp?.freshness).toBe('CURRENT')
    expect(bp?.source).toBe('Twelve Data')
    expect(bp?.bitemporalStatus).toBe('RECONCILED')
  })

  it('keeps the name but drops the frozen change and trend beside a live price', () => {
    const original = GLOBAL_MARKET_ASSETS.find((a) => a.symbol === 'BP')
    const overridden = withLiveQuoteOverrides(GLOBAL_MARKET_ASSETS, {
      BP: { price: '$49.79', freshness: 'CURRENT', source: 'Twelve Data' },
    }).find((a) => a.symbol === 'BP')
    expect(overridden?.name).toBe(original?.name)
    expect(overridden?.change).toBe(NO_VALUE)
    expect(overridden?.pctChange).toBe(NO_VALUE)
    expect(overridden?.direction).toBe('flat')
    expect(overridden?.sparkline).toEqual([])
  })

  it('uses the backend day change for a benchmark, so Markets matches Home', () => {
    const overridden = withLiveQuoteOverrides(GLOBAL_MARKET_ASSETS, {
      'UK 10Y Gilt': {
        price: '5.163%',
        freshness: 'As of 04 Dec 2026 · CURRENT',
        source: 'Bank of England nominal spot curve',
        change: '▲ 10.0 bps',
        direction: 'up',
      },
    }).find((a) => a.symbol === 'UK 10Y Gilt')
    expect(overridden?.price).toBe('5.163%')
    expect(overridden?.pctChange).toBe('▲ 10.0 bps')
    expect(overridden?.direction).toBe('up')
    expect(overridden?.bitemporalStatus).toBe('RECONCILED')
  })

  it('leaves a symbol with no live quote entirely unchanged (the static catalog is the fallback)', () => {
    const original = GLOBAL_MARKET_ASSETS.find((a) => a.symbol === 'AAPL')
    const overridden = withLiveQuoteOverrides(GLOBAL_MARKET_ASSETS, {
      BP: { price: '$49.79', freshness: 'CURRENT', source: 'Twelve Data' },
    }).find((a) => a.symbol === 'AAPL')
    expect(overridden).toEqual(original)
  })

  it('is a no-op for an empty quotes map', () => {
    expect(withLiveQuoteOverrides(GLOBAL_MARKET_ASSETS, {})).toEqual(GLOBAL_MARKET_ASSETS)
  })
})
