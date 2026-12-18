import { useEffect, useState, type FormEvent } from 'react'
import { AlertTriangle, CheckCircle2, DollarSign, Eye, RotateCcw, Save, Trash2 } from 'lucide-react'
import { request } from './api'
import { useProject } from './projects'

export type SpendingLimits = {
  per_run_usd: number
  per_day_usd: number
  per_month_usd: number
  warning_pct: number
  max_concurrency: number
  auto_increase: false
}

export type SpendingUsage = {
  day_reconciled_usd: number
  day_reserved_usd: number
  day_total_usd: number
  day_pct: number
  month_reconciled_usd: number
  month_reserved_usd: number
  month_total_usd: number
  month_pct: number
  active_requests: number
}

export type ModelPricing = {
  provider: string
  model: string
  input_rate: number
  output_rate: number
  updated?: string
}

export type SpendingSummary = {
  factory: SpendingLimits
  limits: SpendingLimits
  usage: SpendingUsage
  warnings: string[]
  pricing: ModelPricing[]
}

export function SpendingSettings({version, onChanged}: {version: number, onChanged: () => void}) {
  const [data, setData] = useState<SpendingSummary>()
  const [perRun, setPerRun] = useState('')
  const [perDay, setPerDay] = useState('')
  const [perMonth, setPerMonth] = useState('')
  const [warnPct, setWarnPct] = useState('')
  const [concurrency, setConcurrency] = useState('')
  const [busy, setBusy] = useState(false)
  const [notice, setNotice] = useState('')
  const [error, setError] = useState('')

  function apply(payload: SpendingSummary) {
    setData(payload)
    setPerRun(String(payload.limits.per_run_usd))
    setPerDay(String(payload.limits.per_day_usd))
    setPerMonth(String(payload.limits.per_month_usd))
    setWarnPct(String(payload.limits.warning_pct))
    setConcurrency(String(payload.limits.max_concurrency))
  }

  useEffect(() => {
    request<SpendingSummary>('settings/spending')
      .then(apply)
      .catch(() => setError('Could not load spending controls.'))
  }, [version])

  async function saveLimits(next: SpendingLimits, message: string) {
    setBusy(true)
    setError('')
    setNotice('')
    try {
      const saved = await request<SpendingSummary>('settings/spending', 'PUT', next)
      apply(saved)
      setNotice(message)
      onChanged()
    } catch (err) {
      setError((err as Error).message)
    } finally {
      setBusy(false)
    }
  }

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const payload: SpendingLimits = {
      per_run_usd: Number(perRun),
      per_day_usd: Number(perDay),
      per_month_usd: Number(perMonth),
      warning_pct: Number(warnPct),
      max_concurrency: Number(concurrency),
      auto_increase: false,
    }
    if (
      [payload.per_run_usd, payload.per_day_usd, payload.per_month_usd].some(v => !Number.isFinite(v) || v < 0 || v > 100000)
      || !Number.isInteger(payload.warning_pct) || payload.warning_pct < 1 || payload.warning_pct > 100
      || !Number.isInteger(payload.max_concurrency) || payload.max_concurrency < 1 || payload.max_concurrency > 8
    ) {
      setError('Check spending limits, warning threshold (1 to 100%), and concurrency (1 to 8).')
      return
    }
    saveLimits(payload, 'Spending limits saved.')
  }

  return <section className="budgetSettings spendingSettings">
    <div className="panelTitle"><h2>Spending limits</h2><DollarSign/></div>
    <form className="inside importForm" onSubmit={submit} onChange={() => {setNotice(''); setError('')}}>
      {!data && !error && <p role="status">Loading spending controls…</p>}
      {data && <fieldset disabled={busy}>
        <p className="modelIntro">
          Tracks estimated USD spend across retries and concurrent requests. At a limit, affected runs pause with progress preserved.
          Automatic increases stay off.
        </p>
        <div className="connectionDetails spendUsageBox">
          <div>
            <strong>Today:</strong> ${data.usage.day_total_usd.toFixed(4)} / ${data.limits.per_day_usd.toFixed(2)} ({data.usage.day_pct}%)
            {data.usage.day_reserved_usd > 0 && <small> · ${data.usage.day_reserved_usd.toFixed(4)} reserved</small>}
          </div>
          <div>
            <strong>This month:</strong> ${data.usage.month_total_usd.toFixed(4)} / ${data.limits.per_month_usd.toFixed(2)} ({data.usage.month_pct}%)
          </div>
          <div>
            <strong>In-flight model calls:</strong> {data.usage.active_requests} / {data.limits.max_concurrency} · <strong>Auto-increase:</strong> Off
          </div>
        </div>
        {data.warnings.length > 0 && <div className="spendWarningBox" role="status">
          <strong><AlertTriangle aria-hidden="true"/>Spending threshold reached</strong>
          <ul>
            {data.warnings.map((w, i) => <li key={i}>{w}</li>)}
          </ul>
        </div>}
        <div className="settingsRow">
          <label>Per run (USD)
            <input type="number" min="0" max="100000" step="any" required value={perRun} onChange={e => setPerRun(e.target.value)}/>
          </label>
          <label>Per day (USD)
            <input type="number" min="0" max="100000" step="any" required value={perDay} onChange={e => setPerDay(e.target.value)}/>
          </label>
          <label>Per month (USD)
            <input type="number" min="0" max="100000" step="any" required value={perMonth} onChange={e => setPerMonth(e.target.value)}/>
          </label>
          <label>Warning threshold (%)
            <input type="number" min="1" max="100" step="1" required value={warnPct} onChange={e => setWarnPct(e.target.value)}/>
          </label>
        </div>
        <label>Concurrent model requests (1 to 8)
          <input type="number" min="1" max="8" step="1" required value={concurrency} onChange={e => setConcurrency(e.target.value)}/>
        </label>
        <div className="modelActions">
          <button className="primary"><Save/>Save spending limits</button>
          <button type="button" className="link" onClick={() => saveLimits(data.factory, 'Spending limits reset to defaults.')}>
            <RotateCcw/>Defaults
          </button>
        </div>
      </fieldset>}
      {notice && <p role="status"><CheckCircle2/>{notice}</p>}
      {error && <p role="alert">{error}</p>}
    </form>
  </section>
}

export function PricingAndPrivacySettings({
  version, activeProvider, onChanged,
}: {
  version: number
  activeProvider?: string
  onChanged: () => void
}) {
  const {project, link} = useProject()
  const [data, setData] = useState<SpendingSummary>()
  const [provider, setProvider] = useState(activeProvider ?? 'OpenAI')
  const [model, setModel] = useState(project.model ?? '')
  const [inputRate, setInputRate] = useState('')
  const [outputRate, setOutputRate] = useState('')
  const [busy, setBusy] = useState(false)
  const [notice, setNotice] = useState('')
  const [error, setError] = useState('')
  const [confirmClear, setConfirmClear] = useState(false)

  useEffect(() => {
    if (activeProvider) setProvider(activeProvider)
  }, [activeProvider])

  useEffect(() => {
    setModel(project.model ?? '')
  }, [project.id, project.model])

  useEffect(() => {
    request<SpendingSummary>('settings/spending')
      .then(setData)
      .catch(() => setError('Could not load model pricing.'))
  }, [version])

  async function savePricing(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const inVal = Number(inputRate)
    const outVal = Number(outputRate)
    if (!model.trim() || !Number.isFinite(inVal) || !Number.isFinite(outVal) || inVal < 0 || outVal < 0) {
      setError('Enter a model ID and valid non-negative USD rates per 1M tokens.')
      return
    }
    setBusy(true)
    setError('')
    setNotice('')
    try {
      const saved = await request<SpendingSummary>('settings/pricing', 'PUT', {
        provider, model: model.trim(), input_rate: inVal, output_rate: outVal,
      })
      setData(saved)
      setNotice(`Saved custom pricing for ${provider} · ${model.trim()}.`)
      onChanged()
    } catch (err) {
      setError((err as Error).message)
    } finally {
      setBusy(false)
    }
  }

  async function removePricing(item: ModelPricing) {
    setBusy(true)
    setError('')
    setNotice('')
    try {
      const qs = new URLSearchParams({provider: item.provider, model: item.model}).toString()
      const saved = await request<SpendingSummary>('settings/pricing?' + qs, 'DELETE')
      setData(saved)
      setNotice(`Removed pricing for ${item.provider} · ${item.model}.`)
      onChanged()
    } catch (err) {
      setError((err as Error).message)
    } finally {
      setBusy(false)
    }
  }

  async function clearInteractions() {
    setBusy(true)
    setError('')
    setNotice('')
    try {
      const res = await request<{notice: string}>('projects/' + project.id + '/privacy/clear-interactions', 'POST')
      setConfirmClear(false)
      setNotice(res.notice)
      onChanged()
    } catch (err) {
      setError((err as Error).message)
    } finally {
      setBusy(false)
    }
  }

  return <section className="budgetSettings">
    <div className="panelTitle"><h2>Model pricing &amp; privacy</h2><Eye/></div>
    <div className="inside importForm">
      <form onSubmit={savePricing} onChange={() => {setNotice(''); setError('')}}>
        <fieldset disabled={busy}>
          <p className="modelIntro">
            Set custom USD per 1M token rates so spending limits enforce automatically. Models without saved rates mark cost unavailable.
          </p>
          <div className="settingsRow">
            <label>Provider
              <select value={provider} onChange={e => setProvider(e.target.value)}>
                {['OpenAI', 'Gemini', 'Anthropic', 'Ollama', 'Custom'].map(p => <option key={p} value={p}>{p}</option>)}
              </select>
            </label>
            <label>Model ID
              <input type="text" required maxLength={256} value={model} placeholder="Exact model ID"
                onChange={e => setModel(e.target.value)}/>
            </label>
          </div>
          <div className="settingsRow">
            <label>Input USD / 1M tokens
              <input type="number" min="0" max="1000000" step="any" required value={inputRate}
                onChange={e => setInputRate(e.target.value)}/>
            </label>
            <label>Output USD / 1M tokens
              <input type="number" min="0" max="1000000" step="any" required value={outputRate}
                onChange={e => setOutputRate(e.target.value)}/>
            </label>
          </div>
          <button className="primary"><Save/>Save model pricing</button>
        </fieldset>
      </form>

      {data && data.pricing.length > 0 && <div className="pricingList">
        {data.pricing.map(item => <div key={`${item.provider}:${item.model}`} className="pricingRow">
          <span><strong>{item.provider}</strong> · {item.model} <small>(${item.input_rate} in · ${item.output_rate} out / 1M)</small></span>
          <button type="button" className="iconButton" aria-label={`Remove pricing for ${item.model}`}
            disabled={busy} onClick={() => removePricing(item)}>
            <Trash2/>
          </button>
        </div>)}
      </div>}

      <div className="privacyControlsBlock">
        <a className="link" href={link('history')}><Eye aria-hidden="true"/>View outbound privacy audit in History</a>
        {!confirmClear ? <button type="button" className="dangerButton" disabled={busy}
          onClick={() => {setConfirmClear(true); setNotice(''); setError('')}}>
          <Trash2 aria-hidden="true"/>Clear local model interactions for {project.name}
        </button> : <div className="privacyConfirmBox">
          <p>
            Clears local copies of model attempts, outbound audit logs, and connection tests in iscan only.
            External providers are unaffected. Reports, manual triage, knowledge entries, and active spending totals stay intact.
          </p>
          <div className="modelActions">
            <button type="button" className="dangerButton" disabled={busy} onClick={clearInteractions}>
              Confirm clear local history
            </button>
            <button type="button" className="link" disabled={busy} onClick={() => setConfirmClear(false)}>Cancel</button>
          </div>
        </div>}
      </div>
      {notice && <p role="status"><CheckCircle2/>{notice}</p>}
      {error && <p role="alert">{error}</p>}
    </div>
  </section>
}
