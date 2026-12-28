import { describe, expect, it } from 'vitest'

import { buildDossierHtml, markdownToHtml, safeHttpUrl, sha256Hex, type DossierInput } from './dossier'

const BASE: DossierInput = {
  findings: '**Instrument Overview**\n\nThe gilt pays a coupon of 4.25%.\n- First issue: 2003-02-27',
  subject: '4¼% Treasury Stock 2036',
  model: 'talvrin-pro',
  facts: { title: '4¼% Treasury Stock 2036', rows: [['Coupon', '4.25%']] },
  citations: [
    { label: 'UK DMO — Gilts in Issue', meta: 'Accepted fact, knowledge-time 2026-10-29', pill: 'DELAYED', kind: 'link', url: 'https://www.dmo.gov.uk/' },
  ],
  note: null,
  evidenceBundleId: '6f0c2b8e-1111-4222-8333-944455556666',
  contentSha256: 'ABC123',
  exportedAt: '2026-12-07T06:49:01.458Z',
}

describe('buildDossierHtml', () => {
  it('prints no claim the platform cannot back up', () => {
    const html = buildDossierHtml(BASE).toUpperCase()
    for (const claim of ['AUDITED', 'ZERO-IDOR', 'STATUTORY', 'CRYPTOGRAPHIC', 'CONFIDENTIAL', 'VALUATION', 'TAL-DOS-', 'MULTI-ASSET SOVEREIGN']) {
      expect(html).not.toContain(claim)
    }
  })

  it('identifies the answer by its real evidence bundle', () => {
    expect(buildDossierHtml(BASE)).toContain(BASE.evidenceBundleId)
    expect(buildDossierHtml({ ...BASE, evidenceBundleId: null })).toContain('none linked to this answer')
  })

  it('names the real subject, and omits the badge when there is none', () => {
    expect(buildDossierHtml(BASE)).toContain('Subject: 4¼% Treasury Stock 2036')
    expect(buildDossierHtml({ ...BASE, subject: null })).not.toContain('Subject:')
  })

  it('renders markdown instead of printing asterisks', () => {
    const html = buildDossierHtml(BASE)
    expect(html).toContain('<h3>Instrument Overview</h3>')
    expect(html).not.toContain('**')
  })

  it('keeps the freshness note and the facts table', () => {
    const html = buildDossierHtml({ ...BASE, note: 'Not a current value.' })
    expect(html).toContain('Not a current value.')
    expect(html).toContain('<th scope="row">Coupon</th><td>4.25%</td>')
  })

  it('puts the verification pill before the reference detail', () => {
    const html = buildDossierHtml(BASE)
    expect(html.indexOf('<th>Verification State</th>')).toBeLessThan(html.indexOf('<th>Reference Detail</th>'))
    expect(html.indexOf('DELAYED')).toBeLessThan(html.indexOf('Accepted fact, knowledge-time'))
  })

  it('escapes every citation field and drops non-http links', () => {
    const html = buildDossierHtml({
      ...BASE,
      citations: [{ label: '<script>x</script>', meta: '"quoted"', pill: 'CURRENT', kind: 'link', url: 'javascript:alert(1)' }],
    })
    expect(html).not.toContain('<script>x</script>')
    expect(html).toContain('&lt;script&gt;x&lt;/script&gt;')
    expect(html).toContain('&quot;quoted&quot;')
    expect(html).not.toContain('javascript:')
  })
})

describe('markdownToHtml', () => {
  it('handles headings, bullets, bold and escaping', () => {
    expect(markdownToHtml('## Title\n- one\n- **two**\n\na < b')).toBe(
      '<h3>Title</h3>\n<ul>\n<li>one</li>\n<li><strong>two</strong></li>\n</ul>\n<p>a &lt; b</p>'
    )
  })
})

describe('safeHttpUrl', () => {
  it('allows only http and https', () => {
    expect(safeHttpUrl('https://www.dmo.gov.uk/x')).toBe('https://www.dmo.gov.uk/x')
    expect(safeHttpUrl('javascript:alert(1)')).toBeNull()
    expect(safeHttpUrl('not a url')).toBeNull()
    expect(safeHttpUrl(undefined)).toBeNull()
  })
})

describe('sha256Hex', () => {
  it('is the standard SHA-256 of the text, so anyone can recompute it', async () => {
    expect(await sha256Hex('abc')).toBe('BA7816BF8F01CFEA414140DE5DAE2223B00361A396177A9CB410FF61F20015AD')
  })
})

describe('buildDossierHtml for saved research', () => {
  it('names the one saved version printed, the question and any correction', () => {
    const html = buildDossierHtml({
      ...BASE,
      saved: { version: 3, answeredAt: '2026-12-26T11:53:00Z', question: 'Tell me about the <2036> gilt' },
      correction: 'Coupon - was 4.00%, now 4.25%',
    })
    expect(html).toContain('SAVED RESEARCH VERSION:</strong> 3')
    expect(html).toContain('2026-12-26T11:53:00Z')
    expect(html).toContain('Tell me about the &lt;2036&gt; gilt')
    expect(html).toContain('Corrected since:</strong> Coupon - was 4.00%, now 4.25%')
  })
  it('prints no saved-version lines for a chat export', () => {
    expect(buildDossierHtml(BASE)).not.toContain('SAVED RESEARCH VERSION')
  })
})
