const maxLines = 500
const maxExcerpt = 65536
const maxSnapshot = 16 * 1024 * 1024
const contextLines = 10

export interface RuleMetadata {
  iscan_role?: string
  stack?: string
  surface?: string
  check_hints?: string[]
  category?: string
  cwe?: string[]
  owasp?: string[]
}

export interface Result {
  rule: string
  message: string
  severity: string
  path: string
  start: number
  end: number
  start_col?: number
  end_col?: number
  source: string | null
  source_start?: number
  source_end?: number
  origin?: 'report'
  unavailable: string | null
  metadata?: RuleMetadata
}

export type TriageStatus = 'untriaged' | 'matches_policy' | 'conflicts_with_policy' | 'open_question'

export interface ResultTriage {
  status: TriageStatus
  note: string
  updated: string
}

export interface SavedResult extends Result {
  id: number
  triage?: ResultTriage | null
}

export interface Summary {
  id: number
  created: string
  name: string
  checkout: string
  revision: string
  errors: number
  count: number
}

export interface Report extends Summary {
  results: SavedResult[]
}

function object(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
}

function line(value: unknown): value is number {
  return typeof value === 'number' && Number.isSafeInteger(value) && value > 0
}

function shortText(value: unknown, max: number) {
  if (typeof value !== 'string') return undefined
  const trimmed = value.trim()
  return trimmed ? trimmed.slice(0, max) : undefined
}

function textList(value: unknown, maxItems: number, maxLen: number) {
  const raw = typeof value === 'string' ? [value] : Array.isArray(value) ? value : []
  const items: string[] = []
  for (const entry of raw) {
    const cleaned = shortText(entry, maxLen)
    if (cleaned) items.push(cleaned)
    if (items.length >= maxItems) break
  }
  return items.length ? items : undefined
}

function parseMetadata(value: unknown): RuleMetadata | undefined {
  if (!object(value)) return undefined
  const metadata: RuleMetadata = {}
  const iscanRole = shortText(value.iscan_role, 128)
  const stack = shortText(value.stack, 128)
  const surface = shortText(value.surface, 128)
  const category = shortText(value.category, 128)
  const checkHints = textList(value.check_hints, 20, 512)
  const cwe = textList(value.cwe, 20, 256)
  const owasp = textList(value.owasp, 20, 256)
  if (iscanRole) metadata.iscan_role = iscanRole
  if (stack) metadata.stack = stack
  if (surface) metadata.surface = surface
  if (checkHints) metadata.check_hints = checkHints
  if (category) metadata.category = category
  if (cwe) metadata.cwe = cwe
  if (owasp) metadata.owasp = owasp
  return Object.keys(metadata).length ? metadata : undefined
}

function parseResult(item: unknown, index: number): Result {
  if (!object(item) || typeof item.check_id !== 'string' || !item.check_id.trim() ||
      typeof item.path !== 'string' || !item.path.trim() ||
      !object(item.start) || !line(item.start.line) ||
      !object(item.end) || !line(item.end.line) || item.end.line < item.start.line) {
    throw new Error('Check the rule, file path and line range in result ' + (index + 1) + '.')
  }
  const extra = object(item.extra) ? item.extra : {}
  const startCol = line(item.start.col) ? item.start.col : undefined
  const endCol = line(item.end.col) ? item.end.col : undefined
  const validCols = startCol !== undefined && endCol !== undefined &&
    (item.end.line > item.start.line || endCol >= startCol)
  const metadata = parseMetadata(extra.metadata)
  const result: Result = {
    rule: item.check_id,
    message: typeof extra.message === 'string' ? extra.message : '',
    severity: typeof extra.severity === 'string' ? extra.severity : '',
    path: item.path,
    start: item.start.line,
    end: item.end.line,
    source: null,
    unavailable: 'File missing from the selected checkout.',
  }
  if (validCols) {
    result.start_col = startCol
    result.end_col = endCol
  }
  if (metadata) result.metadata = metadata
  return result
}

function normalize(path: string) {
  return path.replaceAll('\\', '/').replace(/^(\.\/)+/, '')
}

function relativePath(path: string, prefix: string) {
  const normalized = normalize(path)
  if (normalized.split('/').includes('..') || normalized.includes('\0')) return null
  if (!/^(\/|[a-z]:\/)/i.test(normalized)) return normalized
  return prefix && normalized.startsWith(prefix) ? normalized.slice(prefix.length) : null
}

export function checkoutName(files: File[]) {
  return files[0]?.webkitRelativePath.split('/')[0] ?? ''
}

async function readLines(file: File) {
  if (file.size > 8 * 1024 * 1024) return 'Source file exceeds 8 MiB.'
  try {
    const text = new TextDecoder('utf-8', {fatal: true}).decode(await file.arrayBuffer())
    if (text.includes('\0')) return 'Binary source file.'
    const lines = text.split(/\r\n|\n|\r/)
    if (lines.at(-1) === '') lines.pop()
    return lines
  } catch {
    return 'The file could not be read as UTF-8.'
  }
}

async function collectExcerpts(results: Result[], files: File[], prefix: string) {
  if (!files.length) return maxSnapshot
  const base = prefix ? normalize(prefix).replace(/\/+$/, '') + '/' : ''
  const requested = new Map<string, Result[]>()
  for (const result of results) {
    const path = relativePath(result.path, base)
    if (!path || path.split('/').includes('.git')) {
      result.unavailable = 'Path outside the selected checkout or missing original checkout path.'
      continue
    }
    const group = requested.get(path) ?? []
    group.push(result)
    requested.set(path, group)
  }

  // The browser supplies the file list. Report paths are only lookup keys.
  const root = checkoutName(files) + '/'
  let remaining = maxSnapshot
  for (const file of files) {
    if (!file.webkitRelativePath.startsWith(root)) continue
    const group = requested.get(file.webkitRelativePath.slice(root.length))
    if (!group) continue
    const lines = await readLines(file)
    for (const result of group) {
      if (typeof lines === 'string') {
        result.unavailable = lines
      } else if (result.end > lines.length) {
        result.unavailable = 'The reported range extends past the end of this file.'
      } else if (result.end - result.start >= maxLines) {
        result.unavailable = 'The reported range exceeds ' + maxLines + ' lines.'
      } else {
        const limit = Math.min(maxExcerpt, remaining)
        const ctxStart = Math.max(1, result.start - contextLines)
        const ctxEnd = Math.min(lines.length, result.end + contextLines)
        let sourceStart = result.start
        let sourceEnd = result.end
        let source: string | null = null

        // Include surrounding context when it fits; fall back to the exact range otherwise.
        if ((ctxStart < result.start || ctxEnd > result.end) && ctxEnd - ctxStart < maxLines) {
          const expanded = lines.slice(ctxStart - 1, ctxEnd).join('\n')
          if (expanded.length <= limit) {
            source = expanded
            sourceStart = ctxStart
            sourceEnd = ctxEnd
          }
        }
        if (source === null) {
          const exact = lines.slice(result.start - 1, result.end).join('\n')
          if (exact.length > limit) {
            result.unavailable = 'This excerpt exceeds the local snapshot limit.'
            continue
          }
          source = exact
        }
        remaining -= source.length
        result.source = source
        if (sourceStart < result.start || sourceEnd > result.end) {
          result.source_start = sourceStart
          result.source_end = sourceEnd
        }
        result.unavailable = null
      }
    }
  }
  return remaining
}

function fillMissingExcerpts(results: Result[], rows: unknown[], remaining: number, hasFolder: boolean) {
  for (const [i, result] of results.entries()) {
    if (result.source !== null) continue
    if (!hasFolder) result.unavailable = 'This result has no embedded excerpt. Import with a matching checkout to include source.'
    const row = rows[i]
    if (!object(row) || !object(row.extra) || typeof row.extra.lines !== 'string') continue
    const text = row.extra.lines.replace(/\r\n?/g, '\n')
    const trimmed = text.trim()
    if (!trimmed || trimmed === 'requires login') continue
    const lines = text.split('\n')
    const count = result.end - result.start + 1
    if (lines.length === count + 1 && lines.at(-1) === '') lines.pop()
    if (lines.length !== count) {
      result.unavailable = 'The excerpt in the report does not match the reported line range.'
      continue
    }
    if (count > maxLines || text.length > Math.min(maxExcerpt, remaining)) {
      result.unavailable = 'This excerpt exceeds the local snapshot limit.'
      continue
    }
    remaining -= text.length
    result.source = lines.join('\n')
    result.origin = 'report'
    result.unavailable = null
  }
}

export type SourceFilter = 'all' | 'available' | 'missing'
export type GroupBy = 'none' | 'file' | 'rule'

export type TriageFilter = 'all' | TriageStatus

export interface ResultFilters {
  query: string
  surface: string
  severity: string
  source: SourceFilter
  triage: TriageFilter
}

export interface ResultGroup {
  label: string
  entries: SavedResult[]
}

export function distinctValues(results: SavedResult[], pick: (item: SavedResult) => string | undefined) {
  const values = new Set<string>()
  for (const item of results) {
    const value = pick(item)?.trim()
    if (value) values.add(value)
  }
  return Array.from(values).sort((a, b) => a.localeCompare(b))
}

export function filterResults(results: SavedResult[], filters: ResultFilters): SavedResult[] {
  const query = filters.query.trim().toLowerCase()
  const out: SavedResult[] = []
  for (const item of results) {
    const triageStatus: TriageStatus = item.triage?.status ?? 'untriaged'
    if (filters.surface && item.metadata?.surface !== filters.surface) continue
    if (filters.severity && item.severity !== filters.severity) continue
    if (filters.source === 'available' && item.source === null) continue
    if (filters.source === 'missing' && item.source !== null) continue
    if (filters.triage !== 'all' && triageStatus !== filters.triage) continue
    if (query) {
      const haystack = [
        item.rule,
        item.path,
        item.message,
        item.metadata?.stack ?? '',
        item.metadata?.surface ?? '',
        item.triage?.note ?? '',
      ].join('\n').toLowerCase()
      if (!haystack.includes(query)) continue
    }
    out.push(item)
  }
  return out
}

export function groupResults(entries: SavedResult[], by: GroupBy): ResultGroup[] {
  if (by === 'none') return [{label: '', entries}]
  const groups = new Map<string, SavedResult[]>()
  for (const item of entries) {
    const key = by === 'file' ? item.path : item.rule
    const bucket = groups.get(key)
    if (bucket) bucket.push(item)
    else groups.set(key, [item])
  }
  return Array.from(groups, ([label, grouped]) => ({label, entries: grouped}))
}

export async function deleteReport(id: number) {
  const response = await fetch('/api/reports/' + id, {method: 'DELETE'})
  if (!response.ok) throw new Error('Could not delete this report. Try again.')
}

async function readResponse(response: Response, fallback: string) {
  if (response.ok) return response.json()
  const error = await response.json().catch(() => null)
  const detail = object(error) && typeof error.detail === 'string' ? error.detail : ''
  throw new Error(detail || fallback)
}

export async function saveTriage(resultId: number, status: TriageStatus, note: string) {
  const response = await fetch('/api/results/' + resultId + '/triage', {
    method: 'PUT',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({status, note}),
  })
  const {triage} = await readResponse(response, 'Could not save triage decision. Try again.')
  return (triage ?? null) as ResultTriage | null
}

export async function importReport(
  file: File,
  files: File[],
  revision: string,
  prefix: string,
  checkoutPath = '',
) {
  if (file.size > 20 * 1024 * 1024) throw new Error('Choose a JSON report up to 20 MiB.')
  let input: unknown
  try {
    input = JSON.parse(await file.text())
  } catch {
    throw new Error('Could not read this file as JSON. Choose a Semgrep JSON report.')
  }
  if (!object(input) || !Array.isArray(input.results)) {
    throw new Error('Expected a Semgrep JSON report with a results array.')
  }
  const rows: unknown[] = input.results
  const results = rows.map(parseResult)
  const localPath = checkoutPath.trim()
  const trimmedPrefix = prefix.trim()
  const remaining = localPath
    ? maxSnapshot
    : await collectExcerpts(results, files, trimmedPrefix)
  fillMissingExcerpts(results, rows, remaining, Boolean(localPath) || files.length > 0)
  const body: Record<string, unknown> = {
    name: file.name,
    checkout: localPath ? '' : checkoutName(files),
    revision: revision.trim(),
    errors: Array.isArray(input.errors) ? input.errors.length : 0,
    results,
  }
  if (localPath) {
    body.checkout_path = localPath
    if (trimmedPrefix) body.path_prefix = trimmedPrefix
  }
  const response = await fetch('/api/reports', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(body),
  })
  const {id} = await readResponse(response, 'Could not save this report. Check the file and try again.')
  return id as number
}
