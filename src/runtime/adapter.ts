import { clientStamp, type SisuClientKind } from '../client'
import { authHeaders, errorDetail, HttpClient } from '../http'
import { consumeSse, sseEventText } from '../sse'
import { ensureConversationId } from '../store'
import { COMPLETE_PATH, OPENAI_COMPAT_PATH, RESPONSES_PATH } from './suite'
import type {
  ModelClient,
  ModelCompletion,
  ModelMessage,
  ModelRequest,
  ToolCall,
  WebSearchHandler,
  WebSearchInput,
} from './types'

export interface CompleteRequestBody {
  model: string
  messages: Array<Record<string, unknown>>
  tools: ModelRequest['tools']
  stream?: boolean
  client: SisuClientKind
  client_version: string
  client_request_id: string
}

/** OpenAI/Poe wire: assistant.tool_calls is {id,type,function:{name,arguments:string}}. */
export function toProviderMessages(messages: ModelMessage[]): Array<Record<string, unknown>> {
  return messages.map((row) => {
    const out: Record<string, unknown> = { role: row.role, content: row.content }
    if (row.tool_call_id) out.tool_call_id = row.tool_call_id
    if (row.name) out.name = row.name
    if (row.tool_calls?.length) {
      out.tool_calls = row.tool_calls.map((call) => ({
        id: call.id,
        type: 'function',
        function: {
          name: call.name,
          arguments: JSON.stringify(call.arguments || {}),
        },
      }))
    }
    return out
  })
}

export function completeUrl(apiBase: string): string {
  return `${apiBase.replace(/\/+$/, '')}${COMPLETE_PATH}`
}

export function openaiCompatUrl(apiBase: string): string {
  return `${apiBase.replace(/\/+$/, '')}${OPENAI_COMPAT_PATH}`
}

export function responsesUrl(apiBase: string): string {
  return `${apiBase.replace(/\/+$/, '')}${RESPONSES_PATH}`
}

export function completeHeaders(token: string, conversationId?: string): Record<string, string> {
  return {
    ...authHeaders(token),
    'x-sisu-conversation-id': conversationId || ensureConversationId(),
  }
}

export function buildCompleteRequest(
  request: ModelRequest,
  options: { client?: SisuClientKind } = {},
): CompleteRequestBody {
  const stamp = clientStamp(options.client || 'cli')
  return {
    model: request.model,
    messages: toProviderMessages(request.messages),
    tools: request.tools,
    stream: true,
    client: stamp.client,
    client_version: stamp.client_version,
    client_request_id: stamp.client_request_id,
  }
}

export function isServerSideAgentPayload(body: unknown): boolean {
  if (!body || typeof body !== 'object') return false
  const row = body as Record<string, unknown>
  return row.task_category === 'coding' && typeof row.message === 'string' && !Array.isArray(row.messages)
}

function asToolCall(raw: unknown, index: number): ToolCall | null {
  if (!raw || typeof raw !== 'object') return null
  const row = raw as Record<string, unknown>
  const fn = row.function && typeof row.function === 'object' ? (row.function as Record<string, unknown>) : row
  const name = String(fn.name || row.name || '')
  if (!name) return null
  let args: Record<string, unknown> = {}
  const rawArgs = fn.arguments ?? row.arguments ?? row.input
  if (typeof rawArgs === 'string') {
    try {
      args = JSON.parse(rawArgs) as Record<string, unknown>
    } catch {
      args = { raw: rawArgs }
    }
  } else if (rawArgs && typeof rawArgs === 'object') {
    args = rawArgs as Record<string, unknown>
  }
  return { id: String(row.id || `call_${index}`), name, arguments: args }
}

export function parseCompleteSse(buffer: string): ModelCompletion {
  const parsed = consumeSse(buffer.endsWith('\n\n') ? buffer : `${buffer}\n\n`)
  let text = ''
  const tool_calls: ToolCall[] = []
  for (const event of parsed.events) {
    if (event.type === 'error') {
      throw new Error(typeof event.data === 'string' ? event.data : 'stream error')
    }
    if (event.name === 'tool_call') {
      const mapped = asToolCall(event.data, tool_calls.length)
      if (mapped) tool_calls.push(mapped)
      continue
    }
    if (event.name === 'delta' || event.type === 'text' || event.name === 'text') {
      const chunk = sseEventText(event)
      if (chunk) text += chunk
    }
    if (event.data && typeof event.data === 'object') {
      const row = event.data as Record<string, unknown>
      if (Array.isArray(row.tool_calls)) {
        row.tool_calls.forEach((item, index) => {
          const mapped = asToolCall(item, tool_calls.length + index)
          if (mapped) tool_calls.push(mapped)
        })
      }
      if (typeof row.content === 'string') text += row.content
    }
  }
  return { text, tool_calls }
}

export function parseOpenAiChatCompletion(body: unknown): ModelCompletion {
  const row = body && typeof body === 'object' ? (body as Record<string, unknown>) : {}
  const choices = Array.isArray(row.choices) ? row.choices : []
  const first = choices[0] && typeof choices[0] === 'object' ? (choices[0] as Record<string, unknown>) : {}
  const message = first.message && typeof first.message === 'object' ? (first.message as Record<string, unknown>) : first
  const text = typeof message.content === 'string' ? message.content : ''
  const rawCalls = Array.isArray(message.tool_calls) ? message.tool_calls : []
  const tool_calls = rawCalls
    .map((item, index) => asToolCall(item, index))
    .filter((item): item is ToolCall => Boolean(item))
  return { text, tool_calls }
}

export function createSisuCloudModel(
  http: HttpClient,
  options: { apiBase: string; token: string; client?: SisuClientKind; conversationId?: string },
): ModelClient {
  return {
    async complete(request) {
      const payload = buildCompleteRequest(request, { client: options.client })
      if (isServerSideAgentPayload(payload)) {
        throw new Error('refusing server-side /api/chat/send agent payload')
      }
      const sent = await http(completeUrl(options.apiBase), {
        method: 'POST',
        headers: completeHeaders(options.token, options.conversationId),
        body: JSON.stringify(payload),
      })
      if (!sent.ok) {
        const body = await sent.json().catch(() => ({}))
        throw new Error(errorDetail(body, `complete failed (${sent.status})`))
      }
      const stream = sent.stream
      if (stream) {
        let buffer = ''
        for await (const chunk of stream()) buffer += chunk
        return parseCompleteSse(buffer)
      }
      const raw = await sent.text()
      if (raw.trim().startsWith('{')) {
        try {
          return parseOpenAiChatCompletion(JSON.parse(raw))
        } catch {
          // fall through to SSE
        }
      }
      return parseCompleteSse(raw)
    },
  }
}

const MAX_DOMAIN_FILTERS = 5
const MAX_WEB_SEARCH_RESULT_CHARS = 39_000
const DEFAULT_WEB_SEARCH_TIMEOUT_MS = 125_000
const SAFE_DOMAIN_LABEL_RE = /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/
const VALID_TLD_RE = /^(?:[a-z]{2,63}|xn--[a-z0-9-]{2,59})$/
const FAILED_TOOL_STATUSES = new Set(['failed', 'cancelled', 'canceled', 'error'])

function normalizeDomain(raw: string): string | null {
  const trimmed = raw.trim()
  if (!trimmed || /\s/.test(trimmed)) return null
  const withoutScheme = trimmed
    .replace(/^https?:\/\//i, '')
    .replace(/^\*\./, '')
    .replace(/[/?#].*$/, '')
    .replace(/:\d+$/, '')
    .replace(/\.$/, '')
  if (!withoutScheme) return null
  let host: string
  try {
    host = new URL(`https://${withoutScheme}`).hostname.toLowerCase().replace(/\.$/, '')
  } catch {
    return null
  }
  if (!host || host.length > 253 || !host.includes('.')) return null
  const labels = host.split('.')
  if (labels.some((label) => !SAFE_DOMAIN_LABEL_RE.test(label))) return null
  if (!VALID_TLD_RE.test(labels[labels.length - 1])) return null
  return host
}

function validateDomains(raw: string[] | undefined, fieldName: string): string[] {
  if (!Array.isArray(raw) || raw.length === 0) return []
  const seen = new Set<string>()
  const out: string[] = []
  const invalid: string[] = []
  for (const item of raw) {
    if (typeof item !== 'string' || !item.trim()) continue
    const normalized = normalizeDomain(item)
    if (!normalized) {
      invalid.push(item.trim())
      continue
    }
    if (!seen.has(normalized)) {
      seen.add(normalized)
      out.push(normalized)
    }
  }
  if (invalid.length > 0) {
    throw new Error(`web_search ${fieldName} contains invalid domain(s): ${invalid.join(', ')}`)
  }
  if (out.length > MAX_DOMAIN_FILTERS) {
    throw new Error(`web_search ${fieldName} supports at most ${MAX_DOMAIN_FILTERS} domains`)
  }
  return out
}

export function buildWebSearchRequest(input: WebSearchInput): Record<string, unknown> {
  const query = String(input.query || '').trim()
  if (!query) throw new Error('web_search requires query')
  const allowed = validateDomains(input.allowed_domains, 'allowed_domains')
  const excluded = validateDomains(input.excluded_domains, 'excluded_domains')
  if (allowed.length && excluded.length) {
    throw new Error('web_search cannot specify both allowed_domains and excluded_domains')
  }
  const tool: Record<string, unknown> = { type: 'web_search' }
  if (allowed.length) tool.filters = { allowed_domains: allowed }
  else if (excluded.length) tool.filters = { excluded_domains: excluded }
  return {
    input: query,
    tools: [tool],
    store: false,
    stream: false,
    temperature: 0.1,
    top_p: 0.95,
    max_output_tokens: 8192,
  }
}

function parseHttpUrl(rawUrl: unknown): string | null {
  if (typeof rawUrl !== 'string') return null
  const trimmed = rawUrl.trim()
  if (!trimmed || /[\u0000-\u001f\u007f]/.test(trimmed)) return null
  try {
    const parsed = new URL(trimmed)
    if ((parsed.protocol !== 'http:' && parsed.protocol !== 'https:') || !parsed.hostname) return null
    return parsed.toString()
  } catch {
    return null
  }
}

function escapeMarkdownTitle(raw: string): string {
  return raw
    .replace(/[\r\n]+/g, ' ')
    .replace(/\s+/g, ' ')
    .trim()
    .replace(/[[\]\\]/g, '\\$&')
}

function formatCitationLine(citation: { title?: string; url: string }): string {
  const safeUrl = /[()\s<>]/.test(citation.url) ? `<${citation.url}>` : citation.url
  return citation.title ? `- [${escapeMarkdownTitle(citation.title)}](${safeUrl})` : `- ${safeUrl}`
}

function addCitation(
  citations: Array<{ title?: string; url: string }>,
  seen: Set<string>,
  rawUrl: unknown,
  rawTitle?: unknown,
): void {
  const url = parseHttpUrl(rawUrl)
  if (!url || seen.has(url)) return
  seen.add(url)
  const title = typeof rawTitle === 'string' ? rawTitle.trim() : ''
  citations.push(title ? { title, url } : { url })
}

function extractResponseError(raw: unknown): string | null {
  if (!raw) return null
  if (typeof raw === 'string' && raw.trim()) return raw.trim()
  if (typeof raw === 'object') {
    const obj = raw as Record<string, unknown>
    if (typeof obj.message === 'string' && obj.message.trim()) return obj.message.trim()
    if (typeof obj.code === 'string' && obj.code.trim()) return obj.code.trim()
    return JSON.stringify(obj)
  }
  return String(raw)
}

function sanitizeErrorMessage(message: string, fallback: string): string {
  const cleaned = message.replace(/\s+/g, ' ').trim()
  if (!cleaned) return fallback
  if (/<!doctype\s+html|<html[\s>]/i.test(cleaned)) return fallback
  return cleaned.slice(0, 600)
}

export function parseWebSearchResponse(payload: unknown, maxChars = MAX_WEB_SEARCH_RESULT_CHARS): string {
  if (!payload || typeof payload !== 'object' || Array.isArray(payload)) {
    throw new Error('web_search returned invalid JSON response')
  }
  const row = payload as Record<string, unknown>

  const topError = extractResponseError(row.error)
  if (topError) {
    throw new Error(`web_search upstream error: ${sanitizeErrorMessage(topError, 'request failed')}`)
  }

  const status = typeof row.status === 'string' ? row.status.trim().toLowerCase() : ''
  if (status === 'failed' || status === 'cancelled' || status === 'canceled') {
    throw new Error(`web_search ${status}`)
  }

  const topLevelText = typeof row.output_text === 'string' ? row.output_text.trim() : ''
  const nestedTextParts: string[] = []
  const refusalParts: string[] = []
  const citations: Array<{ title?: string; url: string }> = []
  const seenUrls = new Set<string>()
  let searchCallCount = 0
  let failedSearchCalls = 0

  const output = Array.isArray(row.output) ? row.output : []
  for (const item of output) {
    if (!item || typeof item !== 'object') continue
    const entry = item as Record<string, unknown>
    const itemType = typeof entry.type === 'string' ? entry.type.trim().toLowerCase() : ''
    if (itemType === 'web_search_call' || itemType === 'web_search') {
      searchCallCount += 1
      const callStatus = typeof entry.status === 'string' ? entry.status.trim().toLowerCase() : ''
      if (FAILED_TOOL_STATUSES.has(callStatus)) failedSearchCalls += 1
      continue
    }
    if (itemType !== 'message') continue
    const content = Array.isArray(entry.content) ? entry.content : []
    for (const part of content) {
      if (!part || typeof part !== 'object') continue
      const block = part as Record<string, unknown>
      if ((block.type === 'output_text' || block.type === 'text') && typeof block.text === 'string') {
        const trimmed = block.text.trim()
        if (trimmed) nestedTextParts.push(trimmed)
      } else if (block.type === 'refusal' && typeof block.refusal === 'string' && block.refusal.trim()) {
        refusalParts.push(block.refusal.trim())
      }
      const annotations = Array.isArray(block.annotations) ? block.annotations : []
      for (const ann of annotations) {
        if (!ann || typeof ann !== 'object') continue
        const note = ann as Record<string, unknown>
        const nested =
          note.url_citation && typeof note.url_citation === 'object'
            ? (note.url_citation as Record<string, unknown>)
            : note
        addCitation(citations, seenUrls, nested.url, nested.title)
      }
    }
  }

  const topCitations = Array.isArray(row.citations) ? row.citations : []
  for (const item of topCitations) {
    if (typeof item === 'string') addCitation(citations, seenUrls, item)
    else if (item && typeof item === 'object') {
      const ref = item as Record<string, unknown>
      addCitation(citations, seenUrls, ref.url, ref.title)
    }
  }

  let body = topLevelText || nestedTextParts.join('\n\n').trim() || refusalParts.join('\n\n').trim()

  if (searchCallCount > 0 && failedSearchCalls === searchCallCount && !body && !citations.length) {
    throw new Error('web_search tool execution failed upstream')
  }

  if (status === 'incomplete') {
    const details =
      row.incomplete_details && typeof row.incomplete_details === 'object'
        ? (row.incomplete_details as Record<string, unknown>)
        : {}
    const reason = typeof details.reason === 'string' && details.reason.trim() ? details.reason.trim() : 'unknown'
    if (!body && !citations.length) {
      throw new Error(`web_search response incomplete (${reason})`)
    }
    body = body ? `${body}\n\n[Note: search response was incomplete (${reason})]` : `[Note: search response was incomplete (${reason})]`
  }

  if (!body && !citations.length) return 'No web search results returned.'
  if (!citations.length) {
    return body.length > maxChars ? `${body.slice(0, maxChars)}\n…truncated` : body
  }

  const sourceBlock = `Sources:\n${citations.map(formatCitationLine).join('\n')}`
  if (!body) {
    return sourceBlock.length > maxChars ? `${sourceBlock.slice(0, maxChars)}\n…truncated` : sourceBlock
  }

  const combined = `${body}\n\n${sourceBlock}`
  if (combined.length <= maxChars) return combined

  // Reserve budget for citations so long search answers do not drop Sources.
  const maxSourceBudget = Math.min(sourceBlock.length, Math.floor(maxChars * 0.35))
  const trimmedSources =
    sourceBlock.length > maxSourceBudget ? `${sourceBlock.slice(0, maxSourceBudget)}\n…truncated` : sourceBlock
  const suffix = `\n…truncated\n\n${trimmedSources}`
  const bodyBudget = Math.max(0, maxChars - suffix.length)
  return `${body.slice(0, bodyBudget)}${suffix}`
}

export function createSisuWebSearch(
  http: HttpClient,
  options: { apiBase: string; token: string; conversationId?: string; timeoutMs?: number },
): WebSearchHandler {
  return async (input) => {
    const payload = buildWebSearchRequest(input)
    const timeoutMs = options.timeoutMs ?? DEFAULT_WEB_SEARCH_TIMEOUT_MS
    const controller = typeof AbortController !== 'undefined' ? new AbortController() : undefined
    const timer =
      controller && timeoutMs > 0
        ? setTimeout(() => controller.abort(new Error(`web_search timed out after ${timeoutMs}ms`)), timeoutMs)
        : undefined
    if (timer && typeof timer.unref === 'function') timer.unref()
    try {
      const sent = await http(responsesUrl(options.apiBase), {
        method: 'POST',
        headers: completeHeaders(options.token, options.conversationId),
        body: JSON.stringify(payload),
        ...(controller ? { signal: controller.signal } : {}),
      })
      if (!sent.ok) {
        const body = await sent.json().catch(() => ({}))
        const fallback = `web_search failed (${sent.status})`
        throw new Error(sanitizeErrorMessage(errorDetail(body, fallback), fallback))
      }
      let data: unknown
      try {
        data = await sent.json()
      } catch (err) {
        if (controller?.signal.aborted) {
          throw controller.signal.reason instanceof Error
            ? controller.signal.reason
            : new Error(`web_search timed out after ${timeoutMs}ms`)
        }
        throw new Error('web_search returned invalid JSON response', { cause: err })
      }
      if (!data || typeof data !== 'object' || Array.isArray(data)) {
        throw new Error('web_search returned invalid JSON response')
      }
      return parseWebSearchResponse(data)
    } finally {
      if (timer) clearTimeout(timer)
    }
  }
}
