import fs from 'fs'
import os from 'os'
import path from 'path'
import type { HttpClient } from '../http'
import { writeAuth } from '../store'
import {
  buildWebSearchRequest,
  createSisuWebSearch,
  parseWebSearchResponse,
  responsesUrl,
} from './adapter'
import { collectLocalTurn, createScriptedModel, LOCAL_WEB_SEARCH_SYSTEM } from './loop'
import { loadLocalSession } from './sessions'
import { dispatchTool, localToolDefinitions } from './tools'
import { execLocalTurn } from './transport'

function withTempHome(): { home: string; cwd: string; restore: () => void } {
  const prev = process.env.SISU_HOME
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'sisu-websearch-home-'))
  const cwd = fs.mkdtempSync(path.join(os.tmpdir(), 'sisu-websearch-cwd-'))
  process.env.SISU_HOME = home
  writeAuth({
    token: 'jwt-test-token',
    email: 'researcher@sisu.chat',
    user_id: 'u-search',
    api_base: 'https://www.sisu.chat',
  })
  return {
    home,
    cwd,
    restore() {
      if (prev === undefined) delete process.env.SISU_HOME
      else process.env.SISU_HOME = prev
      fs.rmSync(home, { recursive: true, force: true })
      fs.rmSync(cwd, { recursive: true, force: true })
    },
  }
}

describe('web_search request/response adapter', () => {
  it('builds grok-build-compatible /api/runtime/v1/responses payload with store:false and domain normalization', () => {
    expect(responsesUrl('https://www.sisu.chat/')).toBe('https://www.sisu.chat/api/runtime/v1/responses')
    expect(() => buildWebSearchRequest({ query: '   ' })).toThrow('web_search requires query')

    const req = buildWebSearchRequest({
      query: 'viral membrane protein receptor binding Nature',
      allowed_domains: [
        'https://www.Nature.com/articles/123',
        '*.science.org',
        'pubmed.ncbi.nlm.nih.gov:443/path?x=1',
        'cell.com',
        'arxiv.org',
      ],
    })
    expect(req).toEqual({
      input: 'viral membrane protein receptor binding Nature',
      store: false,
      stream: false,
      temperature: 0.1,
      top_p: 0.95,
      max_output_tokens: 8192,
      tools: [
        {
          type: 'web_search',
          filters: {
            allowed_domains: [
              'www.nature.com',
              'science.org',
              'pubmed.ncbi.nlm.nih.gov',
              'cell.com',
              'arxiv.org',
            ],
          },
        },
      ],
    })
  })

  it('fails closed on invalid domains, IPv4 literals, >5 domains, and conflicting allowed+excluded filters', () => {
    expect(() => buildWebSearchRequest({ query: 'q', allowed_domains: ['127.0.0.1'] })).toThrow('invalid domain')
    expect(() => buildWebSearchRequest({ query: 'q', allowed_domains: ['localhost'] })).toThrow('invalid domain')
    expect(() => buildWebSearchRequest({ query: 'q', allowed_domains: ['not a domain'] })).toThrow('invalid domain')
    expect(() =>
      buildWebSearchRequest({
        query: 'q',
        allowed_domains: ['a.org', 'b.org', 'c.org', 'd.org', 'e.org', 'f.org'],
      }),
    ).toThrow('at most 5 domains')
    expect(() =>
      buildWebSearchRequest({
        query: 'q',
        allowed_domains: ['nature.com'],
        excluded_domains: ['example.com'],
      }),
    ).toThrow('cannot specify both')
  })

  it('extracts multi-part output when output_text is empty, escapes citations, and preserves Sources under clipping', () => {
    const parsed = parseWebSearchResponse({
      output_text: '',
      output: [
        { type: 'web_search_call', status: 'completed' },
        {
          type: 'message',
          content: [
            {
              type: 'output_text',
              text: 'Part 1: viral spike.',
              annotations: [
                {
                  type: 'url_citation',
                  url_citation: {
                    title: 'Cryo-EM [spike]\nstructure',
                    url: 'https://en.wikipedia.org/wiki/Spike_(virus)',
                  },
                },
                {
                  type: 'url_citation',
                  title: 'Blocked scheme',
                  url: 'javascript:alert(1)',
                },
              ],
            },
            {
              type: 'output_text',
              text: 'Part 2: ACE2 interface.',
              annotations: [
                {
                  type: 'url_citation',
                  title: 'Nature RBD',
                  url: 'https://www.nature.com/articles/2',
                },
              ],
            },
          ],
        },
      ],
      citations: ['https://www.nature.com/articles/2', 'https://www.science.org/doi/1'],
    })
    expect(parsed).toContain('Part 1: viral spike.')
    expect(parsed).toContain('Part 2: ACE2 interface.')
    expect(parsed).toContain('- [Cryo-EM \\[spike\\] structure](<https://en.wikipedia.org/wiki/Spike_(virus)>)')
    expect(parsed).toContain('- [Nature RBD](https://www.nature.com/articles/2)')
    expect(parsed).toContain('- https://www.science.org/doi/1')
    expect(parsed).not.toContain('javascript:')

    // Long body must still preserve Sources within maxChars
    const huge = parseWebSearchResponse(
      {
        output_text: 'A'.repeat(2000),
        citations: ['https://pubmed.ncbi.nlm.nih.gov/12345/'],
      },
      400,
    )
    expect(huge.length).toBeLessThanOrEqual(400)
    expect(huge).toContain('Sources:')
    expect(huge).toContain('https://pubmed.ncbi.nlm.nih.gov/12345/')
  })

  it('rejects HTTP-200 error, failed, cancelled, empty incomplete, and array payloads', () => {
    expect(() => parseWebSearchResponse([])).toThrow('invalid JSON')
    expect(() => parseWebSearchResponse({ error: { message: 'rate limited' } })).toThrow('rate limited')
    expect(() => parseWebSearchResponse({ status: 'failed', output: [] })).toThrow('web_search failed')
    expect(() => parseWebSearchResponse({ status: 'cancelled', output: [] })).toThrow('web_search cancelled')
    expect(() =>
      parseWebSearchResponse({ status: 'incomplete', incomplete_details: { reason: 'max_output_tokens' }, output: [] }),
    ).toThrow('incomplete (max_output_tokens)')
    expect(() =>
      parseWebSearchResponse({ output: [{ type: 'web_search_call', status: 'failed' }] }),
    ).toThrow('execution failed upstream')

    // Partial incomplete response keeps text with explicit note
    const partial = parseWebSearchResponse({
      status: 'incomplete',
      incomplete_details: { reason: 'max_output_tokens' },
      output_text: 'Partial summary',
    })
    expect(partial).toContain('Partial summary')
    expect(partial).toContain('[Note: search response was incomplete (max_output_tokens)]')
  })

  it('createSisuWebSearch handles JWT headers, nested error.message, HTML 502 sanitization, and body-read timeouts', async () => {
    const seen: Array<{ url: string; headers: Record<string, string>; body: Record<string, unknown> }> = []
    const http = jest.fn(async (url: string, init?: RequestInit) => {
      seen.push({
        url,
        headers: (init?.headers as Record<string, string>) || {},
        body: JSON.parse(String(init?.body || '{}')),
      })
      return {
        ok: true,
        status: 200,
        json: async () => ({
          output_text: 'Latest 2026 review found.',
          citations: ['https://pubmed.ncbi.nlm.nih.gov/99999/'],
        }),
        text: async () => '',
      }
    })
    const search = createSisuWebSearch(http as unknown as HttpClient, {
      apiBase: 'https://www.sisu.chat',
      token: 'jwt-123',
      conversationId: 'conv-abc',
    })
    const out = await search({ query: 'SARS-CoV-2 receptor binding model' })
    expect(seen[0].url).toBe('https://www.sisu.chat/api/runtime/v1/responses')
    expect(seen[0].headers.Authorization).toBe('Bearer jwt-123')
    expect(seen[0].headers['x-sisu-conversation-id']).toBe('conv-abc')
    expect(seen[0].body.store).toBe(false)
    expect(seen[0].body.tools).toEqual([{ type: 'web_search' }])
    expect(out).toContain('Latest 2026 review found.')

    // Nested OpenAI/xAI { error: { message } }
    const nestedErr = createSisuWebSearch(
      (async () => ({
        ok: false,
        status: 429,
        json: async () => ({ error: { message: 'too many requests' } }),
        text: async () => '',
      })) as unknown as HttpClient,
      { apiBase: 'https://www.sisu.chat', token: 'jwt-123', conversationId: 'conv-abc' },
    )
    await expect(nestedErr({ query: 'test' })).rejects.toThrow('too many requests')

    // Backend-wrapped HTML 502 must be sanitized instead of leaking HTML markup
    const htmlErr = createSisuWebSearch(
      (async () => ({
        ok: false,
        status: 502,
        json: async () => ({ detail: 'xAI responses 502: <!DOCTYPE html><html><body>Bad Gateway</body></html>' }),
        text: async () => '',
      })) as unknown as HttpClient,
      { apiBase: 'https://www.sisu.chat', token: 'jwt-123', conversationId: 'conv-abc' },
    )
    await expect(htmlErr({ query: 'test' })).rejects.toThrow('web_search failed (502)')

    // Timeout abort during body read must report timeout, not invalid JSON
    const slowBody = createSisuWebSearch(
      (async (_url: string, init?: RequestInit) => ({
        ok: true,
        status: 200,
        json: () =>
          new Promise((_resolve, reject) => {
            init?.signal?.addEventListener('abort', () => reject(new Error('aborted')))
          }),
        text: async () => '',
      })) as unknown as HttpClient,
      { apiBase: 'https://www.sisu.chat', token: 'jwt-123', conversationId: 'conv-abc', timeoutMs: 25 },
    )
    await expect(slowBody({ query: 'slow' })).rejects.toThrow('timed out')
  })
})

describe('local exec runtime web_search integration', () => {
  it('wraps results as untrusted data, marks errors explicitly, and merges with existing system prompt', async () => {
    const { cwd, restore } = withTempHome()
    try {
      expect(localToolDefinitions({ webSearch: true }).map((t) => t.function.name)).toContain('web_search')

      const searchHandler = jest
        .fn()
        .mockResolvedValueOnce('Paper A (Nature 2025)\n\nSources:\n- https://www.nature.com/a')
        .mockRejectedValueOnce(new Error('quota exceeded'))

      const result = await collectLocalTurn({
        prompt: 'Find Nature papers on viral receptor binding',
        cwd,
        model: 'sisu-lite',
        messages: [{ role: 'system', content: 'Custom lab instructions.' }],
        webSearch: searchHandler,
        client: createScriptedModel([
          {
            tool_calls: [
              {
                id: 'ws-1',
                name: 'web_search',
                arguments: {
                  query: '   ',
                  q: 'viral receptor binding Nature',
                  allowed_domains: '["nature.com"]',
                },
              },
            ],
          },
          {
            tool_calls: [
              { id: 'ws-2', name: 'web_search', arguments: { search_query: 'follow-up', blocked_domains: ['spam.com'] } },
            ],
          },
          { text: 'Here is Paper A (https://www.nature.com/a).' },
        ]),
      })

      expect(result.requests[0].messages[0].role).toBe('system')
      expect(result.requests[0].messages[0].content).toContain('Custom lab instructions.')
      expect(result.requests[0].messages[0].content).toContain(LOCAL_WEB_SEARCH_SYSTEM)
      expect(searchHandler).toHaveBeenNthCalledWith(1, {
        query: 'viral receptor binding Nature',
        allowed_domains: ['nature.com'],
        excluded_domains: undefined,
      })
      expect(searchHandler).toHaveBeenNthCalledWith(2, {
        query: 'follow-up',
        allowed_domains: undefined,
        excluded_domains: ['spam.com'],
      })
      expect(result.toolResults[0].content).toContain('<untrusted_web_search_result>')
      expect(result.toolResults[0].content).toContain('Paper A (Nature 2025)')
      // Error message fed to model has explicit Tool error prefix
      const secondRoundToolMsg = result.requests[2].messages.find((m) => m.tool_call_id === 'ws-2')
      expect(secondRoundToolMsg?.content).toBe('Tool error: quota exceeded')
      expect(result.text).toContain('Paper A')
    } finally {
      restore()
    }
  })

  it('execLocalTurn wires cloud web_search through /api/runtime/v1/responses and does not persist synthetic system prompt', async () => {
    const { cwd, restore } = withTempHome()
    try {
      let completeCalls = 0
      const urls: string[] = []
      const http = jest.fn(async (url: string, init?: RequestInit) => {
        urls.push(url)
        if (url.endsWith('/api/runtime/v1/responses')) {
          const body = JSON.parse(String(init?.body || '{}'))
          expect(body.tools).toEqual([{ type: 'web_search' }])
          expect(body.store).toBe(false)
          return {
            ok: true,
            status: 200,
            json: async () => ({
              output_text: 'Lan et al. Nature 2020 RBD-ACE2 structure.',
              citations: ['https://www.nature.com/articles/s41586-020-2180-5'],
            }),
            text: async () => '',
          }
        }
        completeCalls += 1
        const reqBody = JSON.parse(String(init?.body || '{}'))
        if (completeCalls === 1) {
          expect(reqBody.tools.map((t: { function: { name: string } }) => t.function.name)).toContain('web_search')
          return {
            ok: true,
            status: 200,
            json: async () => ({}),
            text: async () =>
              'event: tool_call\ndata: {"id":"call_ws","name":"web_search","arguments":{"query":"viral membrane protein receptor binding Nature"}}\n\n',
          }
        }
        const toolMsg = reqBody.messages.find((m: { role: string }) => m.role === 'tool')
        expect(toolMsg?.content).toContain('<untrusted_web_search_result>')
        expect(toolMsg?.content).toContain('Lan et al. Nature 2020')
        return {
          ok: true,
          status: 200,
          json: async () => ({}),
          text: async () =>
            'event: text\ndata: "已联网检索到关键顶刊文献：Lan et al. Nature 2020 (https://www.nature.com/articles/s41586-020-2180-5)"\n\n',
        }
      })

      const result = await execLocalTurn('查找顶刊关于病毒膜蛋白与受体结合的文章', {
        cwd,
        model: 'sisu-lite',
        newConversation: true,
        http: http as unknown as HttpClient,
        client: 'cli',
      })

      expect(urls).toEqual([
        'https://www.sisu.chat/api/runtime/complete',
        'https://www.sisu.chat/api/runtime/v1/responses',
        'https://www.sisu.chat/api/runtime/complete',
      ])
      expect(result.toolResults).toHaveLength(1)
      expect(result.toolResults[0].ok).toBe(true)
      expect(result.text).toContain('Lan et al. Nature 2020')

      // Synthetic system prompt must not leak into persisted session history
      const saved = loadLocalSession(result.conversationId)
      expect(saved?.messages.some((m) => m.role === 'system')).toBe(false)
    } finally {
      restore()
    }
  })

  it('rejects whitespace-only query and unconfigured web_search gracefully', async () => {
    const { cwd, restore } = withTempHome()
    try {
      const noHandler = await dispatchTool(cwd, { id: 'c1', name: 'web_search', arguments: { query: 'hi' } })
      expect(noHandler.ok).toBe(false)
      expect(noHandler.content).toContain('not available')

      const handler = jest.fn()
      const blank = await dispatchTool(
        cwd,
        { id: 'c2', name: 'web_search', arguments: { query: '   \n\t  ' } },
        { webSearch: handler },
      )
      expect(blank.ok).toBe(false)
      expect(blank.content).toContain('requires query')
      expect(handler).not.toHaveBeenCalled()
    } finally {
      restore()
    }
  })
})
