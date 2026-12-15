import { randomUUID } from 'crypto'
import type { HttpClient } from '../http'
import type { TurnEvent, TurnTransport, CloudMessage } from '../transport'
import { readSession, requireAuth, writeSession } from '../store'
import { createSisuCloudModel, createSisuWebSearch } from './adapter'
import { collectLocalTurn, runLocalTurn } from './loop'
import { resolveRuntimeModel } from './models'
import { createLocalSession, listLocalSessions, loadLocalSession, saveLocalSession } from './sessions'
import { resolveWorkspaceRoot } from './tools'
import type { ModelClient, WebSearchHandler } from './types'

export function createLocalRuntimeTransport(
  http: HttpClient,
  options: { cwd?: string; modelClient?: ModelClient; webSearch?: WebSearchHandler; client?: 'tui' | 'cli' } = {},
): TurnTransport {
  return {
    async *send(prompt, sendOptions = {}) {
      const cwd = resolveWorkspaceRoot(options.cwd)
      let conversationId = sendOptions.conversationId || (!sendOptions.newConversation ? readSession().last_conversation_id : '') || ''
      let existing = conversationId ? loadLocalSession(conversationId) : null
      if (!existing || sendOptions.newConversation) {
        conversationId = randomUUID()
        writeSession({ ...readSession(), last_conversation_id: conversationId })
        existing = createLocalSession(prompt.trim().slice(0, 50), cwd, readSession().last_model, conversationId)
      } else {
        writeSession({ ...readSession(), last_conversation_id: conversationId })
      }
      const auth = options.modelClient ? undefined : requireAuth()
      const client = options.modelClient || cloudClient(http, auth!, options.client || 'tui', conversationId)
      const webSearch = options.webSearch ?? (auth ? cloudWebSearch(http, auth, conversationId) : undefined)
      const model = options.modelClient
        ? existing.model || readSession().last_model || 'stub'
        : await resolveRuntimeModel(http, { explicit: existing.model || readSession().last_model })
      const gen = runLocalTurn({
        prompt,
        cwd,
        model,
        client,
        messages: existing.messages,
        conversationId,
        webSearch,
      })
      let step = await gen.next()
      while (!step.done) {
        const event = step.value as TurnEvent
        yield event
        step = await gen.next()
      }
      const result = step.value
      existing.messages.push({ role: 'user', content: prompt })
      if (result.text) existing.messages.push({ role: 'assistant', content: result.text })
      saveLocalSession(existing)
      return { conversationId: result.conversationId }
    },

    async listConversations() {
      return listLocalSessions().map((row) => ({ id: row.id, title: row.title, client: 'tui' }))
    },

    async getConversation(id) {
      const row = loadLocalSession(id)
      if (!row) throw new Error('conversation not found')
      const messages: CloudMessage[] = row.messages.map((message, index) => ({
        id: `${row.id}-${index}`,
        role: message.role === 'tool' ? 'assistant' : message.role,
        content: message.content,
        ...(message.role === 'tool' ? { message_type: 'tool_result' } : {}),
      }))
      return { id: row.id, title: row.title, messages }
    },
  }
}

export async function execLocalTurn(
  prompt: string,
  options: {
    cwd?: string
    model?: string
    conversationId?: string
    newConversation?: boolean
    modelClient?: ModelClient
    webSearch?: WebSearchHandler
    http?: HttpClient
    client?: 'tui' | 'cli'
  } = {},
): Promise<{ conversationId: string; text: string; toolResults: import('./types').ToolResult[] }> {
  const cwd = resolveWorkspaceRoot(options.cwd)
  let conversationId = options.conversationId || (!options.newConversation ? readSession().last_conversation_id : '') || ''
  if (options.newConversation || !conversationId) {
    conversationId = randomUUID()
    writeSession({ ...readSession(), last_conversation_id: conversationId })
  }
  let existing = conversationId ? loadLocalSession(conversationId) : null
  if (!existing) {
    existing = createLocalSession(prompt.trim().slice(0, 50), cwd, options.model, conversationId)
  }
  const auth = !options.modelClient && options.http ? requireAuth() : undefined
  const client = options.modelClient || (options.http && auth ? cloudClient(options.http, auth, options.client || 'cli', conversationId) : undefined)
  if (!client) throw new Error('model client required')
  const webSearch = options.webSearch ?? (options.http && auth ? cloudWebSearch(options.http, auth, conversationId) : undefined)
  const result = await collectLocalTurn({
    prompt,
    cwd,
    model: options.model || existing.model || readSession().last_model || 'stub',
    client,
    messages: existing.messages,
    conversationId,
    webSearch,
  })
  existing.messages.push({ role: 'user', content: prompt })
  if (result.text) existing.messages.push({ role: 'assistant', content: result.text })
  saveLocalSession(existing)
  writeSession({ ...readSession(), last_conversation_id: result.conversationId, last_model: options.model || readSession().last_model })
  return { conversationId: result.conversationId, text: result.text, toolResults: result.toolResults }
}

function cloudClient(
  http: HttpClient,
  auth: ReturnType<typeof requireAuth>,
  client: 'tui' | 'cli',
  conversationId?: string,
): ModelClient {
  return createSisuCloudModel(http, {
    apiBase: auth.api_base,
    token: auth.token,
    client,
    conversationId,
  })
}

function cloudWebSearch(
  http: HttpClient,
  auth: ReturnType<typeof requireAuth>,
  conversationId?: string,
): WebSearchHandler {
  return createSisuWebSearch(http, {
    apiBase: auth.api_base,
    token: auth.token,
    conversationId,
  })
}
