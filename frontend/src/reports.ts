const maxLines = 500
const maxExcerpt = 65536
const maxSnapshot = 16 * 1024 * 1024

interface Result {
  rule: string
  message: string
  severity: string
  path: string
  start: number
  end: number
  source: string | null
  origin?: 'report'
  unavailable: string | null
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
  results: Result[]
}

function object(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
}

function line(value: unknown): value is number {
  return typeof value === 'number' && Number.isSafeInteger(value) && value > 0
}

function parseResult(item: unknown, index: number): Result {
  if (!object(item) || typeof item.check_id !== 'string' || !item.check_id.trim() ||
      typeof item.path !== 'string' || !item.path.trim() ||
      !object(item.start) || !line(item.start.line) ||
      !object(item.end) || !line(item.end.line) || item.end.line < item.start.line) {
    throw new Error('Check the rule, file path and line range in result ' + (index + 1) + '.')
  }
  const extra = object(item.extra) ? item.extra : {}
  return {
    rule: item.check_id,
    message: typeof extra.message === 'string' ? extra.message : '',
    severity: typeof extra.severity === 'string' ? extra.severity : '',
    path: item.path,
    start: item.start.line,
    end: item.end.line,
    source: null,
    unavailable: 'File missing from the selected checkout.',
  }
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
        const source = lines.slice(result.start - 1, result.end).join('\n')
        if (source.length > Math.min(maxExcerpt, remaining)) {
          result.unavailable = 'This excerpt exceeds the local snapshot limit.'
          continue
        }
        remaining -= source.length
        result.source = source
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

export async function importReport(file: File, files: File[], revision: string, prefix: string) {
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
  const remaining = await collectExcerpts(results, files, prefix.trim())
  fillMissingExcerpts(results, rows, remaining, files.length > 0)
  const response = await fetch('/api/reports', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({
      name: file.name, checkout: checkoutName(files), revision: revision.trim(),
      errors: Array.isArray(input.errors) ? input.errors.length : 0, results,
    }),
  })
  if (!response.ok) throw new Error('Could not save this report. Check the file and try again.')
  const {id} = await response.json()
  return id as number
}
