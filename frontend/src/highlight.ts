import hljs from 'highlight.js/lib/core'
import bash from 'highlight.js/lib/languages/bash'
import csharp from 'highlight.js/lib/languages/csharp'
import css from 'highlight.js/lib/languages/css'
import go from 'highlight.js/lib/languages/go'
import java from 'highlight.js/lib/languages/java'
import javascript from 'highlight.js/lib/languages/javascript'
import json from 'highlight.js/lib/languages/json'
import kotlin from 'highlight.js/lib/languages/kotlin'
import php from 'highlight.js/lib/languages/php'
import python from 'highlight.js/lib/languages/python'
import ruby from 'highlight.js/lib/languages/ruby'
import sql from 'highlight.js/lib/languages/sql'
import typescript from 'highlight.js/lib/languages/typescript'
import xml from 'highlight.js/lib/languages/xml'
import yaml from 'highlight.js/lib/languages/yaml'

const languages = {
  bash, csharp, css, go, java, javascript, json, kotlin, php, python, ruby, sql, typescript, xml, yaml,
}
for (const [name, language] of Object.entries(languages)) hljs.registerLanguage(name, language)

export interface CodeToken {
  text: string
  className: string
  marked?: boolean
}

const extensions: Record<string, string> = {
  py: 'python', pyi: 'python', php: 'php', phtml: 'php',
  js: 'javascript', mjs: 'javascript', cjs: 'javascript', jsx: 'javascript',
  ts: 'typescript', mts: 'typescript', cts: 'typescript', tsx: 'typescript',
  rb: 'ruby', go: 'go', java: 'java', kt: 'kotlin', kts: 'kotlin', cs: 'csharp',
  sql: 'sql', json: 'json', yml: 'yaml', yaml: 'yaml',
  html: 'xml', htm: 'xml', xml: 'xml', css: 'css', sh: 'bash', bash: 'bash', zsh: 'bash',
}

export function detectLanguage(path: string, stack?: string): string | null {
  const name = path.split('/').at(-1)?.toLowerCase() ?? ''
  const dot = name.lastIndexOf('.')
  if (dot > 0) {
    const ext = name.slice(dot + 1)
    if (Object.hasOwn(extensions, ext)) return extensions[ext]
  }
  if (stack === 'django') return 'python'
  if (stack === 'laravel') return 'php'
  return null
}

function decodeEntities(text: string): string {
  return text
    .replaceAll('&lt;', '<')
    .replaceAll('&gt;', '>')
    .replaceAll('&quot;', '"')
    .replaceAll('&#x27;', "'")
    .replaceAll('&#39;', "'")
    .replaceAll('&#x2F;', '/')
    .replaceAll('&amp;', '&')
}

function htmlToLineTokens(html: string): CodeToken[][] {
  const lines: CodeToken[][] = [[]]
  const stack: string[] = []
  const tokenRe = /<span class="([^"]+)">|<\/span>|([^<]+)/g
  let match: RegExpExecArray | null
  while ((match = tokenRe.exec(html)) !== null) {
    if (match[1] !== undefined) {
      stack.push(match[1])
    } else if (match[2] !== undefined) {
      const className = stack.join(' ')
      const parts = decodeEntities(match[2]).split('\n')
      for (let i = 0; i < parts.length; i++) {
        if (i > 0) lines.push([])
        if (parts[i]) lines[lines.length - 1].push({text: parts[i], className})
      }
    } else {
      stack.pop()
    }
  }
  return lines
}

export function highlightLines(source: string, path: string, stack?: string): CodeToken[][] {
  const language = detectLanguage(path, stack)
  const plainText = () => source.split('\n').map(line => (line ? [{text: line, className: ''}] : []))
  if (!language) return plainText()
  try {
    // PHP mid-file excerpts omit <?php; prepend a synthetic tag and drop line 0 after tokenizing.
    const syntheticPhp = language === 'php' && !source.includes('<?')
    const input = syntheticPhp ? '<?php\n' + source : source
    const html = hljs.highlight(input, {language, ignoreIllegals: true}).value
    const lines = htmlToLineTokens(html)
    return syntheticPhp ? lines.slice(1) : lines
  } catch {
    return plainText()
  }
}

export function markColumnSpan(
  tokens: CodeToken[],
  lineNumber: number,
  startLine: number,
  endLine: number,
  startCol?: number,
  endCol?: number,
): CodeToken[] {
  if (startCol === undefined || endCol === undefined) return tokens
  if (lineNumber < startLine || lineNumber > endLine) return tokens
  const from = lineNumber === startLine ? startCol - 1 : 0
  const to = lineNumber === endLine ? endCol - 1 : Infinity
  if (from >= to) return tokens

  const out: CodeToken[] = []
  let offset = 0
  for (const token of tokens) {
    const end = offset + token.text.length
    if (end <= from || offset >= to) {
      out.push(token)
    } else {
      const cutStart = Math.max(offset, from) - offset
      const cutEnd = Math.min(end, to) - offset
      if (cutStart > 0) out.push({text: token.text.slice(0, cutStart), className: token.className})
      out.push({text: token.text.slice(cutStart, cutEnd), className: token.className, marked: true})
      if (cutEnd < token.text.length) out.push({text: token.text.slice(cutEnd), className: token.className})
    }
    offset = end
  }
  return out
}
