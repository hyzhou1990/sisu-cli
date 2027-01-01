export interface HttpResponse {
  ok: boolean
  status: number
  json(): Promise<any>
  text(): Promise<string>
  stream?(): AsyncIterable<string>
}

export type HttpClient = (url: string, init?: RequestInit) => Promise<HttpResponse>

export function authHeaders(token: string): Record<string, string> {
  return {
    Authorization: `Bearer ${token}`,
    'Content-Type': 'application/json',
  }
}

async function* streamResponse(response: Response): AsyncIterable<string> {
  const body = response.body
  if (!body) {
    yield await response.text()
    return
  }
  const decoder = new TextDecoder()
  const reader = body.getReader()
  try {
    while (true) {
      const { done, value } = await reader.read()
      if (done) break
      if (value) yield decoder.decode(value, { stream: true })
    }
    const tail = decoder.decode()
    if (tail) yield tail
  } finally {
    reader.releaseLock()
  }
}

export async function defaultHttp(url: string, init?: RequestInit): Promise<HttpResponse> {
  const response = await fetch(url, init)
  return {
    ok: response.ok,
    status: response.status,
    json: () => response.json(),
    text: () => response.text(),
    stream: () => streamResponse(response),
  }
}

export function errorDetail(body: any, fallback: string): string {
  if (typeof body?.detail === 'string' && body.detail.trim()) return body.detail
  if (Array.isArray(body?.detail)) {
    const messages = body.detail
      .map((entry: any) => typeof entry?.msg === 'string' ? entry.msg.trim() : '')
      .filter(Boolean)
    if (messages.length) return messages.join('; ')
  }
  // FastAPI object detail (e.g. 402 quota_exhausted: { message, code }).
  if (body?.detail && typeof body.detail === 'object') {
    if (typeof body.detail.message === 'string' && body.detail.message.trim()) {
      return body.detail.message
    }
  }
  if (typeof body?.error === 'string' && body.error.trim()) return body.error
  if (body?.error && typeof body.error === 'object' && typeof body.error.message === 'string' && body.error.message.trim()) {
    return body.error.message
  }
  if (typeof body?.message === 'string' && body.message.trim()) return body.message
  return fallback
}
