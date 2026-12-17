import { useEffect, useRef, useState, type FormEvent } from 'react'
import {
  ArrowLeft, ArrowRight, ChevronRight, Code2, FileJson, Files,
  FolderOpen, GitBranch, Upload, X,
} from 'lucide-react'
import { checkoutName, importReport, type Report, type Summary } from './reports'
import { Workflow } from './Workflow'
import './reports.css'

function ImportForm() {
  const [file, setFile] = useState<File>()
  const [files, setFiles] = useState<File[]>([])
  const folder = useRef<HTMLInputElement>(null)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!file || saving) return
    const fields = new FormData(event.currentTarget)
    setSaving(true)
    setError('')
    try {
      const revision = String(fields.get('revision'))
      const prefix = String(fields.get('prefix') ?? '')
      const id = await importReport(file, files, revision, prefix)
      location.hash = 'review/' + id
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
        <label>Local checkout <small>Optional</small>
          <span className="filePicker">
            <FolderOpen/><span>{checkoutName(files) || 'Select the project folder'}</span><strong>Browse</strong>
            <input type="file" aria-label="Local checkout" multiple ref={folder}
              {...{webkitdirectory: ''}}
              onChange={e => {setFiles(Array.from(e.target.files ?? [])); setError('')}}/>
          </span>
        </label>
        {files.length > 0 && <button type="button" className="link clearFolder" onClick={() => {
          if (folder.current) folder.current.value = ''
          setFiles([])
        }}>
          <X/>Clear folder
        </button>}
        <label>Revision <small>Optional</small>
          <input type="text" name="revision" maxLength={256} placeholder="Commit or tag used for this report"/>
        </label>
        {files.length > 0 && <details>
          <summary>Report uses absolute paths?</summary>
          <label>Original checkout path
            <input type="text" name="prefix" placeholder="/path/to/project"/>
          </label>
        </details>}
        <p>Import JSON on its own to use included excerpts, or add a matching folder to save the referenced lines locally.</p>
        {error && <p role="alert">{error}</p>}
        <button className="primary" disabled={!file || saving}>
          <Upload/>{saving ? 'Importing…' : 'Import report'}
        </button>
      </fieldset>
    </form>
  </section>
}

function useArchive<T>(path: string) {
  const [data, setData] = useState<T>()
  const [error, setError] = useState('')
  useEffect(() => {
    const request = new AbortController()
    fetch(path, {signal: request.signal, cache: 'no-store'})
      .then(response => {
        if (!response.ok) throw new Error()
        return response.json()
      })
      .then(setData)
      .catch(() => {
        if (!request.signal.aborted) setError('Could not open saved data. Check the local server and reload.')
      })
    return () => request.abort()
  }, [path])
  return {data, error}
}

function resultCount(count: number) {
  return count + (count === 1 ? ' result' : ' results')
}

function SavedList() {
  const {data, error} = useArchive<Summary[]>('/api/reports')
  return <section>
    <div className="panelTitle">
      <h2>Saved reports</h2>
      {data && <small>{data.length} saved</small>}
    </div>
    {error && <p className="inside" role="alert">{error}</p>}
    {!error && !data && <p className="inside">Loading reports…</p>}
    {data?.length === 0 && <div className="emptyReports">
      <Files/>
      <h3>Your report library is empty</h3>
      <p>Import a report to review its results here.</p>
    </div>}
    {data?.map(item => <a key={item.id} className="reportRow" href={'#review/' + item.id}>
      <FileJson/>
      <span><strong>{item.name}</strong>
        <small>{item.checkout || 'JSON only'}{item.revision && ' · ' + item.revision}</small>
        <time>{new Date(item.created).toLocaleString()}</time>
      </span>
      <small>{resultCount(item.count)}</small><ChevronRight/>
    </a>)}
  </section>
}

export function ReportHistory() {
  return <main className="reports">
    <div className="heading"><h1>Import history</h1></div>
    <SavedList/>
  </main>
}

function ReportMeta({data}: {data: Summary}) {
  return <div className="reportMeta">
    <span>{data.checkout ? <FolderOpen/> : <FileJson/>}{data.checkout || 'JSON only'}</span>
    {data.revision && <span><GitBranch/>{data.revision}</span>}
    <time>Imported {new Date(data.created).toLocaleString()}</time>
    {data.errors > 0 && <span className="warning">Semgrep reported {data.errors} scan {data.errors === 1 ? 'error' : 'errors'}</span>}
  </div>
}

export function ReportPage({id, index}: {id: string, index?: number}) {
  const {data, error} = useArchive<Report>('/api/reports/' + id)
  if (!data) return <main><p role={error ? 'alert' : 'status'}>{error || 'Opening report…'}</p></main>
  const detail = index !== undefined
  return <main className="reports">
    {detail && <a className="link" href="#reports"><ArrowLeft/>All reports</a>}
    <div className="heading">
      <h1>{data.name}</h1>
      {!detail && <a href={'#reports/' + id} className="secondary">View report <ArrowRight/></a>}
    </div>
    <ReportMeta data={data}/>
    {!detail && <div className="workflowTitle"><h2>Review workflows</h2>
      <small>{resultCount(data.count)}</small>
    </div>}
    {data.count === 0 && <section className="emptyReports">
      <Files/><h3>Report saved with zero results</h3>
    </section>}
    {data.count > 0 && (detail ? <ResultView data={data} index={index}/> : <Workflows data={data}/>)}
  </main>
}

function Workflows({data}: {data: Report}) {
  return data.results.map((item, i) =>
    <section key={i} className="workflow">
      <div className="panelTitle">
        <h3>{item.rule}</h3>
        <small>{item.path}:{item.start}</small>
      </div>
      <Workflow hasSource={item.source !== null} source={'#reports/' + data.id + '/' + i}/>
    </section>)
}

export function LatestReview() {
  const {data, error} = useArchive<Summary[]>('/api/reports')
  if (!data) return <main><p role={error ? 'alert' : 'status'}>{error || 'Loading…'}</p></main>
  if (data.length) return <ReportPage id={String(data[0].id)}/>
  return <main className="reports">
    <div className="heading"><h1>Review</h1></div>
    <section className="emptyReports">
      <Files/>
      <h3>Start your first review</h3>
      <p>Import an existing Semgrep JSON file to see a workflow for each result.</p>
      <a className="primary" href="#reports">Go to manual reports <ArrowRight/></a>
    </section>
  </main>
}

function ResultView({data, index}: {data: Report, index: number}) {
  const list = useRef<HTMLDivElement>(null)
  useEffect(() => {
    const container = list.current
    const active = container?.querySelector<HTMLElement>('[aria-current]')
    if (!container || !active) return
    const top = active.offsetTop
    if (top < container.scrollTop || top + active.offsetHeight > container.scrollTop + container.clientHeight) {
      container.scrollTop = top
    }
  }, [data, index])
  const result = data.results[index]
  return <div className="reportView">
    <section aria-label="Results">
      <div className="panelTitle"><h2>Results</h2><small>{data.count} total</small></div>
      <div className="resultRows" ref={list}>
        {data.results.map((item, i) =>
          <a key={i} className="reportRow" href={'#reports/' + data.id + '/' + i}
            aria-current={i === index ? 'true' : undefined}>
            <span><strong>{item.rule}</strong>
              <small>{item.path}:{item.start}</small>
            </span><ChevronRight/>
          </a>)}
      </div>
    </section>
    {result ? <section className="detail">
      <div className="panelTitle"><h2>Result details</h2><small>{result.severity}</small></div>
      <div className="inside">
        <h3>{result.rule}</h3>
        <p className="answer">{result.message || 'The report contains no message for this result.'}</p>
        <div className="source">
          <div className="file"><Code2/>{result.path}</div>
          <div className="lineReference">
            {result.start === result.end ? 'Line ' + result.start : 'Lines ' + result.start + '–' + result.end}
          </div>
          {result.source === null ?
            <p className="warning">Source unavailable. {result.unavailable}</p> :
            <pre tabIndex={0} aria-label="Saved source"><code>
              {result.source.split('\n').map((text, i) =>
                <span key={i} data-line={result.start + i}>{text}</span>)}
            </code></pre>}
        </div>
        {result.source !== null && <small>{result.origin === 'report' ? 'Excerpt supplied by Semgrep' : 'Checkout snapshot saved at import'}</small>}
      </div>
    </section> : <p>Choose a result from the list.</p>}
  </div>
}

export function Library() {
  return <main className="reports">
    <div className="heading"><h1>Manual reports</h1></div>
    <div className="library"><ImportForm/><SavedList/></div>
  </main>
}
