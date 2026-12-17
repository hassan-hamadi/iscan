import { useEffect, useRef, useState, type FormEvent } from 'react'
import { AlertCircle, CheckCircle2, ChevronRight, Clock3, FileText, Plus, Quote } from 'lucide-react'
import { useProject } from './projects'
import { request } from './api'
import './evidence.css'

export type Counts = {total: number, pending: number, attention: number}
type Check = {
  id: number
  state: 'queued' | 'running' | 'matched' | 'unmatched' | 'failed'
  quote: string
  start_line: number | null
  end_line: number | null
  queued: string
  finished: string | null
  error: string | null
}
type Item = {id: number, title: string, text: string, digest: string, created: string, checks: Check[]}

export function useEvidence<T>(resource: string) {
  const {project} = useProject()
  const path = 'projects/' + project.id + '/' + resource + '/evidence'
  const [data, setData] = useState<T>()
  const [error, setError] = useState('')
  const [offline, setOffline] = useState(false)
  useEffect(() => {
    let sequence = 0
    let timer: number | undefined
    async function load() {
      const current = ++sequence
      try {
        const items = await request<T>(path)
        if (current === sequence) {
          setData(items)
          setError('')
        }
      } catch (err) {
        if (current === sequence) {
          setData(undefined)
          setError((err as Error).message)
        }
      }
    }
    const events = new EventSource('/api/projects/' + project.id + '/evidence-events')
    events.onmessage = () => {
      window.clearInterval(timer)
      timer = undefined
      setOffline(false)
      load()
    }
    events.onerror = () => {
      setOffline(true)
      if (timer === undefined) {
        load()
        timer = window.setInterval(load, 5000)
      }
    }
    return () => {
      sequence++
      events.close()
      window.clearInterval(timer)
    }
  }, [path, project.id])
  return {path, data, error, offline}
}

const labels = {queued: 'Queued', running: 'Checking', matched: 'Quote found', unmatched: 'No exact match', failed: 'Check failed'}

type CheckLabel = Pick<Check, 'state' | 'start_line' | 'end_line'>

function CheckStatus({check}: {check: CheckLabel}) {
  const Icon = check.state === 'matched' ? CheckCircle2 : check.state === 'unmatched' || check.state === 'failed' ? AlertCircle : Clock3
  return <span className={'quoteStatus ' + check.state}>
    <Icon/>{labels[check.state]}
    {check.start_line && (check.start_line === check.end_line
      ? ' · Line ' + check.start_line : ' · Lines ' + check.start_line + '–' + check.end_line)}
  </span>
}

type Recent = CheckLabel & {id: number, title: string, report: string, report_id: number, result_id: number, queued: string}

export function EvidenceHistory() {
  const {link} = useProject()
  const {data, error, offline} = useEvidence<Recent[]>('history')
  if (!data?.length && !error) return null
  return <section className="evidenceHistory">
    <div className="panelTitle">
      <h2>Recent quote checks</h2>
      <small>{offline ? 'Reconnecting…' : 'Latest 10'}</small>
    </div>
    {error && <p className="inside" role="alert">{error}</p>}
    {data?.map(item => <a key={item.id} className="reportRow"
      href={link('reports/' + item.report_id + '/result/' + item.result_id + '/evidence')}>
      <FileText/>
      <span>
        <strong>{item.title}</strong>
        <small>{item.report} · Result {item.result_id}</small>
        <time>{new Date(item.queued).toLocaleString()}</time>
      </span>
      <CheckStatus check={item}/><ChevronRight/>
    </a>)}
  </section>
}

const actions = {add: 'Save and check quote', retry: 'Check quote', remove: 'Confirm removal'}

function QuoteForm({path, action, initial = '', pending = false, close}: {
  path: string, action: keyof typeof actions, initial?: string, pending?: boolean, close: () => void
}) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const source = useRef<HTMLTextAreaElement>(null)
  function copyQuote() {
    const text = source.current!
    const quote = text.value.slice(text.selectionStart, text.selectionEnd) || text.value
    if (!quote.trim() || quote.length > 4096) {
      setError('Select a passage of 1 to 4,096 characters in the source text.')
      return
    }
    const field = text.form!.elements.namedItem('quote') as HTMLTextAreaElement
    field.value = quote
    field.focus()
    setError('')
  }
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const fields = new FormData(event.currentTarget)
    setBusy(true)
    try {
      const quote = fields.get('quote')
      if (action === 'remove') await request(path, 'DELETE')
      else if (action === 'retry') await request(path + '/checks', 'POST', {quote})
      else await request(path, 'POST', {title: fields.get('title'), text: fields.get('text'), quote})
      close()
    } catch (err) {
      setError((err as Error).message)
      setBusy(false)
    }
  }
  return <form onSubmit={submit} className="quoteForm">
    <fieldset disabled={busy}>
      {action === 'add' && <>
        <label>Source name
          <input type="text" name="title" required maxLength={160} placeholder="Handbook, section 3"/>
        </label>
        <label className="triageNote">Source text
          <textarea ref={source} name="text" required maxLength={65536} rows={5}
            placeholder="Paste the original passage without credentials or secrets"/>
        </label>
        <button className="link" type="button" onClick={copyQuote}><Quote/>Use selection or full text</button>
      </>}
      {action === 'remove' ? <p>Remove this source and its entire check history?</p> :
        <label className="triageNote">Exact quote
          <textarea name="quote" defaultValue={initial} required maxLength={4096} rows={2}
            placeholder="Copy a passage from the source text"/>
        </label>}
      {error && <p role="alert">{error}</p>}
      <div className="evidenceActions">
        <button className={action === 'remove' ? 'dangerButton' : 'primary'} disabled={action === 'retry' && pending}>
          {actions[action]}
        </button>
        <button className="link" type="button" onClick={close}>Cancel</button>
      </div>
    </fieldset>
  </form>
}

function EvidenceItem({item, path}: {item: Item, path: string}) {
  const [action, setAction] = useState<'remove' | 'retry' | null>(null)
  const latest = item.checks[0]
  const pending = latest.state === 'queued' || latest.state === 'running'
  const index = latest.state === 'matched' ? item.text.indexOf(latest.quote) : -1

  return <article className="evidenceItem">
    <div className="evidenceTitle"><strong>{item.title}</strong><CheckStatus check={latest}/></div>
    <blockquote>{latest.quote}</blockquote>
    {latest.error && <p role="alert">{latest.error}</p>}
    {latest.state === 'unmatched' && <p>Check the capitalization, spacing and line breaks against the saved text.</p>}
    <details>
      <summary>View saved source</summary>
      <div className="evidenceText">{index < 0 ? item.text : <>
        {item.text.slice(0, index)}<mark>{latest.quote}</mark>{item.text.slice(index + latest.quote.length)}
      </>}</div>
      <small>Saved {new Date(item.created).toLocaleString()} · SHA-256 <code>{item.digest}</code></small>
    </details>
    <details>
      <summary>Check history ({item.checks.length})</summary>
      {item.checks.map(check => <div className="checkEntry" key={check.id}>
        <CheckStatus check={check}/>
        <small>Queued {new Date(check.queued).toLocaleString()}
          {check.finished && ' · Finished ' + new Date(check.finished).toLocaleString()}</small>
        <div className="pastQuote">{check.quote}</div>
        {check.error && <small>{check.error}</small>}
      </div>)}
    </details>
    {!action && <div className="evidenceActions">
      <button className="link" type="button" disabled={pending} onClick={() => setAction('retry')}>Check again</button>
      <button className="link" type="button" onClick={() => setAction('remove')}>Remove</button>
    </div>}
    {action && <QuoteForm action={action} path={path} initial={latest.quote} pending={pending} close={() => setAction(null)}/>}
  </article>
}

export function EvidencePanel({resultId, focus}: {resultId: number, focus: boolean}) {
  const {data, path, error, offline} = useEvidence<Item[]>('results/' + resultId)
  const [adding, setAdding] = useState(false)
  const panel = useRef<HTMLDivElement>(null)
  useEffect(() => {
    if (focus) {
      panel.current?.focus({preventScroll: true})
      panel.current?.scrollIntoView({block: 'start'})
    }
  }, [focus])
  return <div className="triagePanel evidencePanel" ref={panel} tabIndex={-1} role="region" aria-label="Manual evidence">
    <div className="evidenceTitle">
      <h4><FileText/>Evidence{data?.length ? ' (' + data.length + ')' : ''}</h4>
      {!adding && <button className="link" type="button" onClick={() => setAdding(true)}><Plus/>Add evidence</button>}
    </div>
    <p>Checks find exact quotes in text you paste here. You decide whether the source supports your review. Nothing is sent to a model.</p>
    {offline && <small>Live updates disconnected. Refreshing every five seconds.</small>}
    {error && <p role="alert">{error}</p>}
    {adding && <QuoteForm action="add" path={path} close={() => setAdding(false)}/>}
    {data?.map(item => <EvidenceItem key={item.id} path={path + '/' + item.id} item={item}/>)}
  </div>
}
