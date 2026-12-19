export type IgnoreOverrides = {extra: string[], unignore: string[]}

export type RedactionCounts = Record<string, number>

export type ReadScope = {
  file_source: 'git' | 'walk'
  file_source_note: string | null
  readable_files: number
  default_ignores: string[]
  project_overrides: IgnoreOverrides
  effective_ignores: {default: string[], project: string[]}
  skipped_by_reason: Record<string, number | null>
  blocked_dirs: string[]
  blocked_patterns: string[]
}

const SKIP_LABELS: Record<string, string> = {
  gitignored: 'gitignored',
  default_ignore: 'default ignore list',
  project_ignore: 'project rules',
  denylisted: 'secret denylist',
}

export function formatRedactions(counts: RedactionCounts | null | undefined) {
  const entries = Object.entries(counts ?? {}).filter(([, n]) => n > 0)
  if (!entries.length) return 'None'
  return entries.map(([kind, n]) => `${n} ${kind.replaceAll('_', ' ')}`).join(', ')
}

export function totalRedactions(counts: RedactionCounts | null | undefined) {
  return Object.values(counts ?? {}).reduce((sum, n) => sum + n, 0)
}

function formatSkipped(counts: Record<string, number | null>) {
  return Object.entries(SKIP_LABELS)
    .map(([key, label]) => `${label} ${counts[key] === null || counts[key] === undefined ? 'not counted' : counts[key]}`)
    .join(', ')
}

export function ReadScopeDetails({scope}: {scope: ReadScope}) {
  const {extra, unignore} = scope.project_overrides
  return <>
    <span>
      <strong>Readable files:</strong> {scope.readable_files.toLocaleString()}, listed by{' '}
      {scope.file_source === 'git' ? 'git (tracked and untracked files, .gitignore applied)' : 'a folder walk'}
      {scope.file_source_note ? `. ${scope.file_source_note}` : ''}
    </span>
    <span>
      <strong>Ignored by default:</strong> {scope.effective_ignores.default.join(', ') || 'Nothing'}
      {unignore.length > 0 && <> · <strong>Un-ignored for this project:</strong> {unignore.join(', ')}</>}
      {extra.length > 0 && <> · <strong>Also ignored for this project:</strong> {extra.join(', ')}</>}
    </span>
    <span>
      <strong>Always blocked:</strong> {scope.blocked_dirs.join(', ')}, {scope.blocked_patterns.join(', ')}
    </span>
    <span><strong>Paths skipped:</strong> {formatSkipped(scope.skipped_by_reason)}</span>
  </>
}
