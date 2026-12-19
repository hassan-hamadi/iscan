import { useEffect, useState } from 'react'
import { AlertTriangle, ArrowRight, Eye, RefreshCw, ScanSearch } from 'lucide-react'
import { request } from './api'
import { useProjectStream } from './live'
import { MultiPreview, type MultiPreviewPayload } from './MultiPreview'
import { useProject } from './projects'
import type { SemgrepStatus } from './Settings'

type Stack = 'django' | 'laravel'

type Scan = {
  id: number
  state: 'queued' | 'running' | 'completed' | 'failed'
  stack: Stack
  semgrep_version: string | null
  git_commit: string | null
  report_id: number | null
  results_count: number | null
  errors_count: number | null
  error: string | null
  queued: string
}

type ScanOverview = {
  semgrep: SemgrepStatus
  checkout_ready: boolean
  detected_stack: Stack | null
  stack_candidates: Stack[]
  scans: Scan[]
}

const STACK_LABELS: Record<Stack, string> = {django: 'Django', laravel: 'Laravel'}

/** Run a bundled candidate pack with the local Semgrep against the project's checkout (I1). */
export function ScanPanel() {
  const {project, link} = useProject()
  const {tick} = useProjectStream(project.id, 'review-events')
  const [data, setData] = useState<ScanOverview>()
  const [stack, setStack] = useState<Stack>()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  useEffect(() => {
    if (tick === 0) return
    request<ScanOverview>(`projects/${project.id}/scans`)
      .then(setData)
      .catch(err => setError((err as Error).message))
  }, [project.id, tick])

  const chosen = stack ?? data?.detected_stack ?? 'django'
  const active = data?.scans.find(scan => scan.state === 'queued' || scan.state === 'running')

  async function start() {
    setBusy(true)
    setError('')
    try {
      await request(`projects/${project.id}/scans`, 'POST', {stack: chosen}, 'Could not start the scan.')
      setData(await request<ScanOverview>(`projects/${project.id}/scans`))
    } catch (err) {
      setError((err as Error).message)
    } finally {
      setBusy(false)
    }
  }

  return <section className="inside importForm">
    <div className="panelTitle"><h2>Scan checkout with Semgrep</h2><ScanSearch/></div>
    {!data && !error && <p role="status">Checking Semgrep…</p>}
    {data && !data.semgrep.available && <p role="alert">{data.semgrep.message}</p>}
    {data && !data.checkout_ready && <p>
      Connect a local checkout folder in <a href={link('settings')}>Settings</a> to scan it.
    </p>}
    {data && data.semgrep.available && data.checkout_ready && <>
      <p className="modelIntro">
        Runs Semgrep {data.semgrep.version} locally with the bundled IDOR candidate pack. Nothing is sent to a model.
        {data.detected_stack
          ? ` Detected ${STACK_LABELS[data.detected_stack]}.`
          : data.stack_candidates.length > 1 ? ' Found both Django and Laravel markers; choose a pack.' : ' No stack detected; choose a pack.'}
      </p>
      <label>Rule pack
        <select value={chosen} disabled={busy || Boolean(active)} onChange={e => setStack(e.target.value as Stack)}>
          <option value="django">Django</option>
          <option value="laravel">Laravel</option>
        </select>
      </label>
      <div className="modelActions">
        <button type="button" className="primary" disabled={busy || Boolean(active)} onClick={start}>
          <ScanSearch/>{active ? (active.state === 'queued' ? 'Scan queued…' : 'Scanning…') : 'Scan checkout'}
        </button>
      </div>
    </>}
    {error && <p role="alert">{error}</p>}
    {data && data.scans.length > 0 && <ul className="scanList">
      {data.scans.slice(0, 5).map(scan => <li key={scan.id}>
        <strong>{STACK_LABELS[scan.stack]} scan #{scan.id}</strong> · {scan.state}
        {scan.git_commit && ` · commit ${scan.git_commit.slice(0, 12)}`}
        {scan.state === 'completed' && scan.report_id !== null && <> · {scan.results_count} results{' '}
          <a href={link('review/' + scan.report_id)}>Open review <ArrowRight aria-hidden="true"/></a></>}
        {scan.state === 'failed' && scan.error && <> · {scan.error}</>}
      </li>)}
    </ul>}
  </section>
}

type Staleness = {
  head: string | null
  scanned_commit: string | null
  head_changed: boolean
  counts: {fresh: number, relocatable: number, rescan_recommended: number, unknown: number}
}

/** Warn when saved excerpts no longer match the checkout, and offer a bulk refresh (I7). */
export function StaleBanner({reportId, onRefreshed}: {reportId: number, onRefreshed: () => void}) {
  const {project, link} = useProject()
  const [status, setStatus] = useState<Staleness>()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const base = `projects/${project.id}/reports/${reportId}`

  async function refresh() {
    setBusy(true)
    setError('')
    try {
      setStatus(await request<Staleness>(base + '/refresh', 'POST', {}, 'Could not refresh excerpts.'))
      onRefreshed()
    } catch (err) {
      setError((err as Error).message)
    } finally {
      setBusy(false)
    }
  }

  useEffect(() => {
    if (!project.checkout_path) return
    let cancelled = false
    Promise.all([
      request<Staleness>(base + '/staleness'),
      request<{auto_refresh_stale: boolean}>('settings/review'),
    ]).then(async ([found, settings]) => {
      if (cancelled) return
      if (settings.auto_refresh_stale && found.counts.relocatable > 0) {
        setStatus(await request<Staleness>(base + '/refresh', 'POST', {}, 'Could not refresh excerpts.'))
        onRefreshed()
      } else {
        setStatus(found)
      }
    }).catch(err => !cancelled && setError((err as Error).message))
    return () => { cancelled = true }
    // onRefreshed is a fresh closure each render; the check only needs to rerun for a new report.
  }, [base, project.checkout_path])

  if (error) return <p role="alert">{error}</p>
  if (!status) return null
  const {relocatable, rescan_recommended: rescan} = status.counts
  if (!status.head_changed && relocatable === 0 && rescan === 0) return null
  return <section className="spendWarningBox" role="status">
    <strong><AlertTriangle aria-hidden="true"/>The checkout changed since these excerpts were saved</strong>
    <p>
      {status.head_changed && `Commit ${status.scanned_commit?.slice(0, 12)} was scanned; the checkout is now at ${status.head?.slice(0, 12)}. `}
      {relocatable > 0 && `${relocatable} ${relocatable === 1 ? 'excerpt moved' : 'excerpts moved'} and can be refreshed. `}
      {rescan > 0 && `${rescan} ${rescan === 1 ? 'finding changed' : 'findings changed'} and ${rescan === 1 ? 'needs' : 'need'} a rescan. `}
      AI reviews never send an outdated excerpt.
    </p>
    <div className="modelActions">
      {relocatable > 0 && <button type="button" className="secondary" disabled={busy} onClick={refresh}>
        <RefreshCw/>Refresh excerpts
      </button>}
      {rescan > 0 && <a className="secondary" href={link('reports')}>Rescan in Manual reports</a>}
    </div>
  </section>
}

/** Select results and review them in one batch with a combined outbound preview (I1). */
export function BatchReviewBar({selected, visibleIds, onDone}: {
  selected: number[]
  visibleIds: number[]
  onDone: () => void
}) {
  const {project} = useProject()
  const [preview, setPreview] = useState<MultiPreviewPayload | null>(null)
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState('')
  const [error, setError] = useState('')

  async function open(ids: number[]) {
    setBusy(true)
    setError('')
    setMessage('')
    try {
      setPreview(await request<MultiPreviewPayload>(
        `projects/${project.id}/reviews/batch/preview`, 'POST', {result_ids: ids}, 'Could not build the preview.',
      ))
    } catch (err) {
      setError((err as Error).message)
    } finally {
      setBusy(false)
    }
  }

  async function confirm() {
    if (!preview) return
    setBusy(true)
    setError('')
    try {
      const res = await request<{queued: {result_id: number}[], skipped: {result_id: number, reason: string}[]}>(
        `projects/${project.id}/reviews/batch`, 'POST',
        {items: preview.items.map(item => ({result_id: item.result_id, preview_digest: item.preview_digest}))},
        'Could not queue the reviews.',
      )
      setPreview(null)
      setMessage(`Queued ${res.queued.length} ${res.queued.length === 1 ? 'review' : 'reviews'}.` +
        (res.skipped.length ? ` Skipped ${res.skipped.length}: ${res.skipped[0].reason}` : ''))
      onDone()
    } catch (err) {
      setPreview(null)
      setError((err as Error).message)
    } finally {
      setBusy(false)
    }
  }

  return <div className="batchBar">
    {!preview && <div className="modelActions">
      <button type="button" className="secondary" disabled={busy || selected.length === 0} onClick={() => open(selected)}>
        <Eye/>Preview &amp; review selected ({selected.length})
      </button>
      <button type="button" className="secondary" disabled={busy || visibleIds.length === 0} onClick={() => open(visibleIds)}>
        <Eye/>Preview &amp; review all shown ({visibleIds.length})
      </button>
      <small>Grouped findings are reviewed once, through their group's handler.</small>
    </div>}
    {preview && <MultiPreview preview={preview} busy={busy} verb="review" onConfirm={confirm} onCancel={() => setPreview(null)}/>}
    {message && <p role="status">{message}</p>}
    {error && <p role="alert">{error}</p>}
  </div>
}
