import { useEffect, useState, type FormEvent } from 'react'
import {
  CheckCircle2, FolderGit2, KeyRound, Plus, RotateCcw, Save, SlidersHorizontal,
  Unplug, PlugZap, Trash2,
} from 'lucide-react'
import { PricingAndPrivacySettings, SpendingSettings } from './SpendingSettings'
import { projectLink, useProject, type Project } from './projects'
import { request } from './api'
import './settings.css'

type Props = {onSaved: (p: Project) => void}

type IgnoreRulesInfo = {
  default_ignores: string[]
  blocked_dirs: string[]
  blocked_patterns: string[]
  max_patterns: number
  max_pattern_length: number
}

export function ProjectForm({create = false, onSaved}: Props & {create?: boolean}) {
  const {project, link} = useProject()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [saved, setSaved] = useState(false)
  const [rules, setRules] = useState<IgnoreRulesInfo>()
  const overrides = create ? {extra: [], unignore: []} : project.ignore_overrides
  const overridesKey = project.id + JSON.stringify(overrides)

  useEffect(() => {
    request<IgnoreRulesInfo>('settings/ignore-rules')
      .then(setRules)
      .catch(() => setError('Could not load the default ignore list. Ignore rules are unchanged when you save.'))
  }, [])

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const form = event.currentTarget
    setBusy(true)
    setError('')
    try {
      const fields = new FormData(form)
      const data: Record<string, unknown> = {name: fields.get('name'), checkout_path: fields.get('checkout_path')}
      // Without the default list loaded the form cannot show every choice, so leave saved rules unchanged.
      if (rules) data.ignore_overrides = {
        extra: String(fields.get('ignore_extra') ?? '').split('\n').map(line => line.trim()).filter(Boolean),
        unignore: fields.getAll('ignore_unignore').map(String),
      }
      const result = await request<Project>(create ? 'projects' : 'projects/' + project.id, create ? 'POST' : 'PUT', data)
      onSaved(result)
      if (create && form.isConnected) location.hash = projectLink(result.id, 'settings')
      setSaved(true)
    } catch (err) {
      setError((err as Error).message)
    } finally {
      setBusy(false)
    }
  }

  return <section>
    <div className="panelTitle"><h2>Project details</h2><FolderGit2/></div>
    <form className="inside importForm" onSubmit={submit} onChange={() => setSaved(false)}>
      <fieldset disabled={busy}>
        <label>Project name
          <input key={project.name} name="name" type="text" maxLength={128} required pattern=".*\S.*"
            defaultValue={create ? '' : project.name} placeholder="Project name"/>
        </label>
        <label>Local checkout path
          <input key={project.checkout_path} name="checkout_path" type="text" maxLength={4096}
            defaultValue={create ? '' : project.checkout_path ?? ''} placeholder="Optional local folder"/>
        </label>
        <p>Manual reports use this folder by default. Leave it blank for a project without a connected checkout.</p>
        {rules && <details className="ignoreRules">
          <summary>
            AI review ignore rules
            {(overrides.extra.length + overrides.unignore.length) > 0
              ? ` (${overrides.extra.length} added, ${overrides.unignore.length} un-ignored)` : ''}
          </summary>
          <p>
            AI review tools only see files that git lists for this checkout (with .gitignore applied), minus the
            default ignore list below and your project rules. Secret files ({rules.blocked_dirs.join(', ')},{' '}
            {rules.blocked_patterns.join(', ')}) and .gitignore rules always apply.
          </p>
          <label>Also ignore (one pattern per line)
            <textarea key={overridesKey} name="ignore_extra" rows={3} maxLength={rules.max_patterns * (rules.max_pattern_length + 1)}
              defaultValue={overrides.extra.join('\n')} placeholder="For example: docs or legacy/*.php"/>
          </label>
          <fieldset className="ignoreChoices" key={overridesKey}>
            <legend>Read these default-ignored paths anyway</legend>
            {rules.default_ignores.map(pattern => <label key={pattern}>
              <input type="checkbox" name="ignore_unignore" value={pattern} defaultChecked={overrides.unignore.includes(pattern)}/>
              {pattern}
            </label>)}
          </fieldset>
        </details>}
        {error && <p role="alert">{error}</p>}
        {saved && <p role="status">Project saved.</p>}
        <button className="primary">{create ? <><Plus/>Create project</> : <><Save/>Save project</>}</button>
        {create && <a className="link cancelCreate" href={link('settings')}>Cancel</a>}
      </fieldset>
    </form>
  </section>
}

export function Settings({onSaved}: Props) {
  const {link} = useProject()
  const [globalVersion, setGlobalVersion] = useState(0)
  const [spendingVersion, setSpendingVersion] = useState(0)
  const [activeProvider, setActiveProvider] = useState<string>()
  return <main className="reports settings">
    <div className="heading">
      <h1>Settings</h1>
      <a href={link('new')} className="secondary"><Plus/>New project</a>
    </div>
    <div className="library">
      <ProjectForm onSaved={onSaved}/>
      <ModelSettings onSaved={onSaved} onActiveProvider={setActiveProvider}/>
    </div>
    <div className="library budgetGrid">
      <GlobalBudgetSettings onChanged={() => setGlobalVersion(v => v + 1)}/>
      <ProjectBudgetSettings globalVersion={globalVersion}/>
    </div>
    <div className="library budgetGrid">
      <ReviewBehaviorSettings/>
    </div>
    <div className="library budgetGrid">
      <SpendingSettings version={spendingVersion} onChanged={() => setSpendingVersion(v => v + 1)}/>
      <PricingAndPrivacySettings
        version={spendingVersion}
        activeProvider={activeProvider}
        onChanged={() => setSpendingVersion(v => v + 1)}
      />
    </div>
  </main>
}

type BudgetReachedAction = 'ask' | 'continue' | 'finalize'
type ReviewSettingsPayload = {
  budget_reached_action: BudgetReachedAction
  auto_refresh_stale: boolean
  factory: {budget_reached_action: BudgetReachedAction, auto_refresh_stale: boolean}
}

export type SemgrepStatus = {available: boolean, path: string | null, version: string | null, message: string | null}

const BUDGET_ACTION_OPTIONS: {value: BudgetReachedAction, label: string}[] = [
  {value: 'ask', label: 'Ask me (pause with Continue and Finalize)'},
  {value: 'continue', label: 'Always continue (up to 2 times per review, then ask)'},
  {value: 'finalize', label: 'Always finalize (ask the model for its final answer)'},
]

function ReviewBehaviorSettings() {
  const [data, setData] = useState<ReviewSettingsPayload>()
  const [action, setAction] = useState<BudgetReachedAction>('ask')
  const [autoRefresh, setAutoRefresh] = useState(false)
  const [semgrep, setSemgrep] = useState<SemgrepStatus>()
  const [busy, setBusy] = useState(false)
  const [notice, setNotice] = useState('')
  const [error, setError] = useState('')

  useEffect(() => {
    request<ReviewSettingsPayload>('settings/review')
      .then(payload => {
        setData(payload)
        setAction(payload.budget_reached_action)
        setAutoRefresh(payload.auto_refresh_stale)
      })
      .catch(() => setError('Could not load review settings.'))
    request<SemgrepStatus>('settings/semgrep')
      .then(setSemgrep)
      .catch(() => setSemgrep({available: false, path: null, version: null, message: 'Could not check for Semgrep.'}))
  }, [])

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    setBusy(true)
    setError('')
    setNotice('')
    try {
      const saved = await request<ReviewSettingsPayload>(
        'settings/review', 'PUT', {budget_reached_action: action, auto_refresh_stale: autoRefresh},
      )
      setData(saved)
      setAction(saved.budget_reached_action)
      setAutoRefresh(saved.auto_refresh_stale)
      setNotice('Review settings saved.')
    } catch (err) {
      setError((err as Error).message)
    } finally {
      setBusy(false)
    }
  }

  return <section className="budgetSettings">
    <div className="panelTitle"><h2>Review behavior</h2><SlidersHorizontal/></div>
    <form className="inside importForm" onSubmit={submit} onChange={() => {setNotice(''); setError('')}}>
      {!data && !error && <p role="status">Loading review settings…</p>}
      {data && <fieldset disabled={busy}>
        <label>When a review reaches its read or step allowance
          <select value={action} onChange={e => setAction(e.target.value as BudgetReachedAction)}>
            {BUDGET_ACTION_OPTIONS.map(option => <option key={option.value} value={option.value}>{option.label}</option>)}
          </select>
        </label>
        <p className="modelIntro">
          Continue resets the read and step allowance and keeps tracing. Finalize asks for the final answer now.
          The input token cap always finalizes, because continuing cannot make the conversation smaller.
          Spending limits still apply either way.
        </p>
        <label className="checkboxLabel">
          <input type="checkbox" checked={autoRefresh} onChange={e => setAutoRefresh(e.target.checked)}/>
          Refresh moved excerpts automatically when a report opens
        </label>
        <p className="modelIntro">
          Off by default. When the checkout changes after a scan, iscan relocates a finding only if its exact lines
          appear once in the file. Other findings are marked Rescan recommended. AI reviews never send an outdated excerpt.
        </p>
        <p className="modelIntro" role="status">
          <strong>Semgrep:</strong>{' '}
          {!semgrep ? 'Checking…' : semgrep.available ? `${semgrep.version} at ${semgrep.path}` : semgrep.message}
        </p>
        <div className="modelActions">
          <button className="primary"><Save/>Save review settings</button>
        </div>
      </fieldset>}
      {notice && <p role="status"><CheckCircle2/>{notice}</p>}
      {error && <p role="alert">{error}</p>}
    </form>
  </section>
}

type BudgetValues = {
  max_read_calls: number
  max_steps: number
  max_input_tokens: number
  max_lines_per_read: number
}
type BudgetOverrideValues = {
  max_read_calls: number | null
  max_steps: number | null
  max_input_tokens: number | null
  max_lines_per_read: number | null
}
type GlobalBudgetPayload = {factory: BudgetValues, defaults: BudgetValues}
type ProjectBudgetPayload = {
  factory: BudgetValues
  defaults: BudgetValues
  override: BudgetOverrideValues
  effective: BudgetValues
}

const BUDGET_FIELDS: {key: keyof BudgetValues, label: string, min: number, max: number}[] = [
  {key: 'max_read_calls', label: 'Max read calls', min: 1, max: 200},
  {key: 'max_steps', label: 'Max model steps', min: 2, max: 250},
  {key: 'max_input_tokens', label: 'Max input tokens per turn', min: 2000, max: 500000},
  {key: 'max_lines_per_read', label: 'Max lines per read', min: 20, max: 500},
]

function GlobalBudgetSettings({onChanged}: {onChanged: () => void}) {
  const [data, setData] = useState<GlobalBudgetPayload>()
  const [values, setValues] = useState<Record<keyof BudgetValues, string>>({
    max_read_calls: '', max_steps: '', max_input_tokens: '', max_lines_per_read: '',
  })
  const [busy, setBusy] = useState(false)
  const [notice, setNotice] = useState('')
  const [error, setError] = useState('')

  useEffect(() => {
    request<GlobalBudgetPayload>('settings/budgets')
      .then(payload => {
        setData(payload)
        setValues({
          max_read_calls: String(payload.defaults.max_read_calls),
          max_steps: String(payload.defaults.max_steps),
          max_input_tokens: String(payload.defaults.max_input_tokens),
          max_lines_per_read: String(payload.defaults.max_lines_per_read),
        })
      })
      .catch(() => setError('Could not load global review budgets.'))
  }, [])

  async function saveValues(next: BudgetValues, message: string) {
    setBusy(true)
    setError('')
    setNotice('')
    try {
      const saved = await request<GlobalBudgetPayload>('settings/budgets', 'PUT', next)
      setData(saved)
      setValues({
        max_read_calls: String(saved.defaults.max_read_calls),
        max_steps: String(saved.defaults.max_steps),
        max_input_tokens: String(saved.defaults.max_input_tokens),
        max_lines_per_read: String(saved.defaults.max_lines_per_read),
      })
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
    const parsed: Record<string, number> = {}
    for (const field of BUDGET_FIELDS) {
      const n = Number(values[field.key])
      if (!Number.isInteger(n) || n < field.min || n > field.max) {
        setError(`${field.label} must be an integer between ${field.min} and ${field.max}.`)
        return
      }
      parsed[field.key] = n
    }
    saveValues(parsed as BudgetValues, 'Global review budgets saved.')
  }

  return <section className="budgetSettings">
    <div className="panelTitle"><h2>Global review budgets</h2><SlidersHorizontal/></div>
    <form className="inside importForm" onSubmit={submit} onChange={() => {setNotice(''); setError('')}}>
      {!data && !error && <p role="status">Loading budget defaults…</p>}
      {data && <fieldset disabled={busy}>
        <p className="modelIntro">Default per-item limits for AI review across all projects without a project override.</p>
        <div className="settingsRow">
          {BUDGET_FIELDS.map(field => <label key={field.key}>
            {field.label}
            <input type="number" required min={field.min} max={field.max} step={1}
              value={values[field.key]}
              onChange={e => setValues(prev => ({...prev, [field.key]: e.target.value}))}/>
          </label>)}
        </div>
        <div className="modelActions">
          <button className="primary"><Save/>Save global defaults</button>
          <button type="button" className="link" onClick={() => saveValues(data.factory, 'Reset to factory defaults.')}>
            <RotateCcw/>Factory defaults
          </button>
        </div>
      </fieldset>}
      {notice && <p role="status"><CheckCircle2/>{notice}</p>}
      {error && <p role="alert">{error}</p>}
    </form>
  </section>
}

function ProjectBudgetSettings({globalVersion}: {globalVersion: number}) {
  const {project} = useProject()
  const [data, setData] = useState<ProjectBudgetPayload>()
  const [values, setValues] = useState<Record<keyof BudgetValues, string>>({
    max_read_calls: '', max_steps: '', max_input_tokens: '', max_lines_per_read: '',
  })
  const [busy, setBusy] = useState(false)
  const [notice, setNotice] = useState('')
  const [error, setError] = useState('')

  function applyPayload(payload: ProjectBudgetPayload) {
    setData(payload)
    setValues({
      max_read_calls: payload.override.max_read_calls === null ? '' : String(payload.override.max_read_calls),
      max_steps: payload.override.max_steps === null ? '' : String(payload.override.max_steps),
      max_input_tokens: payload.override.max_input_tokens === null ? '' : String(payload.override.max_input_tokens),
      max_lines_per_read: payload.override.max_lines_per_read === null ? '' : String(payload.override.max_lines_per_read),
    })
  }

  useEffect(() => {
    request<ProjectBudgetPayload>('projects/' + project.id + '/budget')
      .then(applyPayload)
      .catch(() => setError('Could not load project budget overrides.'))
  }, [project.id, globalVersion])

  const hasOverride = Boolean(
    data && BUDGET_FIELDS.some(field => data.override[field.key] !== null)
  )

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const payload: Record<string, number | null> = {}
    for (const field of BUDGET_FIELDS) {
      const raw = values[field.key].trim()
      if (!raw) {
        payload[field.key] = null
        continue
      }
      const n = Number(raw)
      if (!Number.isInteger(n) || n < field.min || n > field.max) {
        setError(`${field.label} must be an integer between ${field.min} and ${field.max}, or blank to inherit global default.`)
        return
      }
      payload[field.key] = n
    }
    setBusy(true)
    setError('')
    setNotice('')
    try {
      const saved = await request<ProjectBudgetPayload>('projects/' + project.id + '/budget', 'PUT', payload)
      applyPayload(saved)
      setNotice('Project budget settings saved for ' + project.name + '.')
    } catch (err) {
      setError((err as Error).message)
    } finally {
      setBusy(false)
    }
  }

  async function clearOverride() {
    setBusy(true)
    setError('')
    setNotice('')
    try {
      const cleared = await request<ProjectBudgetPayload>('projects/' + project.id + '/budget', 'DELETE')
      applyPayload(cleared)
      setNotice(project.name + ' now inherits all global review budgets.')
    } catch (err) {
      setError((err as Error).message)
    } finally {
      setBusy(false)
    }
  }

  return <section className="budgetSettings">
    <div className="panelTitle">
      <h2>Project budget override</h2>
      <small>{hasOverride ? 'Overridden' : 'Inheriting global'}</small>
    </div>
    <form className="inside importForm" onSubmit={submit} onChange={() => {setNotice(''); setError('')}}>
      {!data && !error && <p role="status">Loading project budget…</p>}
      {data && <fieldset disabled={busy}>
        <p className="modelIntro">
          Override any limit for <strong>{project.name}</strong>. Leave a field blank to inherit the global default.
        </p>
        <div className="settingsRow">
          {BUDGET_FIELDS.map(field => {
            const inherited = data.defaults[field.key]
            const isOverridden = values[field.key].trim() !== ''
            return <label key={field.key}>
              <span>{field.label} <small className="budgetHint">{isOverridden ? 'override' : `global: ${inherited}`}</small></span>
              <input type="number" min={field.min} max={field.max} step={1}
                placeholder={`Inherit (${inherited})`}
                value={values[field.key]}
                onChange={e => setValues(prev => ({...prev, [field.key]: e.target.value}))}/>
            </label>
          })}
        </div>
        <div className="connectionDetails">
          <div><strong>Effective budget for {project.name}</strong></div>
          <span>
            {data.effective.max_read_calls} reads · {data.effective.max_steps} steps · {data.effective.max_input_tokens.toLocaleString()} input tokens per turn · {data.effective.max_lines_per_read} lines/read
          </span>
        </div>
        <div className="modelActions">
          <button className="primary"><Save/>Save project override</button>
          <button type="button" className="link" disabled={!hasOverride} onClick={clearOverride}>
            <RotateCcw/>Inherit global
          </button>
        </div>
      </fieldset>}
      {notice && <p role="status"><CheckCircle2/>{notice}</p>}
      {error && <p role="alert">{error}</p>}
    </form>
  </section>
}

const sources = {keyring: 'OS keyring', environment: 'Environment variable', none: 'No credentials'}
type Source = keyof typeof sources
type Preset = {name: string, url: string, variable: string | null}
type Profile = {
  id: number, name: string, provider: string, source: Source, endpoint: string, available: boolean
}
type Connections = {keyring: boolean, presets: Preset[], profiles: Profile[], message: string}

function ModelSettings({onSaved, onActiveProvider}: Props & {onActiveProvider: (provider: string | undefined) => void}) {
  const {project, link} = useProject()
  const [data, setData] = useState<Connections>()
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [busy, setBusy] = useState('')
  const [profileId, setProfileId] = useState(project.profile_id ?? 0)
  const [provider, setProvider] = useState('OpenAI')
  const [source, setSource] = useState<Source>()
  const [model, setModel] = useState(project.model ?? '')
  const [confirm, setConfirm] = useState(false)
  const [inputRate, setInputRate] = useState('')
  const [outputRate, setOutputRate] = useState('')
  const invalidRates = Boolean(inputRate) !== Boolean(outputRate)
    || [inputRate, outputRate].some(rate => Number(rate) < 0 || Number(rate) > 1_000_000)
  const profile = data?.profiles.find(p => p.id === profileId)
  const savedProfile = data?.profiles.find(p => p.id === project.profile_id)
  const preset = data?.presets.find(p => p.name === (profile?.provider ?? provider))
  const active = profile && project.profile_id === profileId
  const saved = active && project.model === model.trim()
  const defaultSource = provider === 'Ollama' ? 'none' : data?.keyring ? 'keyring' : 'environment'
  const credentials = profile?.source ?? source ?? defaultSource
  const path = 'projects/' + project.id

  useEffect(() => {
    request<Connections>('profiles').then(setData).catch(() => setError('Could not load connection settings.'))
  }, [])

  useEffect(() => {
    onActiveProvider(savedProfile?.provider)
  }, [savedProfile?.provider, onActiveProvider])

  function resetPrices() {
    setInputRate('')
    setOutputRate('')
  }

  function reset() {
    setNotice('')
    setError('')
    setConfirm(false)
  }

  function choose(id: number) {
    reset()
    resetPrices()
    setProfileId(id)
    setModel(id === project.profile_id ? project.model ?? '' : '')
    setSource(undefined)
  }

  async function run(action: string, task: () => Promise<string>) {
    reset()
    setBusy(action)
    try {
      setNotice(await task())
    } catch (err) {
      setError((err as Error).message)
    } finally {
      setBusy('')
    }
  }

  function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const fields = new FormData(event.currentTarget)
    const password = event.currentTarget.elements.namedItem('api_key')
    if (password instanceof HTMLInputElement) password.value = ''
    run('save', async () => {
      const result = profile
        ? await request<Project>(path + '/model', 'PUT', {profile_id: profile.id, model})
        : await request<Project>(path + '/profiles', 'POST', {
          name: fields.get('name'), provider, model, source: credentials,
          base_url: fields.get('base_url') ?? '', api_key: fields.get('api_key'),
        })
      onSaved(result)
      setProfileId(result.profile_id!)
      setModel(result.model!)
      if (!profile) setData(await request<Connections>('profiles'))
      return 'Model saved for ' + result.name + '.'
    })
  }

  function test() {
    run('test', async () => {
      const prices = inputRate && outputRate ? {input: Number(inputRate), output: Number(outputRate)} : null
      await request(path + '/test', 'POST', {profile_id: profileId, model: model.trim(), prices})
      return 'Connection successful. ' + model.trim() + ' responded.'
    })
  }

  function disconnect() {
    run('disconnect', async () => {
      onSaved(await request<Project>(path + '/model?profile_id=' + profileId, 'DELETE'))
      return 'Project disconnected. The shared profile is still available.'
    })
  }

  function remove() {
    run('delete', async () => {
      await request('profiles/' + profileId, 'DELETE')
      setData(await request<Connections>('profiles'))
      choose(project.profile_id ?? 0)
      return 'Shared profile deleted.'
    })
  }

  return <section className="modelSettings">
    <div className="panelTitle"><h2>Model connection</h2><KeyRound/></div>
    <form className="inside importForm" onSubmit={save} onChange={reset} autoComplete="off">
      {!data && !error && <p role="status">Checking credential storage…</p>}
      {data && preset && <fieldset disabled={!!busy}>
        <p className="modelIntro">Profiles are shared across projects. The selected model applies to <strong>{project.name}</strong> only.</p>
        <label>Connection profile
          <select value={profileId} onChange={event => choose(Number(event.target.value))}>
            {data.profiles.map(p => <option key={p.id} value={p.id}>{p.name}{p.id === project.profile_id ? ' (current)' : ''}</option>)}
            <option value="0">+ New connection profile</option>
          </select>
        </label>
        {!profile && <div key={provider}>
          <div className="settingsRow">
            <label>Provider
              <select value={provider} onChange={event => {
                setProvider(event.target.value)
                setSource(undefined)
                setModel('')
              }}>
                {data.presets.map(p => <option key={p.name}>{p.name}</option>)}
              </select>
            </label>
            <label>Profile name
              <input type="text" required name="name" maxLength={128} defaultValue={provider}/>
            </label>
          </div>
          {provider === 'Custom' && <label>OpenAI-compatible base URL
            <input type="url" required name="base_url" maxLength={2048} placeholder="https://example.com/v1"/>
          </label>}
          <label>Credential source
            <select value={credentials} onChange={event => setSource(event.target.value as Source)}>
              <option value="keyring" disabled={!data.keyring}>OS keyring{!data.keyring && ' (unavailable)'}</option>
              {preset.variable && <option value="environment">Environment variable</option>}
              {['Ollama', 'Custom'].includes(provider) && <option value="none">No credentials</option>}
            </select>
          </label>
          {credentials === 'keyring' && <label>API key
            <input type="password" name="api_key" required maxLength={4096} autoComplete="new-password"/>
          </label>}
        </div>}
        <label>Model ID
          <input type="text" value={model} onChange={event => {resetPrices(); setModel(event.target.value)}} required
            maxLength={256} placeholder="Enter the exact model ID"/>
        </label>
        <div className="connectionDetails">
          <div><strong>{preset.name}</strong> · {preset.name === 'Anthropic' ? 'Messages' : 'Chat Completions'}</div>
          <code>{profile?.endpoint ?? (provider === 'Custom' ? 'Base URL + /chat/completions' : preset.url)}</code>
          <span>OS keyring {data.keyring ? 'available' : 'locked or unavailable'}</span>
          <span>Authentication · {sources[credentials]}{credentials === 'environment' && <> · <code>{preset.variable}</code></>}</span>
          {credentials === 'environment' && preset.name === 'Custom' &&
            <span>Set <code>ISCAN_CUSTOM_BASE_URL</code> to this exact base URL to enable the key.</span>}
          {profile && !profile.available && <span className="warning">Credential unavailable. {credentials === 'environment'
            ? 'Set the environment variable and restart iscan.' : 'Unlock your keyring and reload.'}</span>}
        </div>
        {saved ? <>
          <p>Testing sends “{data.message}” to this model. No project data is sent. Provider charges may apply.</p>
          <details className="testPrices">
            <summary>Estimate test cost (optional)</summary>
            <p>Enter both USD rates per million tokens. They stay in this form until you change the selection or leave Settings.</p>
            <div className="settingsRow">
              <label>Input rate
                <input type="number" min="0" max="1000000" step="any" value={inputRate}
                  onChange={event => setInputRate(event.target.value)}/>
              </label>
              <label>Output rate
                <input type="number" min="0" max="1000000" step="any" value={outputRate}
                  onChange={event => setOutputRate(event.target.value)}/>
              </label>
            </div>
          </details>
          {invalidRates && <p role="alert">Enter both rates between 0 and 1,000,000 or clear both fields.</p>}
          <div className="modelActions">
            <button type="button" className="primary" disabled={!profile.available || invalidRates} onClick={test}>
              <PlugZap/>{busy === 'test' ? 'Testing…' : 'Test connection'}
            </button>
            <button type="button" className="link" onClick={disconnect}><Unplug/>Disconnect</button>
          </div>
          <a className="link testHistoryLink" href={link('history')}>View test usage in History</a>
        </> : <button className="primary" disabled={!model.trim()}><Save/>{profile ? 'Save model' : 'Save profile and model'}</button>}
        {profile && !active && <div className="removeProfile">
          {confirm ? <>
            <span>Delete this shared profile{profile.source === 'keyring' ? ' and its stored key' : ''}?</span>
            <button type="button" className="dangerButton" onClick={remove}>Confirm</button>
            <button type="button" className="link" onClick={reset}>Cancel</button>
          </> : <button type="button" className="link" onClick={() => setConfirm(true)}><Trash2/>Delete profile</button>}
        </div>}
      </fieldset>}
      {notice && <p role="status"><CheckCircle2/>{notice}</p>}
      {error && <p role="alert">{error}</p>}
    </form>
  </section>
}

