import { AlertTriangle, Globe, Laptop, Play } from 'lucide-react'
import { formatRedactions, ReadScopeDetails, type ReadScope, type RedactionCounts } from './readScope'
import type { SpendingSummary } from './SpendingSettings'
import './assessment.css'

export type MultiPreviewPayload = {
  destination: {provider: string, endpoint: string, model: string, is_local: boolean}
  allowed_read_scope: ReadScope & {
    checkout_name: string
    revision: string
    budget: {
      max_read_calls: number
      max_steps: number
      max_input_tokens: number
      max_lines_per_read: number
    }
  }
  spending: SpendingSummary
  data_categories: string[]
  initial_files: string[]
  total_estimated_initial_input_tokens: number
  total_estimated_first_turn_usd: number | null
  total_redactions: RedactionCounts
  items: {
    result_id: number
    preview_digest: string
    report_id: number
    rule: string
    path: string
    start: number
    initial_content: Record<string, unknown>
    redactions: RedactionCounts
  }[]
  skipped: {result_id: number, reason: string}[]
}

function plural(count: number) {
  return `${count} ${count === 1 ? 'item' : 'items'}`
}

/** One outbound preview for several review items. Nothing is sent until the user confirms. */
export function MultiPreview({preview, busy, verb, onConfirm, onCancel}: {
  preview: MultiPreviewPayload
  busy: boolean
  verb: 'review' | 'recheck'
  onConfirm: () => void
  onCancel: () => void
}) {
  const count = preview.items.length
  return <div className="outboundPreview" role="region" aria-label={`Outbound ${verb} preview`}>
    <h5>
      {preview.destination.is_local ? <Laptop aria-hidden="true"/> : <Globe aria-hidden="true"/>}
      Outbound preview before {verb === 'review' ? 'reviewing' : 'rechecking'} {plural(count)}
    </h5>
    <div className="previewGrid">
      <span>
        <strong>Destination:</strong> {preview.destination.provider} · {preview.destination.model}{' '}
        ({preview.destination.is_local ? 'Local loopback' : 'External hosted provider'})
      </span>
      <code>{preview.destination.endpoint}</code>
      <span>
        <strong>Allowed read scope:</strong> {preview.allowed_read_scope.checkout_name}
        {preview.allowed_read_scope.revision ? ` (${preview.allowed_read_scope.revision})` : ''} ·
        up to {preview.allowed_read_scope.budget.max_read_calls} reads, {preview.allowed_read_scope.budget.max_steps} steps, {preview.allowed_read_scope.budget.max_lines_per_read} lines/read per item
      </span>
      <ReadScopeDetails scope={preview.allowed_read_scope}/>
      <span>
        <strong>Redacted before sending ({plural(count)}):</strong> {formatRedactions(preview.total_redactions)}
      </span>
      <span>
        <strong>Data categories:</strong> {preview.data_categories.map(c => c.replaceAll('_', ' ')).join(', ')}
      </span>
      {preview.initial_files.length > 0 && (
        <span><strong>Initial file excerpts:</strong> {preview.initial_files.join(', ')}</span>
      )}
      <span>
        <strong>Estimated first-turn cost ({plural(count)}):</strong>{' '}
        {preview.total_estimated_first_turn_usd !== null
          ? `$${preview.total_estimated_first_turn_usd.toFixed(6)} (~${preview.total_estimated_initial_input_tokens} input tokens)`
          : `Cost unavailable (~${preview.total_estimated_initial_input_tokens} input tokens; set model pricing in Settings to enforce USD caps)`}
      </span>
      {preview.skipped.length > 0 && <span>
        <strong>Skipped ({preview.skipped.length}):</strong>{' '}
        {preview.skipped.slice(0, 3).map(s => `#${s.result_id}: ${s.reason}`).join(' ')}
        {preview.skipped.length > 3 ? ` and ${preview.skipped.length - 3} more.` : ''}
      </span>}
    </div>
    {preview.spending.warnings.length > 0 && <div className="spendWarningBox compactBottom">
      <strong><AlertTriangle aria-hidden="true"/>Active spending warning</strong>
      <ul>
        {preview.spending.warnings.map((w, i) => <li key={i}>{w}</li>)}
      </ul>
    </div>}
    <details>
      <summary>Inspect initial outgoing content ({count} items JSON)</summary>
      <pre>{JSON.stringify(preview.items.map(it => ({
        result_id: it.result_id,
        rule: it.rule,
        path: it.path,
        start: it.start,
        redactions: it.redactions,
        initial_content: it.initial_content,
      })), null, 2)}</pre>
    </details>
    <div className="assessmentActions compactTop">
      <button type="button" className="primary" disabled={busy} onClick={onConfirm}>
        <Play aria-hidden="true"/>Confirm and {verb} {plural(count)}
      </button>
      <button type="button" className="link" disabled={busy} onClick={onCancel}>Cancel</button>
    </div>
  </div>
}
