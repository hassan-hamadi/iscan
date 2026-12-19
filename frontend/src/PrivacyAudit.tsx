import { useEffect, useState } from 'react'
import { CheckCircle2, Eye, Globe, Laptop, Trash2 } from 'lucide-react'
import { request } from './api'
import { useProject } from './projects'
import { formatRedactions, totalRedactions, type RedactionCounts } from './readScope'

type Transmission = {
  id: number
  attempt_id: number | null
  created: string
  provider: string
  endpoint: string
  model: string
  is_local: boolean
  kind: string
  categories: string[]
  files: string[]
  input_tokens: number | null
  output_tokens: number | null
  note: string | null
  redactions: RedactionCounts
}

type AuditPage = {
  entries: Transmission[]
  more: boolean
  totals: {
    transmissions: number
    providers: Record<string, number>
    categories: Record<string, number>
    distinct_files: number
    redactions: RedactionCounts
  }
}

const KIND_LABELS: Record<string, string> = {
  initial_review: 'Initial review',
  tool_followup: 'Tool follow-up',
  corrective_retry: 'Corrective retry',
  budget_finalize: 'Budget finalize',
  connection_test: 'Connection test',
}

export function PrivacyAudit() {
  const {project} = useProject()
  const [data, setData] = useState<AuditPage>()
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [busy, setBusy] = useState(false)
  const [confirmClear, setConfirmClear] = useState(false)
  const path = 'projects/' + project.id + '/privacy/audit'

  function load() {
    request<AuditPage>(path).then(setData).catch(err => setError((err as Error).message))
  }

  useEffect(() => {
    load()
  }, [path])

  async function loadOlder() {
    if (!data || !data.entries.length) return
    setBusy(true)
    setError('')
    try {
      const page = await request<AuditPage>(path + '?before=' + data.entries.at(-1)!.id)
      setData({entries: [...data.entries, ...page.entries], more: page.more, totals: page.totals})
    } catch (err) {
      setError((err as Error).message)
    } finally {
      setBusy(false)
    }
  }

  async function clearLocal() {
    setBusy(true)
    setError('')
    setNotice('')
    try {
      const res = await request<{notice: string}>('projects/' + project.id + '/privacy/clear-interactions', 'POST')
      setConfirmClear(false)
      setNotice(res.notice)
      load()
    } catch (err) {
      setError((err as Error).message)
    } finally {
      setBusy(false)
    }
  }

  return <section className="connectionHistory privacyAudit">
    <div className="panelTitle">
      <h2><Eye aria-hidden="true"/>Outbound privacy audit</h2>
      {data && <small>
        {data.totals.transmissions} recorded · {data.totals.distinct_files} files · {totalRedactions(data.totals.redactions)} redactions
      </small>}
    </div>
    <div className="inside">
      <p className="privacyAuditIntro">
        Automatic record of which provider received which data categories and file paths for <strong>{project.name}</strong>.
        API keys are never recorded or transmitted in content. Likely secrets in code are replaced with
        [REDACTED:kind] before sending, and the counts are listed below.
      </p>
      {data && totalRedactions(data.totals.redactions) > 0 && <p className="auditNote">
        Redacted in all requests: {formatRedactions(data.totals.redactions)}
      </p>}
      {notice && <p role="status" className="statusNotice"><CheckCircle2 aria-hidden="true"/> {notice}</p>}
      {error && <p role="alert">{error}</p>}
      <div className="privacyClearBar">
        {!confirmClear ? <button type="button" className="dangerButton" disabled={busy}
          onClick={() => {setConfirmClear(true); setNotice(''); setError('')}}>
          <Trash2 aria-hidden="true"/>Clear local model interactions
        </button> : <div className="privacyConfirmBox">
          <p>
            Clear locally stored model interactions (audit entries, AI attempts, model transcripts, and connection tests) for <strong>{project.name}</strong>?
            This deletes local copies held by iscan only and cannot remove data already received by an external provider.
            Saved reports, manual triage, manual evidence, knowledge entries, and spending totals remain intact.
          </p>
          <div className="assessmentActions flushTop">
            <button type="button" className="dangerButton" disabled={busy} onClick={clearLocal}>
              Confirm clear local history
            </button>
            <button type="button" className="link" disabled={busy} onClick={() => setConfirmClear(false)}>Cancel</button>
          </div>
        </div>}
      </div>
    </div>

    {!data && !error && <p className="inside">Loading privacy audit…</p>}
    {data && data.entries.length === 0 && <p className="inside">No outbound model requests recorded for this project yet.</p>}
    {data?.entries.map(item => <div key={item.id} className="auditRow">
      <div className="auditRowTop">
        <strong>
          {item.is_local ? <Laptop aria-hidden="true"/> : <Globe aria-hidden="true"/>}
          {item.provider} · {item.model}
        </strong>
        <small>{KIND_LABELS[item.kind] ?? item.kind}{item.attempt_id ? ` · Attempt #${item.attempt_id}` : ''}</small>
        <time>{new Date(item.created).toLocaleString()}</time>
      </div>
      <div className="auditMeta">
        <code>{item.endpoint}</code>
        <span>{item.is_local ? 'Local' : 'Hosted'}</span>
        {(item.input_tokens !== null || item.output_tokens !== null) && (
          <span>{item.input_tokens ?? '?'} in · {item.output_tokens ?? '?'} out tokens</span>
        )}
      </div>
      {item.categories.length > 0 && <div className="auditTags">
        {item.categories.map(cat => <span key={cat}>{cat.replaceAll('_', ' ')}</span>)}
      </div>}
      {item.files.length > 0 && <div className="auditFiles">
        <small>Files: {item.files.join(', ')}</small>
      </div>}
      {totalRedactions(item.redactions) > 0 && <small className="auditNote">
        Redacted in this request: {formatRedactions(item.redactions)}
      </small>}
      {item.note && <small className="auditNote">{item.note}</small>}
    </div>)}
    {data?.more && <button type="button" className="secondary" disabled={busy} onClick={loadOlder}>Older transmissions</button>}
  </section>
}
