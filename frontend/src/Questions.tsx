import { useEffect, useRef, useState, type FormEvent } from 'react'
import {
  AlertTriangle, ArrowUpRight, CheckCircle2, Code2, Eye, GitBranch, Globe, HelpCircle,
  Laptop, MessageCircleQuestion, Network, Play, ShieldCheck,
} from 'lucide-react'
import { request } from './api'
import { useProjectStream } from './live'
import { useProject } from './projects'
import type { SpendingSummary } from './SpendingSettings'
import './assessment.css'
import './questions.css'

type AffectedItem = {
  result_id: number
  report_id: number
  rule: string
  path: string
  start: number
  report_name: string
  latest_outcome: string | null
  latest_state: string | null
}

type AnswerPolicy = {
  id: number
  current_version: number
  scope: string
  title: string
  body: string
  citation: string
  updated: string
}

type QuestionItem = {
  id: number
  status: 'open' | 'answered'
  scope: string
  revision: string
  file_path: string
  start_line: number | null
  end_line: number | null
  title: string
  body: string
  citation: string
  updated: string
  affected_results: AffectedItem[]
  answer_policy: AnswerPolicy | null
}

type RecheckResponse = {
  queued: {result_id: number, attempt_id: number}[]
  skipped: {result_id: number, reason: string}[]
}

type RecheckPreviewPayload = {
  destination: {provider: string, endpoint: string, model: string, is_local: boolean}
  allowed_read_scope: {
    checkout_name: string
    revision: string
    blocked_dirs: string[]
    blocked_patterns: string[]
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
  items: {
    result_id: number
    report_id: number
    rule: string
    path: string
    start: number
    initial_content: Record<string, unknown>
  }[]
  skipped: {result_id: number, reason: string}[]
}

function QuestionCard({
  item, focused, onUpdated,
}: {
  item: QuestionItem
  focused: boolean
  onUpdated: () => void
}) {
  const {project, link} = useProject()
  const card = useRef<HTMLElement>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [statusMsg, setStatusMsg] = useState('')
  const [recheckPreview, setRecheckPreview] = useState<RecheckPreviewPayload | null>(null)

  useEffect(() => {
    setRecheckPreview(null)
  }, [project.id, item.id])

  useEffect(() => {
    if (focused) {
      card.current?.focus({preventScroll: true})
      card.current?.scrollIntoView({block: 'start'})
    }
  }, [focused])

  async function submitAnswer(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const fields = new FormData(event.currentTarget)
    setBusy(true)
    setError('')
    setStatusMsg('')
    try {
      const res = await request<{unblocked_result_ids: number[]}>(
        `projects/${project.id}/questions/${item.id}/answer`,
        'POST',
        {
          policy: fields.get('policy'),
          scope: fields.get('scope') ?? item.scope,
          citation: fields.get('citation') ?? '',
          evidence_title: fields.get('evidence_title') ?? '',
          evidence_text: fields.get('evidence_text') ?? '',
        },
      )
      setStatusMsg(
        `Confirmed policy saved. ${res.unblocked_result_ids.length} affected ${res.unblocked_result_ids.length === 1 ? 'item' : 'items'} unblocked for recheck.`
      )
      onUpdated()
    } catch (err) {
      setError((err as Error).message)
    } finally {
      setBusy(false)
    }
  }

  async function openRecheckPreview() {
    setBusy(true)
    setError('')
    setStatusMsg('')
    try {
      const payload = await request<RecheckPreviewPayload>(
        `projects/${project.id}/questions/${item.id}/recheck/preview`,
        'POST',
      )
      setRecheckPreview(payload)
    } catch (err) {
      setError((err as Error).message)
    } finally {
      setBusy(false)
    }
  }

  async function confirmRecheck() {
    setBusy(true)
    setError('')
    setStatusMsg('')
    try {
      const res = await request<RecheckResponse>(
        `projects/${project.id}/questions/${item.id}/recheck`,
        'POST',
      )
      setRecheckPreview(null)
      if (res.queued.length && !res.skipped.length) {
        setStatusMsg(`Queued AI recheck for ${res.queued.length} ${res.queued.length === 1 ? 'item' : 'items'}.`)
      } else if (res.queued.length && res.skipped.length) {
        setStatusMsg(`Queued ${res.queued.length} rechecks; skipped ${res.skipped.length} (${res.skipped[0].reason}).`)
      } else if (res.skipped.length) {
        setError(res.skipped[0].reason)
      } else {
        setStatusMsg('No affected items to recheck.')
      }
      onUpdated()
    } catch (err) {
      setError((err as Error).message)
    } finally {
      setBusy(false)
    }
  }

  return <section ref={card} tabIndex={-1} className={'questionCard' + (focused ? ' highlighted' : '')}>
    <div className="panelTitle">
      <h2>{item.title}</h2>
      <div className="detailHeaderMeta">
        <span className={'entryTypePill question ' + item.status}>
          {item.status === 'open' ? <HelpCircle aria-hidden="true"/> : <CheckCircle2 aria-hidden="true"/>}
          {item.status === 'open' ? 'Open' : 'Answered'}
        </span>
        <a className="link" href={link('graph/' + item.id)}><Network aria-hidden="true"/>Entry #{item.id}</a>
      </div>
    </div>
    <div className="inside">
      <div className="entryMetaLine">
        <span>Scope: <strong>{item.scope || 'project-wide'}</strong></span>
        {item.revision && <span><GitBranch aria-hidden="true"/>{item.revision}</span>}
        {item.file_path && <span><Code2 aria-hidden="true"/>{item.file_path}{item.start_line ? ':' + item.start_line : ''}</span>}
        {item.citation && <span>{item.citation}</span>}
      </div>
      <p className="questionBody">{item.body}</p>

      {item.affected_results.length > 0 && <div className="questionAffected">
        <h4>Affected review items ({item.affected_results.length})</h4>
        {item.affected_results.map(res => <a key={res.result_id} className="linkRow"
          href={link(`reports/${res.report_id}/result/${res.result_id}/assessment`)}>
          <span>
            <strong>{res.rule}</strong> · <small>{res.path}:{res.start} ({res.report_name})</small>
          </span>
          <small>{res.latest_outcome ? res.latest_outcome.replaceAll('_', ' ') : (res.latest_state ?? 'review')} <ArrowUpRight/></small>
        </a>)}
      </div>}

      {statusMsg && <p role="status" className="statusNotice">{statusMsg}</p>}
      {error && <p role="alert">{error}</p>}

      {item.status === 'open' ? <form className="answerForm importForm" onSubmit={submitAnswer}>
        <fieldset disabled={busy}>
          <label>Intended access policy
            <textarea name="policy" required rows={3} maxLength={16000}
              placeholder="Describe in your own words who should have access to this resource and any exceptions"/>
          </label>
          <div className="knowledgeFormRow">
            <label>Policy scope
              <input type="text" name="scope" maxLength={256} defaultValue={item.scope}/>
            </label>
            <label>Citation <small>Optional</small>
              <input type="text" name="citation" maxLength={1000} placeholder="Product spec, team decision, or doc"/>
            </label>
          </div>
          <details>
            <summary>Attach supporting source text (optional)</summary>
            <label>Source title
              <input type="text" name="evidence_title" maxLength={240} placeholder="Handbook or policy passage"/>
            </label>
            <label>Source passage
              <textarea name="evidence_text" rows={3} maxLength={16000}
                placeholder="Paste supporting documentation without credentials or secrets"/>
            </label>
          </details>
          <div className="knowledgeFormActions">
            <button className="primary"><ShieldCheck/>Save confirmed policy</button>
          </div>
        </fieldset>
      </form> : item.answer_policy && <div className="answeredPolicyBox">
        <strong><ShieldCheck aria-hidden="true"/>Confirmed Access policy (v{item.answer_policy.current_version})</strong>
        <p>{item.answer_policy.body}</p>
        <div className="knowledgeFormActions">
          <a className="link" href={link('graph/' + item.answer_policy.id)}>
            Inspect or edit policy #{item.answer_policy.id} <ArrowUpRight/>
          </a>
          {item.affected_results.length > 0 && !recheckPreview && <button type="button" className="secondary" disabled={busy} onClick={openRecheckPreview}>
            <Eye/>Preview &amp; recheck affected items ({item.affected_results.length})
          </button>}
        </div>
        {recheckPreview && <div className="outboundPreview" role="region" aria-label="Outbound recheck preview">
          <h5>
            {recheckPreview.destination.is_local ? <Laptop aria-hidden="true"/> : <Globe aria-hidden="true"/>}
            Outbound preview before rechecking {recheckPreview.items.length} {recheckPreview.items.length === 1 ? 'item' : 'items'}
          </h5>
          <div className="previewGrid">
            <span>
              <strong>Destination:</strong> {recheckPreview.destination.provider} · {recheckPreview.destination.model}{' '}
              ({recheckPreview.destination.is_local ? 'Local loopback' : 'External hosted provider'})
            </span>
            <code>{recheckPreview.destination.endpoint}</code>
            <span>
              <strong>Allowed read scope:</strong> {recheckPreview.allowed_read_scope.checkout_name}
              {recheckPreview.allowed_read_scope.revision ? ` (${recheckPreview.allowed_read_scope.revision})` : ''} ·
              up to {recheckPreview.allowed_read_scope.budget.max_read_calls} reads, {recheckPreview.allowed_read_scope.budget.max_steps} steps, {recheckPreview.allowed_read_scope.budget.max_lines_per_read} lines/read per item
            </span>
            <span>
              <strong>Blocked exclusions:</strong> {recheckPreview.allowed_read_scope.blocked_dirs.join(', ')}, {recheckPreview.allowed_read_scope.blocked_patterns.join(', ')}
            </span>
            <span>
              <strong>Data categories:</strong> {recheckPreview.data_categories.map(c => c.replaceAll('_', ' ')).join(', ')}
            </span>
            {recheckPreview.initial_files.length > 0 && (
              <span><strong>Initial file excerpts:</strong> {recheckPreview.initial_files.join(', ')}</span>
            )}
            <span>
              <strong>Estimated first-turn cost ({recheckPreview.items.length} {recheckPreview.items.length === 1 ? 'item' : 'items'}):</strong>{' '}
              {recheckPreview.total_estimated_first_turn_usd !== null
                ? `$${recheckPreview.total_estimated_first_turn_usd.toFixed(6)} (~${recheckPreview.total_estimated_initial_input_tokens} input tokens)`
                : `Cost unavailable (~${recheckPreview.total_estimated_initial_input_tokens} input tokens; set model pricing in Settings to enforce USD caps)`}
            </span>
            {recheckPreview.skipped.length > 0 && (
              <span><strong>Skipped ({recheckPreview.skipped.length}):</strong> {recheckPreview.skipped[0].reason}</span>
            )}
          </div>
          {recheckPreview.spending.warnings.length > 0 && <div className="spendWarningBox compactBottom">
            <strong><AlertTriangle aria-hidden="true"/>Active spending warning</strong>
            <ul>
              {recheckPreview.spending.warnings.map((w, i) => <li key={i}>{w}</li>)}
            </ul>
          </div>}
          <details>
            <summary>Inspect initial outgoing content ({recheckPreview.items.length} items JSON)</summary>
            <pre>{JSON.stringify(recheckPreview.items.map(it => ({
              result_id: it.result_id,
              rule: it.rule,
              path: it.path,
              start: it.start,
              initial_content: it.initial_content,
            })), null, 2)}</pre>
          </details>
          <div className="assessmentActions compactTop">
            <button type="button" className="primary" disabled={busy} onClick={confirmRecheck}>
              <Play aria-hidden="true"/>Confirm and recheck {recheckPreview.items.length} {recheckPreview.items.length === 1 ? 'item' : 'items'}
            </button>
            <button type="button" className="link" disabled={busy} onClick={() => setRecheckPreview(null)}>Cancel</button>
          </div>
        </div>}
      </div>}
    </div>
  </section>
}

export function QuestionsPage({questionId}: {questionId?: number}) {
  const {project, link} = useProject()
  const [filter, setFilter] = useState<'all' | 'open' | 'answered'>('all')
  const [items, setItems] = useState<QuestionItem[]>()
  const [error, setError] = useState('')
  const {tick, refresh} = useProjectStream(project.id, 'review-events')

  useEffect(() => {
    let cancelled = false
    request<QuestionItem[]>(`projects/${project.id}/questions?status=${filter}`)
      .then(data => {
        if (!cancelled) {
          setItems(data)
          setError('')
        }
      })
      .catch(err => {
        if (!cancelled) setError((err as Error).message)
      })
    return () => { cancelled = true }
  }, [project.id, filter, tick])

  return <main className="reports">
    <div className="heading">
      <h1>Questions</h1>
      <div className="questionFilters" role="group" aria-label="Filter questions">
        {(['all', 'open', 'answered'] as const).map(opt =>
          <button key={opt} type="button" className="questionFilterBtn"
            aria-pressed={filter === opt}
            onClick={() => setFilter(opt)}>
            {opt === 'all' ? 'All' : opt === 'open' ? 'Open' : 'Answered'}
          </button>)}
      </div>
    </div>

    {error && <p role="alert">{error}</p>}
    {!items && !error && <p role="status">Loading questions…</p>}

    {items && items.length === 0 ? <section className="emptyReports">
      <MessageCircleQuestion/>
      <h3>No {filter === 'all' ? '' : filter + ' '}policy questions in {project.name}</h3>
      <p>When AI assessments need intended access rules, shared questions appear here. Answering once saves a confirmed Access policy and unblocks all affected findings.</p>
      <a className="secondary" href={link('graph')}>Open Knowledge graph <ArrowUpRight/></a>
    </section> : items && <div className="questionList">
      {items.map(item => <QuestionCard key={item.id} item={item}
        focused={questionId === item.id}
        onUpdated={refresh}/>)}
    </div>}
  </main>
}
