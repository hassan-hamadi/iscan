import { useEffect, useState } from 'react'
import { AlertCircle, CheckCircle2, Clock3, PlugZap } from 'lucide-react'
import { useProject } from './projects'
import { request } from './api'

type Test = {
  id: number
  created: string
  provider: string
  model: string
  elapsed_ms: number
  error: string | null
  input_tokens: number | null
  output_tokens: number | null
  input_rate: number | null
  output_rate: number | null
  estimated_usd: number | null
}
type Page = {tests: Test[], more: boolean}

function price(value: number | null) {
  if (value === null) return 'Cost unavailable'
  if (value > 0 && value < 0.000001) return 'Est. < $0.000001'
  return 'Est. $' + value.toFixed(6)
}

export function ConnectionHistory() {
  const {project, link} = useProject()
  const [data, setData] = useState<Page>()
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const path = 'projects/' + project.id + '/connection-tests'

  useEffect(() => {
    request<Page>(path).then(setData).catch(err => setError(err.message))
  }, [path])

  async function older() {
    if (!data) return
    setBusy(true)
    setError('')
    try {
      const page = await request<Page>(path + '?before=' + data.tests.at(-1)!.id)
      setData({tests: [...data.tests, ...page.tests], more: page.more})
    } catch (err) {
      setError((err as Error).message)
    } finally {
      setBusy(false)
    }
  }

  return <section className="connectionHistory">
    <div className="panelTitle"><h2>Connection tests</h2><a className="link" href={link('settings')}><PlugZap/>Settings</a></div>
    {!data && !error && <p className="inside">Loading tests…</p>}
    {data && !data.tests.length && <p className="inside">No model connections tested in this project yet.</p>}
    {data?.tests.map(test => <div key={test.id} className="testRow">
      <div>
        <strong>{test.provider} · {test.model}</strong>
        <time>{new Date(test.created).toLocaleString()}</time>
      </div>
      <div>
        {test.error
          ? <span className="testFailed"><AlertCircle/>Failed</span>
          : <span className="testPassed"><CheckCircle2/>Connected</span>}
        <small><Clock3/>{test.elapsed_ms} ms</small>
      </div>
      <div>
        {test.input_tokens === null && test.output_tokens === null ? <span>Usage unavailable</span> : <>
          <span>{test.input_tokens ?? '?'} in · {test.output_tokens ?? '?'} out</span>
          <small>{test.input_tokens === null || test.output_tokens === null ? 'Usage incomplete' : 'Tokens'}</small>
        </>}
      </div>
      <div>
        <span>{price(test.estimated_usd)}</span>
        {test.input_rate !== null && <small>${test.input_rate} in · ${test.output_rate} out per 1M</small>}
      </div>
      {test.error && <small className="testError">{test.error}</small>}
    </div>)}
    {error && <p className="inside" role="alert">{error}</p>}
    {data?.more && <button className="secondary" disabled={busy} onClick={older}>Older tests</button>}
  </section>
}
