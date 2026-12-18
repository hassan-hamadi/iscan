import { useEffect, useMemo, useRef, useState, type FormEvent } from 'react'
import {
  AlertCircle, AlertTriangle, ArrowUpRight, CheckCircle2, Clock3, Code2, Eye, FileSearch,
  GitBranch, Globe, HelpCircle, Laptop, MinusCircle, Network, PauseCircle, Play, RefreshCw,
  ShieldCheck, SlidersHorizontal,
} from 'lucide-react'
import { highlightLines } from './highlight'
import { useProject } from './projects'
import { formatPrice, request } from './api'
import { useLiveResource } from './live'
import type { SpendingSummary } from './SpendingSettings'
import './assessment.css'

export type Outcome = 'matches_policy' | 'conflicts_with_policy' | 'open_question'
export type ReviewState = 'queued' | 'running' | 'paused' | 'completed' | 'failed'
export type LayerStatus = 'checked' | 'not_applicable' | 'unread'
export type LayerKey = 'route_middleware' | 'controller_view' | 'policy_permission' | 'model_scope'

export type ReviewSummary = {
  id: number
  state: ReviewState
  raw_outcome: Outcome | null
  final_outcome: Outcome | null
  budget_exhausted: boolean
  pause_reason: string | null
  unread_layers: number
  has_policy_question: boolean
  question_id: number | null
  question_status: 'open' | 'answered' | null
  needs_recheck: boolean
  recheck_reasons: string[]
  model: string
  finished: string | null
  error: string | null
}

type BudgetValues = {
  max_read_calls: number
  max_steps: number
  max_input_tokens: number
  max_lines_per_read: number
}

type CitationRef = {path: string, start_line: number, end_line: number}
type LayerTrace = {
  status: LayerStatus
  summary: string
  evidence: CitationRef[]
  missing_target: string | null
  reason: string | null
}
type LayersChecklist = Record<LayerKey, LayerTrace>
type AssumptionEntry = {statement: string, scope: string, basis: string}
type LedgerEntry = {
  seq: number
  tool: string
  path: string | null
  start_line: number | null
  end_line: number | null
  content_hash: string | null
  detail: string
}
type EvidenceRef = {
  id: number
  path: string
  start_line: number
  end_line: number
  content_hash: string
  text: string
}
type CoverageSummary = {
  checkout: string
  readable_files: number
  walk_truncated: boolean
  skipped_dirs: string[]
  blocked_files: number
  outside_root: number
}
type AttemptKnowledgeLink = {
  entry_id: number | null
  entry_ref_id: number
  version_number: number
  current_version: number | null
  entry_type: string
  relation: string
  title: string | null
  scope: string | null
  status: string | null
  source_removed: boolean
  superseded: boolean
}
type ApplicablePolicy = {
  entry_id: number
  version_id: number
  version: number
  scope: string
  title: string
  body: string
  citation: string
}

export type ReviewAttempt = {
  id: number
  result_id: number
  parent_attempt_id: number | null
  state: ReviewState
  provider: string
  model: string
  prompt_version: string
  prompt_digest: string
  checkout_path: string
  revision: string
  revision_source: string
  confirmed_policy: string
  budget: BudgetValues
  extended_budget: BudgetValues
  read_calls_used: number
  steps_used: number
  input_tokens: number | null
  output_tokens: number | null
  elapsed_ms: number | null
  tokens_per_sec: number | null
  input_rate: number | null
  output_rate: number | null
  estimated_usd: number | null
  reconciled_usd: number
  reserved_usd: number
  budget_exhausted: boolean
  budget_reason: string | null
  pause_reason: string | null
  coverage: CoverageSummary | null
  raw_outcome: Outcome | null
  final_outcome: Outcome | null
  summary: string | null
  layers: LayersChecklist | null
  policy_question: string | null
  assumptions: AssumptionEntry[]
  gatekeeper_notes: string[]
  error: string | null
  queued: string
  started: string | null
  finished: string | null
  read_ledger: LedgerEntry[]
  evidence_refs: EvidenceRef[]
  knowledge_links: AttemptKnowledgeLink[]
  needs_recheck: boolean
  recheck_reasons: string[]
  question_id: number | null
  question_status: 'open' | 'answered' | null
}

type Readiness = {
  ready: boolean
  checkout_path: string | null
  provider: string | null
  endpoint: string | null
  is_local: boolean
  model: string | null
  pricing: {input_rate: number, output_rate: number} | null
  reasons: string[]
}

type ResultReviews = {
  readiness: Readiness
  budget: BudgetValues
  spending: SpendingSummary
  applicable_policies: ApplicablePolicy[]
  attempts: ReviewAttempt[]
}

type OutboundPreviewPayload = {
  destination: {provider: string, endpoint: string, model: string, is_local: boolean}
  prompt_version: string
  prompt_digest: string
  allowed_read_scope: {
    checkout_path: string
    checkout_name: string
    revision: string
    revision_source: string
    allowed_tools: string[]
    blocked_dirs: string[]
    blocked_patterns: string[]
    skipped_dirs: string[]
    budget: BudgetValues
  }
  data_categories: string[]
  initial_files: string[]
  initial_content: Record<string, unknown>
  estimated_initial_input_tokens: number
  pricing: {input_rate: number, output_rate: number} | null
  estimated_first_turn_usd: number | null
  spending: SpendingSummary
}

const LAYER_META: {key: LayerKey, label: string}[] = [
  {key: 'route_middleware', label: 'Route and middleware'},
  {key: 'controller_view', label: 'Controller or view'},
  {key: 'policy_permission', label: 'Policy and permissions'},
  {key: 'model_scope', label: 'Model and query scope'},
]

const OUTCOME_LABELS: Record<Outcome, string> = {
  matches_policy: 'Matches policy',
  conflicts_with_policy: 'Conflicts with policy',
  open_question: 'Open question',
}

const ENTRY_LABELS: Record<string, string> = {
  access_policy: 'Access policy',
  code_observation: 'Code observation',
  assumption: 'Assumption',
  question: 'Question',
  evidence_reference: 'Evidence ref',
}

export function useReviews<T>(resource: string) {
  const {project} = useProject()
  return useLiveResource<T>('projects/' + project.id + '/' + resource + '/reviews', project.id, 'review-events')
}

function OutcomeBadge({state, outcome}: {state: ReviewState, outcome: Outcome | null}) {
  if (state === 'queued' || state === 'running') {
    return <span className="triageBadge">
      <Clock3 aria-hidden="true"/>{state === 'queued' ? 'Queued' : 'Reviewing…'}
    </span>
  }
  if (state === 'paused') {
    return <span className="triageBadge open_question">
      <PauseCircle aria-hidden="true"/>Paused (limit)
    </span>
  }
  if (state === 'failed') {
    return <span className="triageBadge conflicts_with_policy">
      <AlertCircle aria-hidden="true"/>Failed
    </span>
  }
  if (!outcome) return null
  const Icon = outcome === 'matches_policy' ? CheckCircle2 : outcome === 'conflicts_with_policy' ? AlertTriangle : HelpCircle
  return <span className={'triageBadge ' + outcome}>
    <Icon aria-hidden="true"/>{OUTCOME_LABELS[outcome]}
  </span>
}

function CitationViewer({evidence, stack}: {evidence: EvidenceRef, stack?: string}) {
  const lines = useMemo(
    () => highlightLines(evidence.text, evidence.path, stack),
    [evidence.text, evidence.path, stack],
  )
  return <div className="source citationExcerpt">
    <div className="file">
      <span><Code2 aria-hidden="true"/> {evidence.path}:{evidence.start_line}–{evidence.end_line}</span>
      <small>SHA-256 {evidence.content_hash.slice(0, 12)}</small>
    </div>
    <pre tabIndex={0} aria-label={'Cited excerpt ' + evidence.path}><code>
      {lines.map((tokens, i) =>
        <span key={i} data-line={evidence.start_line + i}>
          {tokens.map((token, j) =>
            token.className
              ? <span key={j} className={token.className}>{token.text}</span>
              : token.text)}
        </span>)}
    </code></pre>
  </div>
}

function LayerChecklist({
  layers, evidenceRefs, stack,
}: {
  layers: LayersChecklist
  evidenceRefs: EvidenceRef[]
  stack?: string
}) {
  const [openKey, setOpenKey] = useState<string | null>(null)
  const refMap = new Map<string, EvidenceRef>()
  for (const ref of evidenceRefs) {
    refMap.set(`${ref.path}:${ref.start_line}-${ref.end_line}`, ref)
  }

  return <div className="layersList" aria-label="Authorization layers">
    {LAYER_META.map(({key, label}) => {
      const trace = layers[key]
      const Icon = trace.status === 'checked' ? CheckCircle2 : trace.status === 'unread' ? AlertTriangle : MinusCircle
      const statusLabel = trace.status === 'checked' ? 'Checked' : trace.status === 'unread' ? 'Unread' : 'Not applicable'
      return <div key={key} className={'layerCard ' + trace.status}>
        <div className="layerHeader">
          <strong>{label}</strong>
          <span className={'layerStatus ' + trace.status}><Icon aria-hidden="true"/>{statusLabel}</span>
        </div>
        <p>{trace.summary}</p>
        {trace.status === 'unread' && <div className="unreadBlocker">
          <span>Missing target: <code>{trace.missing_target}</code></span>
          <span>Reason: {trace.reason}</span>
        </div>}
        {trace.evidence.length > 0 && <div className="citationList">
          {trace.evidence.map((ref, idx) => {
            const refKey = `${ref.path}:${ref.start_line}-${ref.end_line}`
            const uniqueKey = `${key}:${idx}:${refKey}`
            const expanded = openKey === uniqueKey
            const labelText = ref.start_line === ref.end_line
              ? `${ref.path}:${ref.start_line}`
              : `${ref.path}:${ref.start_line}–${ref.end_line}`
            return <button key={uniqueKey} type="button" className="citationChip"
              aria-expanded={expanded}
              onClick={() => setOpenKey(expanded ? null : uniqueKey)}>
              <Code2 aria-hidden="true"/>{labelText}
            </button>
          })}
        </div>}
        {trace.evidence.map((ref, idx) => {
          const refKey = `${ref.path}:${ref.start_line}-${ref.end_line}`
          const uniqueKey = `${key}:${idx}:${refKey}`
          if (openKey !== uniqueKey) return null
          const saved = refMap.get(refKey)
          return saved
            ? <CitationViewer key={uniqueKey + ':view'} evidence={saved} stack={stack}/>
            : <small key={uniqueKey + ':missing'}>Saved excerpt removed or unavailable for {refKey}.</small>
        })}
      </div>
    })}
  </div>
}

export function AssessmentPanel({
  resultId, stack, focus,
}: {
  resultId: number
  stack?: string
  focus: boolean
}) {
  const {link} = useProject()
  const {path, data, error, offline} = useReviews<ResultReviews>('results/' + resultId)
  const panel = useRef<HTMLDivElement>(null)
  const [inputRate, setInputRate] = useState('')
  const [outputRate, setOutputRate] = useState('')
  const [busy, setBusy] = useState(false)
  const [submitError, setSubmitError] = useState('')
  const [selectedId, setSelectedId] = useState<number | null>(null)
  const [preview, setPreview] = useState<{payload: OutboundPreviewPayload, body: Record<string, unknown>} | null>(null)

  useEffect(() => {
    if (focus) {
      panel.current?.focus({preventScroll: true})
      panel.current?.scrollIntoView({block: 'start'})
    }
  }, [focus])

  const attempts = data?.attempts ?? []
  const latest = attempts[0]
  const active = latest && (latest.state === 'queued' || latest.state === 'running')
  const displayed = (selectedId !== null ? attempts.find(a => a.id === selectedId) : undefined) ?? latest
  const invalidRates = Boolean(inputRate) !== Boolean(outputRate)
    || [inputRate, outputRate].some(rate => Number(rate) < 0 || Number(rate) > 1_000_000)

  function buildRequestBody(options?: {extendFrom?: ReviewAttempt}) {
    const prices = inputRate && outputRate ? {input: Number(inputRate), output: Number(outputRate)} : null
    const body: Record<string, unknown> = {prices}
    if (options?.extendFrom) body.extend_from_attempt_id = options.extendFrom.id
    return body
  }

  async function openPreview(options?: {extendFrom?: ReviewAttempt}) {
    if (busy || active || invalidRates) return
    setBusy(true)
    setSubmitError('')
    try {
      const body = buildRequestBody(options)
      const payload = await request<OutboundPreviewPayload>(
        path + '/preview', 'POST', body, 'Could not build outbound preview. Check project settings.',
      )
      setPreview({payload, body})
    } catch (err) {
      setSubmitError((err as Error).message)
    } finally {
      setBusy(false)
    }
  }

  async function confirmSend() {
    if (!preview || busy || active) return
    setBusy(true)
    setSubmitError('')
    try {
      await request(path, 'POST', preview.body, 'Could not start AI review. Check project settings and try again.')
      setPreview(null)
      setSelectedId(null)
    } catch (err) {
      setSubmitError((err as Error).message)
    } finally {
      setBusy(false)
    }
  }

  async function resumePaused(attemptId: number) {
    setBusy(true)
    setSubmitError('')
    try {
      await request(`${path}/${attemptId}/resume`, 'POST', undefined, 'Could not resume paused review.')
    } catch (err) {
      setSubmitError((err as Error).message)
    } finally {
      setBusy(false)
    }
  }

  async function finishUnresolved(attemptId: number) {
    setBusy(true)
    setSubmitError('')
    try {
      await request(`${path}/${attemptId}/finish-unresolved`, 'POST', undefined, 'Could not finish paused review.')
    } catch (err) {
      setSubmitError((err as Error).message)
    } finally {
      setBusy(false)
    }
  }

  function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!invalidRates) openPreview()
  }

  const unreadCount = displayed?.layers
    ? Object.values(displayed.layers).filter(l => l.status === 'unread').length
    : 0
  const showExtend = Boolean(
    displayed && (displayed.budget_exhausted || unreadCount > 0 || displayed.state === 'failed')
  )
  const producedAssumptionLinks = (displayed?.knowledge_links ?? []).filter(
    lnk => lnk.entry_type === 'assumption' && lnk.relation === 'produced_assumption' && !lnk.source_removed && lnk.entry_id !== null,
  )

  return <div className="triagePanel assessmentPanel" ref={panel} tabIndex={-1} role="region" aria-label="AI Assessment">
    <div className="assessmentHeader">
      <div className="assessmentTitle">
        <h4><ShieldCheck aria-hidden="true"/>AI Assessment</h4>
        {latest && <OutcomeBadge state={latest.state} outcome={latest.final_outcome}/>}
        {latest?.needs_recheck && <span className="recheckBadge"><AlertTriangle aria-hidden="true"/>Needs recheck</span>}
      </div>
      {attempts.length > 0 && <small>{attempts.length} {attempts.length === 1 ? 'attempt' : 'attempts'}</small>}
    </div>
    <p>
      Traces authorization across routes, views, policies, and model queries using confirmed policies from this project&apos;s knowledge store.
      Preview the outbound destination and scope before sending. Manual triage stays under your control.
    </p>
    {offline && <small>Live review updates disconnected. Refreshing every five seconds.</small>}
    {error && <p role="alert">{error}</p>}

    {data && data.spending.warnings.length > 0 && <div className="spendWarningBox panelSpendWarning" role="status">
      <strong><AlertTriangle aria-hidden="true"/>Spending limit warning</strong>
      <ul>
        {data.spending.warnings.map((w, i) => <li key={i}>{w}</li>)}
      </ul>
    </div>}

    {data && <div className="applicablePolicies">
      <div className="applicablePoliciesHeader">
        <strong><Network aria-hidden="true"/>Applicable confirmed policies ({data.applicable_policies.length})</strong>
        <a className="link" href={link('graph')}>Manage in Knowledge graph <ArrowUpRight/></a>
      </div>
      {data.applicable_policies.length > 0 ? <div className="knowledgeChips">
        {data.applicable_policies.map(pol => <a key={pol.entry_id} className="knowledgeChip" href={link('graph/' + pol.entry_id)}>
          <ShieldCheck aria-hidden="true"/>{pol.title} <small>v{pol.version}</small>
        </a>)}
      </div> : <p>
        No confirmed access policy matches this finding yet. Running a review traces the code layers, keeps the outcome as Open question, and opens a shared question in Questions.
      </p>}
    </div>}

    {data && !data.readiness.ready && <div className="reviewReadiness" role="status">
      <strong>Setup needed before running AI review</strong>
      <ul>
        {data.readiness.reasons.map((reason, i) => <li key={i}>{reason}</li>)}
      </ul>
      <a className="link" href={link('settings')}><SlidersHorizontal aria-hidden="true"/>Open Settings</a>
    </div>}

    {data && <form className="reviewForm" onSubmit={handleSubmit}>
      <fieldset disabled={busy || !!active || !data.readiness.ready}>
        <details className="testPrices">
          <summary>
            Override review cost rates (optional
            {data.readiness.pricing
              ? ` · saved: $${data.readiness.pricing.input_rate} in / $${data.readiness.pricing.output_rate} out per 1M`
              : ' · no saved rates for this model'})
          </summary>
          <div className="settingsRow">
            <label>Input USD / 1M tokens
              <input type="number" min="0" max="1000000" step="any" value={inputRate}
                onChange={e => setInputRate(e.target.value)}/>
            </label>
            <label>Output USD / 1M tokens
              <input type="number" min="0" max="1000000" step="any" value={outputRate}
                onChange={e => setOutputRate(e.target.value)}/>
            </label>
          </div>
        </details>
        {invalidRates && <p role="alert">Enter both rates between 0 and 1,000,000 or clear both fields.</p>}
        <small className="budgetSummary">
          <span>
            Budget: {data.budget.max_read_calls} reads · {data.budget.max_steps} steps · {data.budget.max_input_tokens.toLocaleString()} input tokens · {data.budget.max_lines_per_read} lines/read
            {' · '}Spend today: ${data.spending.usage.day_total_usd.toFixed(4)} / ${data.spending.limits.per_day_usd.toFixed(2)}
          </span>
          <a className="link" href={link('settings')}>Adjust in Settings</a>
        </small>
        {submitError && <p role="alert">{submitError}</p>}
        {!preview && <div className="assessmentActions">
          <button className="primary" disabled={invalidRates || !data.readiness.ready || !!active || busy}>
            <Eye aria-hidden="true"/>{active ? (latest.state === 'queued' ? 'Queued…' : 'Reviewing…') : 'Preview & run AI review'}
          </button>
          {displayed && !active && displayed.state !== 'paused' && <button type="button" className="secondary"
            disabled={invalidRates || !data.readiness.ready || busy}
            onClick={() => openPreview()}>
            <RefreshCw aria-hidden="true"/>Preview retry
          </button>}
          {displayed && showExtend && !active && <button type="button" className="secondary"
            disabled={invalidRates || !data.readiness.ready || busy}
            onClick={() => openPreview({extendFrom: displayed})}>
            Extend allowance ({displayed.extended_budget.max_read_calls} reads) &amp; preview
          </button>}
        </div>}
      </fieldset>
    </form>}

    {preview && <div className="outboundPreview" role="region" aria-label="Outbound privacy preview">
      <h5>
        {preview.payload.destination.is_local ? <Laptop aria-hidden="true"/> : <Globe aria-hidden="true"/>}
        Outbound preview before sending
      </h5>
      <div className="previewGrid">
        <span>
          <strong>Destination:</strong> {preview.payload.destination.provider} · {preview.payload.destination.model}{' '}
          ({preview.payload.destination.is_local ? 'Local loopback' : 'External hosted provider'})
        </span>
        <code>{preview.payload.destination.endpoint}</code>
        <span>
          <strong>Allowed read scope:</strong> {preview.payload.allowed_read_scope.checkout_name}
          {preview.payload.allowed_read_scope.revision ? ` (${preview.payload.allowed_read_scope.revision})` : ''} ·
          up to {preview.payload.allowed_read_scope.budget.max_read_calls} reads, {preview.payload.allowed_read_scope.budget.max_steps} steps, {preview.payload.allowed_read_scope.budget.max_lines_per_read} lines/read
        </span>
        <span>
          <strong>Blocked exclusions:</strong> {preview.payload.allowed_read_scope.blocked_dirs.join(', ')}, {preview.payload.allowed_read_scope.blocked_patterns.join(', ')}
        </span>
        <span>
          <strong>Data categories:</strong> {preview.payload.data_categories.map(c => c.replaceAll('_', ' ')).join(', ')}
        </span>
        {preview.payload.initial_files.length > 0 && (
          <span><strong>Initial file excerpt:</strong> {preview.payload.initial_files.join(', ')}</span>
        )}
        <span>
          <strong>Estimated first-turn cost:</strong>{' '}
          {preview.payload.estimated_first_turn_usd !== null
            ? `$${preview.payload.estimated_first_turn_usd.toFixed(6)} (~${preview.payload.estimated_initial_input_tokens} input tokens)`
            : `Cost unavailable (~${preview.payload.estimated_initial_input_tokens} input tokens; set model pricing in Settings to enforce USD caps)`}
        </span>
      </div>
      {preview.payload.spending.warnings.length > 0 && <div className="spendWarningBox compactBottom">
        <strong><AlertTriangle aria-hidden="true"/>Active spending warning</strong>
        <ul>
          {preview.payload.spending.warnings.map((w, i) => <li key={i}>{w}</li>)}
        </ul>
      </div>}
      <details>
        <summary>Inspect initial outgoing content (JSON)</summary>
        <pre>{JSON.stringify(preview.payload.initial_content, null, 2)}</pre>
      </details>
      <div className="assessmentActions compactTop">
        <button type="button" className="primary" disabled={busy} onClick={confirmSend}>
          <Play aria-hidden="true"/>Confirm and send to {preview.payload.destination.provider}
        </button>
        <button type="button" className="link" disabled={busy} onClick={() => setPreview(null)}>Cancel</button>
      </div>
    </div>}

    {displayed && <div className="attemptCard">
      <div className="assessmentHeader">
        <strong>Attempt #{displayed.id}{displayed.parent_attempt_id ? ` (extended from #${displayed.parent_attempt_id})` : ''}</strong>
        <OutcomeBadge state={displayed.state} outcome={displayed.final_outcome}/>
      </div>

      {displayed.state === 'paused' && <div className="pausedBanner" role="status">
        <strong><PauseCircle aria-hidden="true"/>Paused at spending limit (progress preserved)</strong>
        <p>{displayed.pause_reason}</p>
        <small>
          Preserved progress: {displayed.read_calls_used} reads · {displayed.steps_used} steps · ${displayed.reconciled_usd.toFixed(4)} reconciled so far.
        </small>
        <div className="assessmentActions flushTop">
          <button type="button" className="primary" disabled={busy} onClick={() => resumePaused(displayed.id)}>
            <Play aria-hidden="true"/>Resume review
          </button>
          <a className="secondary" href={link('settings')}><SlidersHorizontal aria-hidden="true"/>Raise limit in Settings</a>
          <button type="button" className="secondary" disabled={busy} onClick={() => finishUnresolved(displayed.id)}>
            Finish with unresolved items
          </button>
        </div>
      </div>}

      {displayed.needs_recheck && <div className="recheckBanner" role="status">
        <strong><AlertTriangle aria-hidden="true"/>Needs recheck</strong>
        <ul>
          {displayed.recheck_reasons.map((reason, i) => <li key={i}>{reason}</li>)}
        </ul>
        {!active && data?.readiness.ready && <div>
          <button type="button" className="secondary" disabled={busy || invalidRates} onClick={() => openPreview()}>
            <RefreshCw aria-hidden="true"/>Preview &amp; recheck with current knowledge
          </button>
        </div>}
      </div>}

      {displayed.error && <p role="alert">{displayed.error}</p>}
      {displayed.summary && <p className="attemptSummary">{displayed.summary}</p>}

      {displayed.gatekeeper_notes.length > 0 && <div className="gatekeeperBanner">
        <strong>
          <AlertTriangle aria-hidden="true"/>
          {displayed.raw_outcome && displayed.final_outcome && displayed.raw_outcome !== displayed.final_outcome
            ? `Gatekeeper adjusted verdict from ${OUTCOME_LABELS[displayed.raw_outcome]} to ${OUTCOME_LABELS[displayed.final_outcome]}`
            : 'Gatekeeper notes'}
        </strong>
        <ul>
          {displayed.gatekeeper_notes.map((note, i) => <li key={i}>{note}</li>)}
        </ul>
      </div>}

      {displayed.policy_question && <div className="policyQuestionBox">
        <strong><HelpCircle aria-hidden="true"/>Policy question</strong>
        <p>{displayed.policy_question}</p>
        {displayed.question_id && <a className="link" href={link('questions/' + displayed.question_id)}>
          {displayed.question_status === 'answered' ? 'View answered question' : 'Answer in Questions tab'} <ArrowUpRight/>
        </a>}
      </div>}

      {displayed.layers && <LayerChecklist key={displayed.id} layers={displayed.layers} evidenceRefs={displayed.evidence_refs} stack={stack}/>}

      {displayed.assumptions.length > 0 && <div className="assumptionsBox">
        <h5>Flagged assumptions (model-inferred, not confirmed policy)</h5>
        {displayed.assumptions.map((item, idx) => {
          const titlePrefix = item.statement.trim().slice(0, 120)
          const linked = producedAssumptionLinks.find(lnk => lnk.title === titlePrefix) ?? producedAssumptionLinks[idx]
          return <div key={idx} className="assumptionItem">
            <strong>{item.statement}</strong>
            <small>
              Scope: {item.scope} · Basis: {item.basis}
              {linked?.entry_id && <> · <a className="link" href={link('graph/' + linked.entry_id)}>Inspect or promote</a></>}
            </small>
          </div>
        })}
      </div>}

      {displayed.knowledge_links.length > 0 && <div className="knowledgeLinksBox">
        <h5>Linked knowledge versions</h5>
        <div className="knowledgeChips">
          {displayed.knowledge_links.map((lnk, idx) => {
            const typeLabel = ENTRY_LABELS[lnk.entry_type] ?? lnk.entry_type
            if (lnk.source_removed || lnk.entry_id === null) {
              return <span key={idx} className="knowledgeChip removed">
                Source removed · {typeLabel} #{lnk.entry_ref_id} (v{lnk.version_number})
              </span>
            }
            const target = lnk.entry_type === 'question'
              ? link('questions/' + lnk.entry_id)
              : link('graph/' + lnk.entry_id)
            return <a key={idx} className={'knowledgeChip' + (lnk.superseded ? ' superseded' : '')} href={target}>
              {typeLabel}: {lnk.title ?? '#' + lnk.entry_id}
              <small>v{lnk.version_number}{lnk.superseded && lnk.current_version ? ` → v${lnk.current_version}` : ''}</small>
            </a>
          })}
        </div>
      </div>}

      <div className="attemptMeta">
        <span>{displayed.provider} · {displayed.model}</span>
        <span>Prompt {displayed.prompt_version} ({displayed.prompt_digest.slice(0, 8)})</span>
        {displayed.revision && <span><GitBranch aria-hidden="true"/>{displayed.revision} ({displayed.revision_source})</span>}
        <span>Reads {displayed.read_calls_used}/{displayed.budget.max_read_calls} · Steps {displayed.steps_used}/{displayed.budget.max_steps}</span>
        {displayed.input_tokens !== null || displayed.output_tokens !== null
          ? <span>{displayed.input_tokens ?? '?'} in · {displayed.output_tokens ?? '?'} out tokens</span>
          : <span>Tokens unavailable</span>}
        {displayed.elapsed_ms !== null && <span><Clock3 aria-hidden="true"/>{displayed.elapsed_ms} ms</span>}
        {displayed.tokens_per_sec !== null && <span>{displayed.tokens_per_sec} tok/s</span>}
        <span>{formatPrice(displayed.estimated_usd)}</span>
        {displayed.coverage && displayed.coverage.skipped_dirs.length > 0 && (
          <span>Skipped dirs: {displayed.coverage.skipped_dirs.join(', ')}</span>
        )}
      </div>

      {displayed.read_ledger.length > 0 && <details>
        <summary>Read ledger ({displayed.read_ledger.length} entries)</summary>
        <div className="ledgerList">
          {displayed.read_ledger.map(entry => <div key={entry.seq} className="ledgerRow">
            <FileSearch aria-hidden="true"/>
            <strong>{entry.tool}</strong>
            {entry.path && <code>
              {entry.path}{entry.start_line ? `:${entry.start_line}–${entry.end_line}` : ''}
            </code>}
            {entry.content_hash && <small>SHA-256 {entry.content_hash.slice(0, 10)}</small>}
            {entry.detail && <small>{entry.detail}</small>}
          </div>)}
        </div>
      </details>}

      {attempts.length > 1 && <details>
        <summary>Attempt history ({attempts.length})</summary>
        <div className="attemptHistoryList">
          {attempts.map(item => <button key={item.id} type="button" className="historyItem"
            aria-current={item.id === displayed.id ? 'true' : undefined}
            onClick={() => setSelectedId(item.id)}>
            <span>
              <strong>Attempt #{item.id}</strong> · {item.provider} / {item.model} · {new Date(item.queued).toLocaleString()}
              {item.needs_recheck && ' · Needs recheck'}
            </span>
            <OutcomeBadge state={item.state} outcome={item.final_outcome}/>
          </button>)}
        </div>
      </details>}
    </div>}
  </div>
}
