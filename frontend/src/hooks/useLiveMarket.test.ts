import { describe, expect, it } from 'vitest'
import { realTicksOnly, type LiveMarketContextType } from './useLiveMarket'

const tick = { symbol: 'US 10Y Treasury', price: '4.322%', rawPrice: 4.322, direction: 'down' as const, change: '-0.4 bps', timestamp: 't' }

describe('realTicksOnly', () => {
  it('drops simulated ticks so stored values are shown instead', () => {
    const feed: LiveMarketContextType = { livePrices: { [tick.symbol]: tick }, isConnected: true, lastUpdated: 't', isSimulated: true }
    const real = realTicksOnly(feed)
    expect(real.livePrices).toEqual({})
    expect(real.isConnected).toBe(false)
    expect(real.lastUpdated).toBeNull()
    expect(real.isSimulated).toBe(true)
  })

  it('passes a real feed through unchanged', () => {
    const feed: LiveMarketContextType = { livePrices: { [tick.symbol]: tick }, isConnected: true, lastUpdated: 't', isSimulated: false }
    expect(realTicksOnly(feed)).toBe(feed)
  })
})
