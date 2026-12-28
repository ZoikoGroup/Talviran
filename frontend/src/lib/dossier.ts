/**
 * The printable evidence dossier behind the "Export PDF" button on an
 * assistant message.
 *
 * Everything this document states about itself must be something the
 * platform can actually back up. Earlier versions printed "STATUS: AUDITED",
 * "VERIFIED ZERO-IDOR", "CRYPTOGRAPHIC BITEMPORAL PROOF", a random
 * "dossier ID" and a hash over the export timestamp - none of which was
 * true or checkable. Now the identifier is the answer's real evidence bundle
 * (or an explicit statement that there is none), and the fingerprint is a
 * SHA-256 of the findings text alone, so the same answer always yields the
 * same value.
 */

import type { Citation, FactTable } from '@/data/mockReply'

export interface DossierInput {
  /** The answer's prose, METADATA block already stripped. */
  findings: string
  /** Tagged asset or fact-table title; null when the answer names neither. */
  subject: string | null
  model: string | null
  facts: FactTable | null
  citations: Citation[]
  note: string | null
  evidenceBundleId: string | null
  /** SHA-256 (upper-case hex) of `findings`. */
  contentSha256: string
  /** ISO-8601 UTC time of the export. */
  exportedAt: string
  /** Set when the dossier is a saved research item: the one version
   * printed, and when its answer was given (V38). */
  saved?: { version: number; answeredAt: string; question: string | null } | null
  /** A correction that reached the answer after it was given, stated
   * beside it; the answer itself is printed as it was. */
  correction?: string | null
}

export function escapeHtml(value: string): string {
  return value
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;')
}

/** Only http(s) links are printed as links; anything else is dropped. */
export function safeHttpUrl(url: string | undefined | null): string | null {
  if (!url) return null
  try {
    const parsed = new URL(url)
    return parsed.protocol === 'https:' || parsed.protocol === 'http:' ? parsed.href : null
  } catch {
    return null
  }
}

function inline(text: string): string {
  return text
    .split(/(\*\*[^*]+\*\*)/g)
    .map((part) =>
      part.startsWith('**') && part.endsWith('**') && part.length > 4
        ? `<strong>${escapeHtml(part.slice(2, -2))}</strong>`
        : escapeHtml(part)
    )
    .join('')
}

/**
 * The same small markdown subset the in-app RichText component renders
 * (#, ## and ### headings; -, *, • and 1. bullets; **bold**), as escaped HTML. A line
 * that is entirely bold (the model's usual "**Heading**") becomes a heading.
 */
export function markdownToHtml(markdown: string): string {
  const out: string[] = []
  let inList = false
  const closeList = () => {
    if (inList) {
      out.push('</ul>')
      inList = false
    }
  }

  for (const rawLine of markdown.split('\n')) {
    const line = rawLine.trim()
    if (!line) {
      closeList()
      continue
    }

    const heading = line.match(/^(#{1,3})\s+(.*)$/) ?? line.match(/^()\*\*([^*]+)\*\*:?$/)
    if (heading) {
      closeList()
      out.push(`<h3>${inline(heading[2])}</h3>`)
      continue
    }

    const bullet = line.match(/^(?:[•\-*]|\d+\.)\s+(.*)$/)
    if (bullet) {
      if (!inList) {
        out.push('<ul>')
        inList = true
      }
      out.push(`<li>${inline(bullet[1])}</li>`)
      continue
    }

    closeList()
    out.push(`<p>${inline(line)}</p>`)
  }
  closeList()
  return out.join('\n')
}

export async function sha256Hex(text: string): Promise<string> {
  const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(text))
  return Array.from(new Uint8Array(digest))
    .map((b) => b.toString(16).padStart(2, '0'))
    .join('')
    .toUpperCase()
}

export function dossierTitle(subject: string | null): string {
  return subject ? `Talvrin Research Dossier - ${subject}` : 'Talvrin Research Dossier'
}

export function buildDossierHtml(input: DossierInput): string {
  const factsHtml =
    input.facts && input.facts.rows.length > 0
      ? `
        <section class="keep">
        <div class="section-title">Facts</div>
        <table class="data">
          <caption>${escapeHtml(input.facts.title)}</caption>
          <tbody>${input.facts.rows
            .map(([k, v]) => `<tr><th scope="row">${escapeHtml(k)}</th><td>${escapeHtml(v)}</td></tr>`)
            .join('')}</tbody>
        </table>
        </section>`
      : ''

  // Column order follows the in-app Evidence component: pill is the
  // freshness/verification state, meta the descriptive reference detail.
  const citationsHtml =
    input.citations.length > 0
      ? `
        <section class="keep">
        <div class="section-title">Sources</div>
        <table class="data">
          <thead>
            <tr>
              <th>Source</th>
              <th>Verification State</th>
              <th>Reference Detail</th>
              <th>Link</th>
            </tr>
          </thead>
          <tbody>${input.citations
            .map((c) => {
              const url = safeHttpUrl(c.url)
              return `
            <tr>
              <td><strong>${escapeHtml(c.label)}</strong></td>
              <td><span class="badge">${escapeHtml(c.pill)}</span></td>
              <td>${c.meta ? escapeHtml(c.meta) : '-'}</td>
              <td>${url ? `<a href="${escapeHtml(url)}" target="_blank" rel="noopener noreferrer">${escapeHtml(url)}</a>` : '-'}</td>
            </tr>`
            })
            .join('')}</tbody>
        </table>
        </section>`
      : ''

  const noteHtml = input.note ? `<div class="note">${escapeHtml(input.note)}</div>` : ''
  const correctionHtml = input.correction
    ? `<div class="note"><strong>Corrected since:</strong> ${escapeHtml(input.correction)}</div>`
    : ''
  const savedLines = input.saved
    ? `<div><strong>SAVED RESEARCH VERSION:</strong> ${input.saved.version}</div>
      <div><strong>ANSWERED (UTC):</strong> ${escapeHtml(input.saved.answeredAt)}</div>`
    : ''
  const questionHtml = input.saved?.question
    ? `<div class="section-title">Question</div><div class="prose"><p>${escapeHtml(input.saved.question)}</p></div>`
    : ''

  const badges = [
    input.subject ? `<span class="badge">Subject: ${escapeHtml(input.subject)}</span>` : '',
    input.model ? `<span class="badge">Model: ${escapeHtml(input.model)}</span>` : '',
  ].join('')

  const bundleLine = input.evidenceBundleId
    ? `<div><strong>EVIDENCE BUNDLE:</strong> ${escapeHtml(input.evidenceBundleId)}</div>`
    : '<div><strong>EVIDENCE BUNDLE:</strong> none linked to this answer</div>'

  return `<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <title>${escapeHtml(dossierTitle(input.subject))}</title>
  <style>
    /* Zero page margin: the browser has nowhere to print its own header and
       footer (the window title, date, "about:blank", page numbers). The
       .sheet table's empty thead/tfoot repeat on every printed page and
       give the margin back. */
    @page { size: A4; margin: 0; }
    body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; color: #090d16; margin: 0; font-size: 11pt; line-height: 1.5; }
    .sheet { width: 100%; border-collapse: collapse; }
    .sheet > thead > tr > td, .sheet > tfoot > tr > td { height: 16mm; padding: 0; border: 0; }
    .sheet > tbody > tr > td { padding: 0 18mm; border: 0; }
    @media screen { .sheet > tbody > tr > td { padding: 24px; } .sheet > thead, .sheet > tfoot { display: none; } }
    .header { border-bottom: 2.5px solid #090d16; padding-bottom: 14px; margin-bottom: 20px; display: flex; justify-content: space-between; align-items: flex-end; gap: 24px; }
    .brand { font-size: 22pt; font-weight: 900; letter-spacing: -0.5px; }
    .subtitle { font-size: 9pt; color: #4b5563; text-transform: uppercase; letter-spacing: 1px; margin-top: 3px; font-weight: 600; }
    .meta { font-size: 8pt; color: #6b7280; text-align: right; font-family: monospace; word-break: break-all; }
    .badge-bar { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 16px; }
    .badge { display: inline-block; padding: 3px 8px; font-size: 8.5pt; font-weight: 700; border-radius: 4px; background: #f3f4f6; color: #1f2937; border: 1px solid #e5e7eb; white-space: nowrap; word-break: normal; }
    .section-title { font-size: 12pt; font-weight: 800; border-bottom: 1.5px solid #d1d5db; padding-bottom: 4px; margin-top: 24px; margin-bottom: 12px; text-transform: uppercase; letter-spacing: 0.5px; color: #111827; break-after: avoid; page-break-after: avoid; }
    .prose { font-size: 10.5pt; line-height: 1.6; color: #1f2937; }
    .prose h3 { font-size: 11pt; margin: 14px 0 6px; }
    .prose p { margin: 0 0 8px; }
    .prose ul { margin: 0 0 8px; padding-left: 20px; }
    .note { margin-top: 12px; padding: 8px 12px; border-left: 3px solid #d97706; background: #fffbeb; font-size: 9.5pt; color: #78350f; }
    .data { width: 100%; border-collapse: collapse; margin-top: 8px; font-size: 8.5pt; break-before: avoid; page-break-before: avoid; }
    .keep { break-inside: avoid; page-break-inside: avoid; }
    .data tr, .data caption { break-inside: avoid; page-break-inside: avoid; }
    .data caption { text-align: left; font-weight: 700; padding-bottom: 6px; font-size: 9.5pt; }
    .data th, .data td { border: 1px solid #d1d5db; padding: 7px 10px; text-align: left; vertical-align: top; word-break: break-word; }
    .data th { background-color: #f9fafb; font-weight: 700; font-size: 8pt; color: #374151; }
    .footer { margin-top: 40px; border-top: 1px solid #e5e7eb; padding-top: 14px; font-size: 8pt; color: #6b7280; }
    .footer p { margin: 0 0 4px; }
  </style>
</head>
<body>
<table class="sheet">
<thead><tr><td></td></tr></thead>
<tfoot><tr><td></td></tr></tfoot>
<tbody><tr><td>
  <div class="header">
    <div>
      <div class="brand">TALVRIN<span style="font-size: 12pt; vertical-align: super; font-weight: 400;">&trade;</span></div>
      <div class="subtitle">Public markets research &middot; Evidence dossier</div>
    </div>
    <div class="meta">
      ${bundleLine}
      ${savedLines}
      <div><strong>EXPORTED (UTC):</strong> ${escapeHtml(input.exportedAt)}</div>
      <div><strong>FINDINGS SHA-256:</strong> ${escapeHtml(input.contentSha256)}</div>
    </div>
  </div>

  <div class="badge-bar">${badges}</div>

  ${questionHtml}
  <div class="section-title">Research findings</div>
  <div class="prose">${markdownToHtml(input.findings)}</div>
  ${noteHtml}
  ${correctionHtml}
  ${factsHtml}
  ${citationsHtml}

  <div class="footer">
    <p>Source-linked research output from Talvrin. Factual information only: not investment advice and not a recommendation to buy, sell or hold any instrument.</p>
    <p>Findings SHA-256 is computed over the answer text as Talvrin returned it (UTF-8, before formatting), so the same answer always gives the same value. The evidence bundle identifies the stored facts and calculations behind this answer.</p>
  </div>
</td></tr></tbody>
</table>

  <script>window.onload = function () { window.print(); };</script>
</body>
</html>`
}

/**
 * Opens the dossier in a new window for printing, or, where pop-ups are
 * blocked (Safari/Firefox/iOS), prints it from a hidden iframe. False if
 * neither was possible.
 */
export function openPrintableDossier(html: string): boolean {
  const printWindow = window.open('', '_blank')
  if (printWindow) {
    printWindow.document.open()
    printWindow.document.write(html)
    printWindow.document.close()
    return true
  }
  const iframe = document.createElement('iframe')
  iframe.style.position = 'fixed'
  iframe.style.right = '0'
  iframe.style.bottom = '0'
  iframe.style.width = '0'
  iframe.style.height = '0'
  iframe.style.border = '0'
  document.body.appendChild(iframe)
  const doc = iframe.contentWindow?.document || iframe.contentDocument
  if (!doc || !iframe.contentWindow) {
    document.body.removeChild(iframe)
    return false
  }
  doc.open()
  doc.write(html)
  doc.close()
  setTimeout(() => {
    iframe.contentWindow?.focus()
    iframe.contentWindow?.print()
    setTimeout(() => {
      document.body.removeChild(iframe)
    }, 1000)
  }, 300)
  return true
}
