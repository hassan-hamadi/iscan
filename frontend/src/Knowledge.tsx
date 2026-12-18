import { useEffect, useState, type FormEvent } from 'react'
import {
  AlertTriangle, ArrowUpRight, BookOpen, CheckCircle2, ChevronRight, Code2,
  Edit3, FileText, GitBranch, HelpCircle, Network, Plus, Search, ShieldCheck,
  Sparkles, Trash2, X,
} from 'lucide-react'
import { request } from './api'
import { useProjectStream } from './live'
import { useProject } from './projects'
import './knowledge.css'

export type EntryType = 'code_observation' | 'access_policy' | 'assumption' | 'question' | 'evidence_reference'

type EntrySummary = {
  id: number
  project_id: number
  entry_type: EntryType
  origin: 'human' | 'model'
  status: 'active' | 'open' | 'answered'
  scope: string
  revision: string
  file_path: string
  start_line: number | null
  end_line: number | null
  content_hash: string | null
  current_version: number
  version_id: number
  title: string
  body: string
  citation: string
  basis: string
  created: string
  updated: string
}

type KnowledgeListPayload = {
  counts: Record<EntryType | 'total', number>
  entries: EntrySummary[]
}

type VersionEntry = {
  id: number
  version: number
  title: string
  body: string
  scope: string
  citation: string
  basis: string
  created: string
}

type RelatedEntry = {
  id: number
  relation: string
  entry_id: number
  entry_type: EntryType
  status: string
  current_version: number
  title: string
  scope: string
}

type AffectedResult = {
  result_id: number
  report_id: number
  rule: string
  path: string
  start: number
  report_name: string
}

type DependentAttempt = {
  attempt_id: number
  version_number: number
  relation: string
  result_id: number
  state: string
  final_outcome: string | null
  finished: string | null
  report_id: number
  rule: string
  path: string
  start: number
  needs_recheck: boolean
}

type EntryDetail = EntrySummary & {
  versions: VersionEntry[]
  outgoing_links: RelatedEntry[]
  incoming_links: RelatedEntry[]
  affected_results: AffectedResult[]
  dependent_attempts: DependentAttempt[]
}

const TYPE_LABELS: Record<EntryType, string> = {
  access_policy: 'Access policy',
  code_observation: 'Code observation',
  assumption: 'Assumption',
  question: 'Question',
  evidence_reference: 'Evidence reference',
}

const RELATION_LABELS: Record<string, string> = {
  answers: 'Answers',
  promoted_from: 'Promoted from',
  supports: 'Supports',
  depends_on: 'Depends on',
  derived_from: 'Derived from',
}

function TypeBadge({type, status}: {type: EntryType, status?: string}) {
  const Icon = type === 'access_policy' ? ShieldCheck
    : type === 'assumption' ? Sparkles
    : type === 'question' ? HelpCircle
    : type === 'evidence_reference' ? FileText
    : Code2
  const cls = 'entryTypePill ' + type + (type === 'question' && status ? ' ' + status : '')
  const text = type === 'question' && status ? `${TYPE_LABELS[type]} (${status})` : TYPE_LABELS[type]
  return <span className={cls}><Icon aria-hidden="true"/>{text}</span>
}

export function KnowledgePage({entryId}: {entryId?: number}) {
  const {project, link} = useProject()
  const [query, setQuery] = useState('')
  const [debouncedQuery, setDebouncedQuery] = useState('')
  const [typeFilter, setTypeFilter] = useState('')
  const [statusFilter, setStatusFilter] = useState('')
  const [list, setList] = useState<KnowledgeListPayload>()
  const [listError, setListError] = useState('')
  const [detail, setDetail] = useState<EntryDetail>()
  const [detailError, setDetailError] = useState('')
  const [creating, setCreating] = useState(false)
  const [editing, setEditing] = useState(false)
  const [promoting, setPromoting] = useState(false)
  const [confirmDelete, setConfirmDelete] = useState(false)
  const [busy, setBusy] = useState(false)
  const [actionError, setActionError] = useState('')
  const [notice, setNotice] = useState('')
  const {tick: refreshTick, refresh} = useProjectStream(project.id, 'review-events')

  useEffect(() => {
    const trimmed = query.trim()
    if (!trimmed) {
      setDebouncedQuery('')
      return
    }
    const timer = window.setTimeout(() => setDebouncedQuery(trimmed), 150)
    return () => window.clearTimeout(timer)
  }, [query])

  useEffect(() => {
    const params = new URLSearchParams()
    if (debouncedQuery) params.set('q', debouncedQuery)
    if (typeFilter) params.set('type', typeFilter)
    if (statusFilter) params.set('status', statusFilter)
    const qs = params.toString() ? '?' + params.toString() : ''
    let cancelled = false
    request<KnowledgeListPayload>('projects/' + project.id + '/knowledge' + qs)
      .then(payload => {
        if (!cancelled) {
          setList(payload)
          setListError('')
        }
      })
      .catch(err => {
        if (!cancelled) setListError((err as Error).message)
      })
    return () => { cancelled = true }
  }, [project.id, debouncedQuery, typeFilter, statusFilter, refreshTick])

  const entries = list?.entries ?? []
  const selectedId = entryId !== undefined
    ? entryId
    : entries[0]?.id

  // Reset inline edit/promote/delete forms only when switching project or selected entry,
  // never when background SSE or polling ticks refresh the entry data.
  useEffect(() => {
    setEditing(false)
    setPromoting(false)
    setConfirmDelete(false)
    setActionError('')
  }, [project.id, selectedId])

  useEffect(() => {
    if (selectedId === undefined) {
      setDetail(undefined)
      setDetailError('')
      return
    }
    let cancelled = false
    request<EntryDetail>('projects/' + project.id + '/knowledge/' + selectedId)
      .then(payload => {
        if (!cancelled) {
          setDetail(payload)
          setDetailError('')
        }
      })
      .catch(err => {
        if (!cancelled) {
          setDetail(undefined)
          setDetailError((err as Error).message)
        }
      })
    return () => { cancelled = true }
  }, [project.id, selectedId, refreshTick])

  async function handleCreate(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const fields = new FormData(event.currentTarget)
    setBusy(true)
    setActionError('')
    setNotice('')
    try {
      const created = await request<EntryDetail>('projects/' + project.id + '/knowledge', 'POST', {
        entry_type: fields.get('entry_type'),
        title: fields.get('title'),
        body: fields.get('body'),
        scope: fields.get('scope') ?? '',
        revision: fields.get('revision') ?? '',
        file_path: fields.get('file_path') ?? '',
        citation: fields.get('citation') ?? '',
        basis: fields.get('basis') ?? '',
      })
      setCreating(false)
      setNotice('Knowledge entry saved.')
      refresh()
      location.hash = link('graph/' + created.id)
    } catch (err) {
      setActionError((err as Error).message)
    } finally {
      setBusy(false)
    }
  }

  async function handleEdit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!detail) return
    const fields = new FormData(event.currentTarget)
    setBusy(true)
    setActionError('')
    setNotice('')
    try {
      const updated = await request<EntryDetail>('projects/' + project.id + '/knowledge/' + detail.id, 'PUT', {
        title: fields.get('title'),
        body: fields.get('body'),
        scope: fields.get('scope') ?? '',
        citation: fields.get('citation') ?? '',
        basis: fields.get('basis') ?? '',
      })
      setDetail(updated)
      setEditing(false)
      setNotice(`Saved version v${updated.current_version}. Dependent assessments are flagged for recheck.`)
      refresh()
    } catch (err) {
      setActionError((err as Error).message)
    } finally {
      setBusy(false)
    }
  }

  async function handlePromote(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!detail) return
    const fields = new FormData(event.currentTarget)
    setBusy(true)
    setActionError('')
    setNotice('')
    try {
      const policy = await request<EntryDetail>('projects/' + project.id + '/knowledge/' + detail.id + '/promote', 'POST', {
        title: fields.get('title'),
        body: fields.get('body'),
        scope: fields.get('scope') ?? '',
        citation: fields.get('citation') ?? 'Confirmed by reviewer',
      })
      setPromoting(false)
      setNotice(`Promoted to confirmed Access policy #${policy.id}.`)
      refresh()
      location.hash = link('graph/' + policy.id)
    } catch (err) {
      setActionError((err as Error).message)
    } finally {
      setBusy(false)
    }
  }

  async function handleDelete() {
    if (!detail) return
    setBusy(true)
    setActionError('')
    setNotice('')
    try {
      await request('projects/' + project.id + '/knowledge/' + detail.id, 'DELETE')
      setConfirmDelete(false)
      setDetail(undefined)
      setNotice('Entry deleted. Content scrubbed from historical run details and dependent reviews flagged for recheck.')
      refresh()
      location.hash = link('graph')
    } catch (err) {
      setActionError((err as Error).message)
    } finally {
      setBusy(false)
    }
  }

  const hasFilters = Boolean(query.trim() || typeFilter || statusFilter)

  return <main className="reports">
    <div className="heading">
      <h1>Knowledge graph</h1>
      <div className="knowledgeControls">
        <button type="button" className="primary" onClick={() => {setCreating(c => !c); setActionError(''); setNotice('')}}>
          {creating ? <><X/>Close form</> : <><Plus/>Add entry</>}
        </button>
      </div>
    </div>

    {notice && <p role="status" className="statusNotice">{notice}</p>}
    {actionError && <p role="alert">{actionError}</p>}

    {creating && <section className="knowledgeCreate">
      <div className="panelTitle"><h2>New knowledge entry</h2><BookOpen/></div>
      <form className="inside importForm" onSubmit={handleCreate}>
        <fieldset disabled={busy}>
          <div className="knowledgeFormRow">
            <label>Entry type
              <select name="entry_type" defaultValue="access_policy">
                <option value="access_policy">Access policy (human confirmed)</option>
                <option value="code_observation">Code observation</option>
                <option value="assumption">Assumption</option>
                <option value="question">Question</option>
                <option value="evidence_reference">Evidence reference</option>
              </select>
            </label>
            <label>Scope <small>Resource or module (blank = project-wide)</small>
              <input type="text" name="scope" maxLength={256} placeholder="e.g. billing, documents, or blank for all"/>
            </label>
          </div>
          <label>Title
            <input type="text" name="title" required maxLength={240} placeholder="Invoice access rule"/>
          </label>
          <label>Description or policy text
            <textarea name="body" required rows={4} maxLength={16000}
              placeholder="Who should have access, to what resource, and under which conditions"/>
          </label>
          <div className="knowledgeFormRow">
            <label>Citation or source <small>Optional</small>
              <input type="text" name="citation" maxLength={1000} placeholder="Handbook, PRD, or reviewer decision"/>
            </label>
            <label>File path <small>Optional</small>
              <input type="text" name="file_path" maxLength={1024} placeholder="billing/views.py"/>
            </label>
          </div>
          <div className="knowledgeFormActions">
            <button className="primary"><Plus/>Save entry</button>
            <button type="button" className="link" onClick={() => setCreating(false)}>Cancel</button>
          </div>
        </fieldset>
      </form>
    </section>}

    <div className="filterBar" role="search" aria-label="Search knowledge entries">
      <label className="searchBox">
        <Search aria-hidden="true"/>
        <input type="search" value={query} aria-label="Search knowledge"
          placeholder="Search policies, observations, assumptions, scopes, or files"
          onChange={e => setQuery(e.target.value)}/>
      </label>
      <select aria-label="Filter by entry type" value={typeFilter} onChange={e => setTypeFilter(e.target.value)}>
        <option value="">All types{list ? ` (${list.counts.total})` : ''}</option>
        {(Object.keys(TYPE_LABELS) as EntryType[]).map(t =>
          <option key={t} value={t}>{TYPE_LABELS[t]}{list ? ` (${list.counts[t]})` : ''}</option>)}
      </select>
      <select aria-label="Filter by status" value={statusFilter} onChange={e => setStatusFilter(e.target.value)}>
        <option value="">All statuses</option>
        <option value="active">Active</option>
        <option value="open">Open</option>
        <option value="answered">Answered</option>
      </select>
      {hasFilters && <button type="button" className="link" onClick={() => {setQuery(''); setTypeFilter(''); setStatusFilter('')}}>
        <X/>Clear
      </button>}
    </div>

    {listError && <p role="alert">{listError}</p>}

    {!list && !listError && <p role="status">Loading knowledge store…</p>}

    {list && list.counts.total === 0 && !creating ? <section className="emptyReports">
      <Network/>
      <h3>No knowledge entries in {project.name} yet</h3>
      <p>Add a confirmed Access policy here, or run an AI assessment to capture code observations, assumptions, and policy questions.</p>
      <button type="button" className="primary" onClick={() => setCreating(true)}><Plus/>Add Access policy</button>
    </section> : list && <div className="reportView">
      <section aria-label="Knowledge entries">
        <div className="panelTitle">
          <h2>Entries</h2>
          <small>{entries.length} shown</small>
        </div>
        <div className="resultRows">
          {entries.length === 0 ? <p className="inside">No entries match your search or filters.</p>
            : entries.map(item => <a key={item.id} className="reportRow"
                href={link('graph/' + item.id)}
                aria-current={item.id === selectedId ? 'true' : undefined}>
                <span>
                  <div className="entryRowBadges">
                    <TypeBadge type={item.entry_type} status={item.status}/>
                    <span className={'entryOriginTag ' + item.origin}>
                      {item.entry_type === 'access_policy' ? 'Confirmed' : item.origin === 'model' ? 'Model' : 'Human'}
                    </span>
                    <small>v{item.current_version}</small>
                  </div>
                  <strong>{item.title}</strong>
                  <small>
                    {item.scope ? `scope: ${item.scope}` : 'project-wide'}
                    {item.file_path && ` · ${item.file_path}${item.start_line ? ':' + item.start_line : ''}`}
                  </small>
                </span>
                <ChevronRight/>
              </a>)}
        </div>
      </section>

      {detailError ? <section className="detail"><div className="inside"><p role="alert">{detailError}</p></div></section>
        : detail ? <section className="detail">
        <div className="panelTitle">
          <h2>Entry #{detail.id}</h2>
          <div className="detailHeaderMeta">
            <TypeBadge type={detail.entry_type} status={detail.status}/>
            <small>v{detail.current_version}</small>
          </div>
        </div>
        <div className="inside">
          <h3>{detail.title}</h3>
          <div className="entryMetaLine">
            <span className={'entryOriginTag ' + detail.origin}>
              {detail.entry_type === 'access_policy' ? 'Human confirmed policy'
                : detail.origin === 'model' ? 'Model inferred' : 'Human authored'}
            </span>
            <span>Scope: <strong>{detail.scope || 'project-wide'}</strong></span>
            {detail.revision && <span><GitBranch aria-hidden="true"/>{detail.revision}</span>}
            {detail.file_path && <span><Code2 aria-hidden="true"/>{detail.file_path}{detail.start_line ? `:${detail.start_line}${detail.end_line && detail.end_line !== detail.start_line ? '–' + detail.end_line : ''}` : ''}</span>}
          </div>

          {!editing && !promoting && <>
            <div className={'entryBodyBox' + (detail.entry_type === 'evidence_reference' ? ' codeExcerpt' : '')}>
              {detail.body}
            </div>
            {detail.citation && <p><small>Citation: {detail.citation}</small></p>}
            {detail.basis && <p><small>Basis: {detail.basis}</small></p>}

            <div className="knowledgeFormActions">
              {detail.entry_type === 'assumption' && <button type="button" className="primary" onClick={() => setPromoting(true)}>
                <ShieldCheck/>Promote to confirmed policy
              </button>}
              {detail.entry_type === 'question' && <a className="secondary" href={link('questions/' + detail.id)}>
                <HelpCircle/>Open in Questions <ArrowUpRight/>
              </a>}
              <button type="button" className="secondary" onClick={() => setEditing(true)}><Edit3/>Edit</button>
              {!confirmDelete ? <button type="button" className="dangerButton" onClick={() => setConfirmDelete(true)}>
                <Trash2/>Delete
              </button> : <>
                <button type="button" className="dangerButton" disabled={busy} onClick={handleDelete}>
                  Confirm delete &amp; scrub history
                </button>
                <button type="button" className="link" disabled={busy} onClick={() => setConfirmDelete(false)}>Cancel</button>
              </>}
            </div>
            {confirmDelete && <p className="warning deleteWarning">
              Deleting removes this entry from active context, scrubs its text from historical run details (leaving a Source removed marker), and flags dependent reviews for recheck.
            </p>}
          </>}

          {editing && <form className="knowledgeEdit importForm" onSubmit={handleEdit}>
            <fieldset disabled={busy}>
              <label>Title
                <input type="text" name="title" required maxLength={240} defaultValue={detail.title}/>
              </label>
              <label>Scope
                <input type="text" name="scope" maxLength={256} defaultValue={detail.scope}/>
              </label>
              <label>Body
                <textarea name="body" required rows={4} maxLength={16000} defaultValue={detail.body}/>
              </label>
              <label>Citation
                <input type="text" name="citation" maxLength={1000} defaultValue={detail.citation}/>
              </label>
              <label>Basis
                <input type="text" name="basis" maxLength={1000} defaultValue={detail.basis}/>
              </label>
              <p>Saving creates version v{detail.current_version + 1} and visibly flags earlier dependent assessments for recheck.</p>
              <div className="knowledgeFormActions">
                <button className="primary">Save v{detail.current_version + 1}</button>
                <button type="button" className="link" onClick={() => setEditing(false)}>Cancel</button>
              </div>
            </fieldset>
          </form>}

          {promoting && <form className="knowledgeEdit importForm" onSubmit={handlePromote}>
            <fieldset disabled={busy}>
              <h4>Promote assumption to confirmed Access policy</h4>
              <label>Policy title
                <input type="text" name="title" required maxLength={240} defaultValue={detail.title}/>
              </label>
              <label>Scope
                <input type="text" name="scope" maxLength={256} defaultValue={detail.scope}/>
              </label>
              <label>Confirmed access policy
                <textarea name="body" required rows={4} maxLength={16000} defaultValue={detail.body}/>
              </label>
              <label>Citation
                <input type="text" name="citation" maxLength={1000} defaultValue={`Confirmed from Assumption #${detail.id}`}/>
              </label>
              <div className="knowledgeFormActions">
                <button className="primary"><CheckCircle2/>Confirm and save policy</button>
                <button type="button" className="link" onClick={() => setPromoting(false)}>Cancel</button>
              </div>
            </fieldset>
          </form>}

          {(detail.outgoing_links.length > 0 || detail.incoming_links.length > 0) && <div className="entrySubSection">
            <h4>Typed relationships</h4>
            {detail.outgoing_links.map(rel => <a key={'out-' + rel.id} className="linkRow" href={link('graph/' + rel.entry_id)}>
              <span><strong>{RELATION_LABELS[rel.relation] ?? rel.relation}</strong> · {rel.title}</span>
              <TypeBadge type={rel.entry_type} status={rel.status}/>
            </a>)}
            {detail.incoming_links.map(rel => <a key={'in-' + rel.id} className="linkRow" href={link('graph/' + rel.entry_id)}>
              <span>{rel.title} · <small>{RELATION_LABELS[rel.relation] ?? rel.relation} this entry</small></span>
              <TypeBadge type={rel.entry_type} status={rel.status}/>
            </a>)}
          </div>}

          {detail.dependent_attempts.length > 0 && <div className="entrySubSection">
            <h4>Dependent AI assessments ({detail.dependent_attempts.length})</h4>
            {detail.dependent_attempts.map((dep, i) => <a key={i} className="linkRow"
              href={link(`reports/${dep.report_id}/result/${dep.result_id}/assessment`)}>
              <span>
                <strong>{dep.rule}</strong> · <small>{dep.path}:{dep.start} · Attempt #{dep.attempt_id} (used v{dep.version_number})</small>
              </span>
              {dep.needs_recheck && <span className="recheckBadge"><AlertTriangle/>Needs recheck</span>}
            </a>)}
          </div>}

          {detail.affected_results.length > 0 && <div className="entrySubSection">
            <h4>Linked findings ({detail.affected_results.length})</h4>
            {detail.affected_results.map(res => <a key={res.result_id} className="linkRow"
              href={link(`reports/${res.report_id}/result/${res.result_id}/assessment`)}>
              <span><strong>{res.rule}</strong> · <small>{res.path}:{res.start} ({res.report_name})</small></span>
              <ArrowUpRight/>
            </a>)}
          </div>}

          <details className="entrySubSection">
            <summary>Version history ({detail.versions.length})</summary>
            {detail.versions.map(v => <div key={v.id} className="versionItem">
              <div><strong>v{v.version}</strong> · {v.title} · <time>{new Date(v.created).toLocaleString()}</time></div>
              <p>{v.body}</p>
              {v.citation && <small>Citation: {v.citation}</small>}
            </div>)}
          </details>
        </div>
      </section> : <p>Select an entry from the list.</p>}
    </div>}
  </main>
}
