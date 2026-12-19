import { useEffect, useMemo, useRef, useState, type FormEvent } from 'react'
import {
  AlertTriangle, ArrowLeft, ArrowRight, Check, CheckCircle2, ChevronRight, Circle,
  Code2, Copy, FileJson, Files, FolderOpen, GitBranch, HelpCircle, Search, Trash2, Upload, X,
} from 'lucide-react'
import { highlightLines, markColumnSpan } from './highlight'
import {
  archivePath, checkoutName, deleteReport, distinctValues, filterResults, groupResults, importReport, saveTriage,
  type GroupBy, type Report, type ResultGroup, type ResultTriage, type SavedResult,
  type SourceFilter, type Summary, type TriageFilter, type TriageStatus,
} from './reports'
import { ConnectionHistory } from './ConnectionHistory'
import { PrivacyAudit } from './PrivacyAudit'
import { TranscriptHistory } from './Transcripts'
import { EvidenceHistory, EvidencePanel, useEvidence, type Counts } from './Evidence'
import { AssessmentPanel, useReviews, type ReviewSummary } from './Assessment'
import { Workflow } from './Workflow'
import { BatchReviewBar, ScanPanel, StaleBanner } from './Scans'
import { useProject } from './projects'
import './reports.css'

// Keep drafts in this tab across result switches, filters, and navigation.
const drafts = new Map<number, {reportId: number, status: TriageStatus, note: string}>()

function ImportForm() {
  const {project, link} = useProject()
  const [file, setFile] = useState<File>()
  const [checkoutPath, setCheckoutPath] = useState(project.checkout_path ?? '')
  const [files, setFiles] = useState<File[]>([])
  const folder = useRef<HTMLInputElement>(null)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  const folderName = checkoutName(files)
  const hasCheckout = Boolean(checkoutPath.trim()) || files.length > 0

  function clearFolder() {
    if (folder.current) folder.current.value = ''
    setFiles([])
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!file || saving) return
    const form = event.currentTarget
    const fields = new FormData(form)
    setSaving(true)
    setError('')
    try {
      const revision = String(fields.get('revision'))
      const prefix = String(fields.get('prefix') ?? '')
      const id = await importReport(file, files, revision, prefix, checkoutPath, project.id)
      if (form.isConnected) location.hash = link('review/' + id)
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Import failed. Try again.')
      setSaving(false)
    }
  }

  return <section>
    <div className="panelTitle"><h2>Import report</h2><FileJson/></div>
    <form className="inside importForm" onSubmit={submit}>
      <fieldset disabled={saving}>
        <label>Semgrep JSON
          <span className="filePicker">
            <FileJson/><span>{file?.name ?? 'Select a JSON report'}</span><strong>Browse</strong>
            <input type="file" aria-label="Semgrep JSON" accept=".json,application/json"
              onChange={e => {setFile(e.target.files?.[0]); setError('')}}/>
          </span>
        </label>
        <label>Local checkout path <small>Optional</small>
          <input type="text" name="checkoutPath" maxLength={4096} value={checkoutPath}
            placeholder="/path/to/project"
            onChange={e => {
              const next = e.target.value
              setCheckoutPath(next)
              if (next.trim() && files.length) clearFolder()
              setError('')
            }}/>
        </label>
        <details className="pickerFallback">
          <summary>{files.length > 0 ? 'Browser folder: ' + folderName : 'Or choose a folder in browser'}</summary>
          <label>Browser checkout folder
            <span className="filePicker">
              <FolderOpen/><span>{folderName || 'Select the project folder'}</span><strong>Browse</strong>
              <input type="file" aria-label="Local checkout" multiple ref={folder}
                {...{webkitdirectory: ''}}
                onChange={e => {
                  const picked = Array.from(e.target.files ?? [])
                  setFiles(picked)
                  if (picked.length) setCheckoutPath('')
                  setError('')
                }}/>
            </span>
          </label>
          {files.length > 0 && <button type="button" className="link clearFolder" onClick={clearFolder}>
            <X/>Clear folder
          </button>}
        </details>
        <label>Revision <small>Optional</small>
          <input type="text" name="revision" maxLength={256} placeholder="Commit or tag used for this report"/>
        </label>
        {hasCheckout && <details>
          <summary>Report uses different absolute paths?</summary>
          <label>Original checkout path
            <input type="text" name="prefix" placeholder="/original/path/to/project"/>
          </label>
        </details>}
        <p>{project.checkout_path
          ? 'Clear the path for a JSON-only import. Change the connected folder in Settings.'
          : 'Enter a local folder path to read only the files referenced in the report, or import JSON on its own to use embedded excerpts.'}</p>
        {error && <p role="alert">{error}</p>}
        <button className="primary" disabled={!file || saving}>
          <Upload/>{saving ? 'Importing…' : 'Import report'}
        </button>
      </fieldset>
    </form>
  </section>
}

function useArchive<T>(resource: string) {
  const {project} = useProject()
  const path = '/api/' + archivePath(project.id, resource)
  const [data, setData] = useState<T>()
  const [error, setError] = useState('')
  const [tick, setTick] = useState(0)
  useEffect(() => {
    const request = new AbortController()
    fetch(path, {signal: request.signal, cache: 'no-store'})
      .then(response => {
        if (response.status === 404) throw new Error('This report is no longer available.')
        if (!response.ok) throw new Error('Could not open saved data. Check the local server and reload.')
        return response.json()
      })
      .then(setData)
      .catch(err => {
        if (!request.signal.aborted) {
          setError(err instanceof Error ? err.message : 'Could not open saved data. Check the local server and reload.')
        }
      })
    return () => request.abort()
  }, [path, tick])
  return {data, error, setData, reload: () => setTick(t => t + 1)}
}

function resultCount(count: number) {
  return count + (count === 1 ? ' result' : ' results')
}

function SavedList({onDeleted}: {onDeleted?: (id: number) => void}) {
  const {project, link} = useProject()
  const {data, error, setData} = useArchive<Summary[]>('reports')
  const [confirmId, setConfirmId] = useState<number | null>(null)
  const [deletingId, setDeletingId] = useState<number | null>(null)
  const [deleteError, setDeleteError] = useState('')

  async function confirmDelete(id: number) {
    setDeletingId(id)
    setDeleteError('')
    try {
      await deleteReport(project.id, id)
      for (const [key, draft] of drafts) {
        if (draft.reportId === id) drafts.delete(key)
      }
      setData(items => items?.filter(item => item.id !== id))
      setConfirmId(null)
      onDeleted?.(id)
    } catch (err) {
      setDeleteError(err instanceof Error ? err.message : 'Could not delete this report. Try again.')
    } finally {
      setDeletingId(null)
    }
  }

  return <section>
    <div className="panelTitle">
      <h2>Saved reports</h2>
      {data && <small>{data.length} saved</small>}
    </div>
    {(error || deleteError) && <p className="inside" role="alert">{error || deleteError}</p>}
    {!error && !data && <p className="inside">Loading reports…</p>}
    {data?.length === 0 && <div className="emptyReports">
      <Files/>
      <h3>Your report library is empty</h3>
      <p>Import a report to review its results here.</p>
    </div>}
    {data?.map(item => <div key={item.id} className="savedRow">
      <a className="reportRow" href={link('review/' + item.id)}>
        <FileJson/>
        <span><strong>{item.name}</strong>
          <small>{item.checkout || 'JSON only'}{item.revision && ' · ' + item.revision}</small>
          <time>{new Date(item.created).toLocaleString()}</time>
        </span>
        <small>{resultCount(item.count)}</small><ChevronRight/>
      </a>
      <div className="rowActions">
        {confirmId === item.id ? <>
          <button type="button" className="dangerButton" disabled={deletingId === item.id}
            onClick={() => confirmDelete(item.id)}>
            {deletingId === item.id ? 'Deleting…' : 'Confirm'}
          </button>
          <button type="button" className="link" disabled={deletingId === item.id}
            onClick={() => setConfirmId(null)}>
            Cancel
          </button>
        </> : <button type="button" className="iconButton" aria-label={'Delete ' + item.name}
          onClick={() => {setConfirmId(item.id); setDeleteError('')}}>
          <Trash2/>
        </button>}
      </div>
    </div>)}
  </section>
}

export function ReportHistory({onDeleted}: {onDeleted?: (id: number) => void}) {
  return <main className="reports">
    <div className="heading"><h1>History</h1></div>
    <SavedList onDeleted={onDeleted}/>
    <EvidenceHistory/>
    <ConnectionHistory/>
    <PrivacyAudit/>
    <TranscriptHistory/>
  </main>
}

const triageOptions = [
  {id: 'untriaged', label: 'Untriaged', icon: Circle},
  {id: 'matches_policy', label: 'Matches policy', icon: CheckCircle2},
  {id: 'conflicts_with_policy', label: 'Conflicts with policy', icon: AlertTriangle},
  {id: 'open_question', label: 'Open question', icon: HelpCircle},
] as const

function TriageBadge({triage}: {triage?: ResultTriage | null}) {
  if (!triage || triage.status === 'untriaged') return null
  const option = triageOptions.find(item => item.id === triage.status)
  if (!option) return null
  return <span className={'triageBadge ' + triage.status}>
    <option.icon aria-hidden="true"/>{option.id === 'conflicts_with_policy' ? 'Conflicts' : option.label}
  </span>
}

function ReportMeta({data, triagedCount = 0}: {data: Summary, triagedCount?: number}) {
  return <div className="reportMeta">
    <span>{data.checkout ? <FolderOpen/> : <FileJson/>}{data.checkout || 'JSON only'}</span>
    {data.revision && <span><GitBranch/>{data.revision}</span>}
    <time>Imported {new Date(data.created).toLocaleString()}</time>
    {triagedCount > 0 && <span><CheckCircle2/>{triagedCount} of {data.count} triaged</span>}
    {data.errors > 0 && <span className="warning">Semgrep reported {data.errors} scan {data.errors === 1 ? 'error' : 'errors'}</span>}
  </div>
}

export function ReportPage({id, detail = false, resultId, legacyLink, focusSection}: {
  id: string, detail?: boolean, resultId?: number, legacyLink?: boolean, focusSection?: 'evidence' | 'assessment'
}) {
  const {link} = useProject()
  const {data, error, setData, reload} = useArchive<Report>('reports/' + id)
  const [query, setQuery] = useState('')
  const [surface, setSurface] = useState('')
  const [severity, setSeverity] = useState('')
  const [source, setSource] = useState<SourceFilter>('all')
  const [triage, setTriage] = useState<TriageFilter>('all')
  const [groupBy, setGroupBy] = useState<GroupBy>('none')
  const results = data?.results ?? []

  const triagedCount = useMemo(
    () => results.filter(item => item.triage && item.triage.status !== 'untriaged').length,
    [results],
  )
  const surfaces = useMemo(
    () => distinctValues(results, item => item.metadata?.surface),
    [results],
  )
  const severities = useMemo(
    () => distinctValues(results, item => item.severity),
    [results],
  )
  const filtered = useMemo(
    () => filterResults(results, {query, surface, severity, source, triage}),
    [results, query, surface, severity, source, triage],
  )
  const groups = useMemo(() => groupResults(filtered, groupBy), [filtered, groupBy])
  const hasFilters = Boolean(query.trim() || surface || severity || source !== 'all' || triage !== 'all')

  function clearFilters() {
    setQuery('')
    setSurface('')
    setSeverity('')
    setSource('all')
    setTriage('all')
    setGroupBy('none')
  }

  function handleTriageUpdated(targetId: number, updated: ResultTriage | null) {
    setData(report => report && ({
      ...report,
      results: report.results.map(item => item.id === targetId ? {...item, triage: updated} : item),
    }))
  }

  if (!data) {
    return <main className="reports">
      {error && <a className="link" href={link('reports')}><ArrowLeft/>All reports</a>}
      <p role={error ? 'alert' : 'status'}>{error || 'Opening report…'}</p>
    </main>
  }
  const byId = resultId === undefined ? undefined : results.find(item => item.id === resultId)
  const byPosition = legacyLink && resultId !== undefined ? results[resultId] : undefined
  const ambiguous = byId && byPosition && byId !== byPosition
  const requested = byId ?? byPosition
  const visible = requested && filtered.includes(requested) ? requested : filtered[0]
  const selected = resultId !== undefined && !requested ? undefined : visible
  return <main className="reports">
    {detail && <a className="link" href={link('reports')}><ArrowLeft/>All reports</a>}
    <div className="heading">
      <h1>{data.name}</h1>
      {!detail && <a href={link('reports/' + id)} className="secondary">View report <ArrowRight/></a>}
    </div>
    <ReportMeta data={data} triagedCount={triagedCount}/>
    {data.count > 0 && <div className="filterBar" role="search" aria-label="Filter findings">
      <label className="searchBox">
        <Search aria-hidden="true"/>
        <input type="search" value={query} aria-label="Search findings"
          placeholder="Search file, rule, message, stack, or notes"
          onChange={e => setQuery(e.target.value)}/>
      </label>
      {surfaces.length > 0 && <select aria-label="Filter by surface" value={surface}
        onChange={e => setSurface(e.target.value)}>
        <option value="">All surfaces</option>
        {surfaces.map(value => <option key={value} value={value}>{value}</option>)}
      </select>}
      {severities.length > 1 && <select aria-label="Filter by severity" value={severity}
        onChange={e => setSeverity(e.target.value)}>
        <option value="">All severities</option>
        {severities.map(value => <option key={value} value={value}>{value}</option>)}
      </select>}
      <select aria-label="Filter by source availability" value={source}
        onChange={e => setSource(e.target.value as SourceFilter)}>
        <option value="all">All sources</option>
        <option value="available">Has source</option>
        <option value="missing">Source unavailable</option>
      </select>
      <select aria-label="Filter by triage status" value={triage}
        onChange={e => setTriage(e.target.value as TriageFilter)}>
        <option value="all">All triage</option>
        {triageOptions.map(opt => <option key={opt.id} value={opt.id}>{opt.label}</option>)}
      </select>
      <select aria-label="Group findings" value={groupBy}
        onChange={e => setGroupBy(e.target.value as GroupBy)}>
        <option value="none">No grouping</option>
        <option value="file">Group by file</option>
        <option value="rule">Group by rule</option>
      </select>
      {(hasFilters || groupBy !== 'none') && <button type="button" className="link" onClick={clearFilters}>
        <X/>Clear
      </button>}
    </div>}
    {data.count > 0 && <StaleBanner reportId={data.id} onRefreshed={reload}/>}
    {!detail && <div className="workflowTitle"><h2>Review workflows</h2>
      <small>{hasFilters ? `Showing ${filtered.length} of ${resultCount(data.count)}` : resultCount(data.count)}</small>
    </div>}
    {data.count === 0 && <section className="emptyReports">
      <Files/><h3>Report saved with zero results</h3>
    </section>}
    {ambiguous && <section className="inside">
      <h2>This older link could refer to two results. Choose one to review.</h2>
      {[byId, byPosition].map(item =>
        <a className="reportRow" key={item.id} href={link('reports/' + id + '/result/' + item.id)}>
          {item.rule} · {item.path}:{item.start} · ID {item.id}
        </a>)}
    </section>}
    {!ambiguous && data.count > 0 && (detail
      ? <ResultView reportId={data.id} total={results.length} result={selected} groups={groups}
          focusSection={selected?.id === resultId ? focusSection : undefined}
          matchCount={filtered.length} filtered={hasFilters} onTriageUpdated={handleTriageUpdated}/>
      : <Workflows reportId={data.id} groups={groups} onClear={clearFilters}/>)}
  </main>
}

function Workflows({reportId, groups, onClear}: {reportId: number, groups: ResultGroup[], onClear: () => void}) {
  const {link} = useProject()
  const {data, error, offline} = useEvidence<Record<number, Counts>>('reports/' + reportId)
  const {data: reviewsData, error: reviewsError, offline: reviewsOffline} = useReviews<Record<number, ReviewSummary>>('reports/' + reportId)
  const [selected, setSelected] = useState<number[]>([])
  const visibleIds = groups.flatMap(group => group.entries.map(item => item.id))

  function toggle(id: number) {
    setSelected(current => current.includes(id) ? current.filter(item => item !== id) : [...current, id])
  }
  if (!groups.some(group => group.entries.length)) {
    return <section className="emptyReports">
      <Search/>
      <h3>No findings match these filters</h3>
      <p>Try widening your search or clearing active filters.</p>
      <button type="button" className="secondary" onClick={onClear}>Clear filters</button>
    </section>
  }
  return <>
    {(error || reviewsError) && <p role="alert">{error || reviewsError}</p>}
    {(offline || reviewsOffline) && <p>Live updates disconnected. Refreshing every five seconds.</p>}
    <BatchReviewBar selected={selected.filter(id => visibleIds.includes(id))} visibleIds={visibleIds}
      onDone={() => setSelected([])}/>
    {groups.map(group => <div key={group.label || 'all'} className="workflowGroup">
      {group.label && <div className="groupHeading">
        <strong>{group.label}</strong>
        <small>{resultCount(group.entries.length)}</small>
      </div>}
      {group.entries.map(item =>
        <section key={item.id} className="workflow">
          <div className="panelTitle">
            <label className="selectResult">
              <input type="checkbox" checked={selected.includes(item.id)} onChange={() => toggle(item.id)}
                aria-label={'Select ' + item.rule + ' at ' + item.path + ':' + item.start}/>
              <h3>{item.rule}</h3>
            </label>
            <div className="workflowMeta">
              {item.group && <span className="badge" title={item.group.primary_result_id === item.id
                ? 'Reviewing this finding covers the whole group.'
                : 'Covered when the group handler is reviewed.'}>
                {item.group.primary_result_id === item.id ? 'Group handler' : 'Group'}: {item.group.label} ({item.group.size})
              </span>}
              {item.stale_state === 'rescan_recommended' && <span className="badge warn">Rescan recommended</span>}
              <TriageBadge triage={item.triage}/>
              <small>
                {item.metadata?.stack && item.metadata.stack + ' · '}
                {item.metadata?.surface && item.metadata.surface + ' · '}
                {item.path}:{item.start}
              </small>
            </div>
          </div>
          <Workflow counts={data?.[item.id]} review={reviewsData?.[item.id]} hasSource={item.source !== null} source={link('reports/' + reportId + '/result/' + item.id)}/>
        </section>)}
    </div>)}
  </>
}

export function LatestReview() {
  const {link} = useProject()
  const {data, error} = useArchive<Summary[]>('reports')
  if (!data) return <main><p role={error ? 'alert' : 'status'}>{error || 'Loading…'}</p></main>
  if (data.length) return <ReportPage key={String(data[0].id)} id={String(data[0].id)}/>
  return <main className="reports">
    <div className="heading"><h1>Review</h1></div>
    <section className="emptyReports">
      <Files/>
      <h3>Start your first review</h3>
      <p>Import an existing Semgrep JSON file to see a workflow for each result.</p>
      <a className="primary" href={link('reports')}>Go to manual reports <ArrowRight/></a>
    </section>
  </main>
}

function TriagePanel({
  reportId, result, onSaved,
}: {
  reportId: number
  result: SavedResult
  onSaved: (updated: ResultTriage | null) => void
}) {
  const {project} = useProject()
  const savedStatus: TriageStatus = result.triage?.status ?? 'untriaged'
  const savedNote = result.triage?.note ?? ''
  const [draft, setDraft] = useState(() => drafts.get(result.id))
  const status = draft?.status ?? savedStatus
  const note = draft?.note ?? savedNote
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  const dirty = status !== savedStatus || note.trim() !== savedNote

  function edit(status: TriageStatus, note: string) {
    const next = {reportId, status, note}
    if (status === savedStatus && note.trim() === savedNote) drafts.delete(result.id)
    else drafts.set(result.id, next)
    setDraft(next)
    setError('')
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (saving || !dirty) return
    setSaving(true)
    setError('')
    try {
      const updated = await saveTriage(project.id, result.id, status, note)
      if (drafts.get(result.id) === draft) drafts.delete(result.id)
      setDraft(undefined)
      onSaved(updated)
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not save triage decision. Try again.')
    } finally {
      setSaving(false)
    }
  }

  return <form className="triagePanel" onSubmit={submit}>
    <div className="triageHeader">
      <h4>Manual triage</h4>
      {dirty ? <small>Unsaved draft</small> : result.triage?.updated && <time>Saved {new Date(result.triage.updated).toLocaleString()}</time>}
    </div>
    <div className="triageChoices" role="group" aria-label="Triage status">
      {triageOptions.map(option =>
        <button key={option.id} type="button"
          className={'triageChoice ' + option.id}
          aria-pressed={status === option.id}
          disabled={saving}
          onClick={() => edit(option.id, note)}>
          <option.icon aria-hidden="true"/>{option.label}
        </button>)}
    </div>
    <label className="triageNote">Reviewer note <small>Optional</small>
      <textarea rows={3} maxLength={4096} value={note} disabled={saving}
        placeholder="Record why this matches or conflicts with policy, or what policy detail is missing"
        onChange={e => edit(status, e.target.value)}/>
    </label>
    {error && <p role="alert">{error}</p>}
    <div className="triageFooter">
      <button className="primary" disabled={saving || !dirty}>
        {saving ? 'Saving…' : 'Save triage'}
      </button>
    </div>
  </form>
}

function ResultView({
  reportId, total, result, groups, matchCount, filtered, onTriageUpdated, focusSection,
}: {
  reportId: number
  total: number
  result?: SavedResult
  groups: ResultGroup[]
  matchCount: number
  filtered: boolean
  focusSection?: 'evidence' | 'assessment'
  onTriageUpdated: (id: number, updated: ResultTriage | null) => void
}) {
  const {link} = useProject()
  const list = useRef<HTMLDivElement>(null)
  const [copy, setCopy] = useState<{id: number, success: boolean} | null>(null)
  const activeId = result?.id
  useEffect(() => {
    const container = list.current
    const active = container?.querySelector<HTMLElement>('[aria-current]')
    if (!container || !active) return
    const top = active.offsetTop
    if (top < container.scrollTop || top + active.offsetHeight > container.scrollTop + container.clientHeight) {
      container.scrollTop = top
    }
  }, [groups, activeId])

  useEffect(() => {
    if (copy === null) return
    const timer = window.setTimeout(() => setCopy(null), 1600)
    return () => window.clearTimeout(timer)
  }, [copy])

  const firstLine = result ? (result.source_start ?? result.start) : 0
  const lastLine = result ? (result.source_end ?? result.end) : 0
  const hasContext = result !== undefined && result.source !== null && (firstLine < result.start || lastLine > result.end)
  const emptyRange = result?.start_col !== undefined && result.start === result.end && result.start_col === result.end_col
  const meta = result?.metadata
  const highlightedLines = useMemo(() => {
    if (!result || result.source === null) return null
    return highlightLines(result.source, result.path, result.metadata?.stack)
  }, [result?.id, result?.source, result?.path, result?.metadata?.stack])
  const tags = meta ? [
    meta.stack,
    meta.surface,
    meta.iscan_role,
    meta.category,
    ...(meta.cwe ?? []),
    ...(meta.owasp ?? []),
  ].filter((value): value is string => Boolean(value)) : []
  const lineRange = result
    ? (result.start === result.end ? 'Line ' + result.start : 'Lines ' + result.start + '–' + result.end)
    : ''
  const colRange = result && result.start_col !== undefined && result.end_col !== undefined
    ? ' (cols ' + result.start_col + '–' + result.end_col + ')' : ''

  async function copyLocation(target: SavedResult) {
    try {
      await navigator.clipboard.writeText(target.path + ':' + target.start)
      setCopy({id: target.id, success: true})
    } catch {
      setCopy({id: target.id, success: false})
    }
  }

  return <div className="reportView">
    <section aria-label="Results">
      <div className="panelTitle">
        <h2>Results</h2>
        <small>{filtered ? `${matchCount} of ${total}` : `${total} total`}</small>
      </div>
      <div className="resultRows" ref={list}>
        {matchCount === 0 ? <p className="inside">No findings match these filters.</p> :
          groups.map(group => <div key={group.label || 'all'}>
            {group.label && <div className="groupDivider">
              <span>{group.label}</span>
              <small>{group.entries.length}</small>
            </div>}
            {group.entries.map(item =>
              <a key={item.id} className="reportRow" href={link('reports/' + reportId + '/result/' + item.id)}
                aria-current={item.id === activeId ? 'true' : undefined}>
                <span><strong>{item.rule}</strong>
                  <small>{item.path}:{item.start}</small>
                  <TriageBadge triage={item.triage}/>
                </span><ChevronRight/>
              </a>)}
          </div>)}
      </div>
    </section>
    {result ? <section className="detail">
      <div className="panelTitle">
        <h2>Result details</h2>
        <div className="detailHeaderMeta">
          <TriageBadge triage={result.triage}/>
          <small>{result.severity}</small>
        </div>
      </div>
      <div className="inside">
        <h3>{result.rule}</h3>
        {tags.length > 0 && <div className="metaTags" aria-label="Rule metadata">
          {tags.map((tag, i) => <span key={i}>{tag}</span>)}
        </div>}
        <p className="answer">{result.message || 'The report contains no message for this result.'}</p>
        <div className="source">
          <div className="file">
            <Code2/><span>{result.path}</span>
            <button type="button" className="copyLocation" onClick={() => copyLocation(result)}>
              {copy?.id === result.id ? (copy.success ? <><Check/>Copied</> : 'Copy failed') : <><Copy/>Copy path</>}
            </button>
          </div>
          <div className="lineReference">
            {lineRange}{colRange}
            {hasContext && ' · Showing lines ' + firstLine + '–' + lastLine}
          </div>
          {result.source === null ?
            <p className="warning">Source unavailable. {result.unavailable}</p> :
            <pre tabIndex={0} aria-label="Saved source"><code>
              {(highlightedLines ?? []).map((tokens, i) => {
                const lineNumber = firstLine + i
                const matched = !emptyRange && lineNumber >= result.start && lineNumber <= result.end &&
                  !(lineNumber === result.end && result.end_col === 1)
                const rendered = matched
                  ? markColumnSpan(tokens, lineNumber, result.start, result.end, result.start_col, result.end_col)
                  : tokens
                return <span key={i} data-line={lineNumber}
                  className={hasContext && matched ? 'matchLine' : undefined}>
                  {rendered.map((token, j) =>
                    token.marked
                      ? <mark key={j} className={'matchSpan' + (token.className ? ' ' + token.className : '')}>{token.text}</mark>
                      : token.className
                        ? <span key={j} className={token.className}>{token.text}</span>
                        : token.text)}
                </span>
              })}
            </code></pre>}
        </div>
        {result.source !== null && <small>{result.origin === 'report' ? 'Excerpt supplied by Semgrep' : 'Checkout snapshot saved at import'}</small>}
        {meta?.check_hints && meta.check_hints.length > 0 && <div className="hints">
          <h4>What to check</h4>
          <ul>
            {meta.check_hints.map((hint, i) => <li key={i}>{hint}</li>)}
          </ul>
        </div>}
        <EvidencePanel key={'evidence/' + result.id} resultId={result.id} focus={focusSection === 'evidence'}/>
        <AssessmentPanel key={'assessment/' + result.id} resultId={result.id} stack={result.metadata?.stack} focus={focusSection === 'assessment'}/>
        <TriagePanel key={result.id} reportId={reportId} result={result}
          onSaved={updated => onTriageUpdated(result.id, updated)}/>
      </div>
    </section> : <p>Choose a result from the list.</p>}
  </div>
}

export function Library({onDeleted}: {onDeleted?: (id: number) => void}) {
  return <main className="reports">
    <div className="heading"><h1>Manual reports</h1></div>
    <ScanPanel/>
    <div className="library"><ImportForm/><SavedList onDeleted={onDeleted}/></div>
  </main>
}
