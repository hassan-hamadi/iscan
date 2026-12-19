import { useEffect, useState } from 'react'
import { Bot, FileText, MessageSquareText, Trash2, User, Wrench } from 'lucide-react'
import { request } from './api'
import { useProject } from './projects'

type ToolCall = {id: string, name: string, arguments: unknown}
type TranscriptMessage =
  | {role: 'user', content: string}
  | {role: 'assistant', text?: string, tool_calls?: ToolCall[]}
  | {role: 'tool', tool_call_id: string, name: string, content: string}

type TurnMeta = {
  kind: string
  stop_reason: string | null
  input_tokens: number | null
  output_tokens: number | null
  elapsed_ms: number | null
  error?: string
  status?: number | null
}

type Transcript = {
  attempt_id: number
  state: string
  prompt_version: string
  prompt_digest: string
  messages: TranscriptMessage[]
  turns: TurnMeta[]
  updated: string
}

type TranscriptSummary = {
  attempt_id: number
  result_id: number
  report_id: number
  rule: string
  path: string
  start_line: number
  provider: string
  model: string
  state: string
  created: string
  updated: string
  size_bytes: number
  message_count: number
}

type TranscriptPage = {transcripts: TranscriptSummary[], more: boolean}

const PREVIEW_CHARS = 600

const TURN_LABELS: Record<string, string> = {
  initial_review: 'Initial review',
  tool_followup: 'Tool follow-up',
  corrective_retry: 'Corrective retry',
  budget_finalize: 'Budget finalize',
}

function readable(content: string) {
  try {
    const parsed = JSON.parse(content)
    if (parsed && typeof parsed === 'object' && typeof parsed.numbered_lines === 'string') {
      return `${parsed.path}:${parsed.start_line}-${parsed.end_line}\n${parsed.numbered_lines}`
    }
    return JSON.stringify(parsed, null, 2)
  } catch {
    return content
  }
}

function LongText({text}: {text: string}) {
  const [open, setOpen] = useState(false)
  const long = text.length > PREVIEW_CHARS
  return <>
    <pre className="transcriptText">{open || !long ? text : text.slice(0, PREVIEW_CHARS) + '\n...'}</pre>
    {long && <button type="button" className="link" onClick={() => setOpen(!open)}>
      {open ? 'Show less' : `Show all (${text.length.toLocaleString()} characters)`}
    </button>}
  </>
}

function MessageView({message, index}: {message: TranscriptMessage, index: number}) {
  if (message.role === 'user') {
    return <div className="transcriptMessage">
      <strong><User aria-hidden="true"/>{index === 0 ? 'iscan (first message)' : 'iscan'}</strong>
      <LongText text={readable(message.content)}/>
    </div>
  }
  if (message.role === 'tool') {
    return <div className="transcriptMessage tool">
      <strong><Wrench aria-hidden="true"/>Tool result: {message.name}</strong>
      <LongText text={readable(message.content)}/>
    </div>
  }
  return <div className="transcriptMessage model">
    <strong><Bot aria-hidden="true"/>Model</strong>
    {message.text ? <LongText text={message.text}/> : null}
    {(message.tool_calls ?? []).map(call => <div key={call.id} className="transcriptToolCall">
      <small>Tool call: <code>{call.name}</code></small>
      <LongText text={JSON.stringify(call.arguments, null, 2)}/>
    </div>)}
  </div>
}

export function TranscriptViewer({attemptId}: {attemptId: number}) {
  const {project} = useProject()
  const [data, setData] = useState<Transcript>()
  const [error, setError] = useState('')

  useEffect(() => {
    let cancelled = false
    setData(undefined)
    setError('')
    request<Transcript>(`projects/${project.id}/reviews/${attemptId}/transcript`)
      .then(payload => { if (!cancelled) setData(payload) })
      .catch(err => { if (!cancelled) setError((err as Error).message) })
    return () => { cancelled = true }
  }, [project.id, attemptId])

  if (error) return <p role="alert">{error}</p>
  if (!data) return <p role="status">Loading transcript...</p>
  return <div className="transcriptViewer" role="region" aria-label={'Transcript for attempt ' + attemptId}>
    <small>
      Prompt {data.prompt_version} ({data.prompt_digest.slice(0, 8)}) · {data.messages.length} messages ·
      saved {new Date(data.updated).toLocaleString()}. The system prompt is not repeated here.
    </small>
    {data.turns.length > 0 && <details>
      <summary>Model calls ({data.turns.length})</summary>
      <ol className="transcriptTurns">
        {data.turns.map((turn, i) => <li key={i}>
          {TURN_LABELS[turn.kind] ?? turn.kind}
          {turn.error
            ? ` · failed${turn.status ? ` (HTTP ${turn.status})` : ''}: ${turn.error}`
            : ` · ${turn.input_tokens ?? '?'} in · ${turn.output_tokens ?? '?'} out tokens`
              + (turn.elapsed_ms !== null ? ` · ${turn.elapsed_ms} ms` : '')
              + (turn.stop_reason ? ` · stop: ${turn.stop_reason}` : '')}
        </li>)}
      </ol>
    </details>}
    {data.messages.map((message, i) => <MessageView key={i} message={message} index={i}/>)}
  </div>
}

function formatSize(bytes: number) {
  return bytes < 1024 ? bytes + ' B' : (bytes / 1024).toFixed(1) + ' KB'
}

export function TranscriptHistory() {
  const {project, link} = useProject()
  const [data, setData] = useState<TranscriptPage>()
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [openId, setOpenId] = useState<number | null>(null)
  const [confirmId, setConfirmId] = useState<number | null>(null)
  const path = 'projects/' + project.id + '/transcripts'

  useEffect(() => {
    request<TranscriptPage>(path).then(setData).catch(err => setError((err as Error).message))
  }, [path])

  async function older() {
    if (!data || !data.transcripts.length) return
    setBusy(true)
    setError('')
    try {
      const page = await request<TranscriptPage>(path + '?before=' + data.transcripts.at(-1)!.attempt_id)
      setData({transcripts: [...data.transcripts, ...page.transcripts], more: page.more})
    } catch (err) {
      setError((err as Error).message)
    } finally {
      setBusy(false)
    }
  }

  async function remove(attemptId: number) {
    setBusy(true)
    setError('')
    try {
      await request(`${path}/${attemptId}`, 'DELETE', undefined, 'Could not delete this transcript.')
      setData(prev => prev && {...prev, transcripts: prev.transcripts.filter(t => t.attempt_id !== attemptId)})
      setConfirmId(null)
      if (openId === attemptId) setOpenId(null)
    } catch (err) {
      setError((err as Error).message)
    } finally {
      setBusy(false)
    }
  }

  return <section className="connectionHistory">
    <div className="panelTitle">
      <h2><MessageSquareText aria-hidden="true"/>Model transcripts</h2>
      {data && <small>{data.transcripts.length}{data.more ? '+' : ''} stored</small>}
    </div>
    <p className="inside privacyAuditIntro">
      The messages iscan sent to the model and the replies it received for each AI review attempt in <strong>{project.name}</strong>.
      Deleting a transcript removes the local copy only.
    </p>
    {error && <p className="inside" role="alert">{error}</p>}
    {!data && !error && <p className="inside">Loading transcripts...</p>}
    {data && data.transcripts.length === 0 && <p className="inside">No model transcripts stored for this project yet.</p>}
    {data?.transcripts.map(item => <div key={item.attempt_id} className="auditRow">
      <div className="auditRowTop">
        <strong><FileText aria-hidden="true"/>Attempt #{item.attempt_id} · {item.provider} · {item.model}</strong>
        <small>{item.state}</small>
        <time>{new Date(item.created).toLocaleString()}</time>
      </div>
      <div className="auditMeta">
        <a className="link" href={link(`reports/${item.report_id}/result/${item.result_id}/assessment`)}>
          {item.rule} · {item.path}:{item.start_line}
        </a>
        <span>{item.message_count} messages · {formatSize(item.size_bytes)}</span>
      </div>
      <div className="assessmentActions flushTop">
        <button type="button" className="secondary" onClick={() => setOpenId(openId === item.attempt_id ? null : item.attempt_id)}>
          {openId === item.attempt_id ? 'Hide transcript' : 'View transcript'}
        </button>
        {confirmId === item.attempt_id ? <>
          <button type="button" className="dangerButton" disabled={busy} onClick={() => remove(item.attempt_id)}>
            Confirm delete
          </button>
          <button type="button" className="link" disabled={busy} onClick={() => setConfirmId(null)}>Cancel</button>
        </> : <button type="button" className="iconButton" aria-label={'Delete transcript for attempt ' + item.attempt_id}
          disabled={busy} onClick={() => {setConfirmId(item.attempt_id); setError('')}}>
          <Trash2 aria-hidden="true"/>
        </button>}
      </div>
      {openId === item.attempt_id && <TranscriptViewer attemptId={item.attempt_id}/>}
    </div>)}
    {data?.more && <button type="button" className="secondary" disabled={busy} onClick={older}>Older transcripts</button>}
  </section>
}
