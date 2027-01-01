import fs from 'fs'
import os from 'os'
import path from 'path'
import { authHeaders, defaultHttp, errorDetail, HttpClient, HttpResponse } from './http'
import { requireAuth } from './store'

export type AdvisorRole = 'advisor' | 'reviewer' | 'executor' | 'collaborator'

const ROLE_ALIASES: Record<string, AdvisorRole> = {
  advisor: 'advisor',
  advise: 'advisor',
  '顾问': 'advisor',
  reviewer: 'reviewer',
  review: 'reviewer',
  '审稿': 'reviewer',
  '评审': 'reviewer',
  executor: 'executor',
  exec: 'executor',
  '执行': 'executor',
  '执行者': 'executor',
  collaborator: 'collaborator',
  collab: 'collaborator',
  '合作': 'collaborator',
  '合作者': 'collaborator',
  '协作': 'collaborator',
}

const KNOWN_MODELS = new Set([
  'light',
  'standard',
  'high',
  'ultra',
  'multiagent',
  'gpt-6.3-astra',
  'gpt-6.3-astra-fast',
  'astra',
  'gpt-6.2-sol',
  'gpt-6.2-sol-fast',
  'gpt-6.2-sol-ultrafast',
  'sol',
  'gemini-neon',
  'gemini-neon-fast',
  'neon',
  'gemini-helium',
  'helium',
  'fable-5',
  'fable-5.2',
  'fable-5-fast',
  'opus-5.5',
  'opus-5.5-fast',
  'opus-5.6',
  'sonnet-5.6',
  'computer-1',
  'glm-5.3',
  'kimi-k3',
  'grok',
  'grok-4.7',
  'deepseek',
  'deepseek-v4.1',
  'ergo',
  'ergo-1.0',
])

const MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024
const MAX_RAW_NOTEBOOK_BYTES = 100 * 1024 * 1024
const COMPACT_NOTEBOOK_BYTES = 256 * 1024
const RUN_SUFFIX = '. The run may already have used credits; it was not retried.'

function modelKey(name: string): string {
  return name.toLowerCase().replace(/[\s._-]/g, '')
}

const MODEL_ALIASES = new Map(Array.from(KNOWN_MODELS, (name) => [modelKey(name), name]))
MODEL_ALIASES.set('gemini4neon', 'gemini-neon')

function resolveModel(name: string): string {
  if (KNOWN_MODELS.has(name)) return name
  return MODEL_ALIASES.get(modelKey(name)) ?? name
}

export interface ParsedAdvisorArgs {
  action: 'help' | 'models' | 'status' | 'run'
  role: AdvisorRole
  model?: string
  effort?: string
  sessionId?: string
  persistSession: boolean
  saveAssets: boolean
  context?: string
  conversationId?: string
  files: string[]
  outDir?: string
  asJson: boolean
  prompt: string
}

export function isAdvisorSlashPrompt(text: string): boolean {
  const s = text.trimStart()
  if (!s.toLowerCase().startsWith('/advisor')) return false
  const rest = s.slice('/advisor'.length)
  return rest === '' || /^\s/.test(rest)
}

export function advisorHelpText(): string {
  return [
    'Usage: sisu advisor [subcommand | options] <prompt>',
    '',
    'Subcommands:',
    '  sisu advisor models                        list available Perplexity models & roles',
    '  sisu advisor status                        check central .116 Perplexity gateway status',
    '',
    'Roles: advisor (default) | reviewer | executor | collaborator',
    '',
    'Options:',
    '  --role, -r <role>        advisor | reviewer | executor | collaborator',
    '  --model, -m <model>      mode or model alias (e.g. standard, high, gpt-6.3-astra, opus-5.6)',
    '  --effort, -e <level>     low | medium | high | max',
    '  --session, -s <id>       resume an existing advisor session (must belong to your account)',
    '  --persist                keep session for multi-turn collaboration (default for collaborator)',
    '  --file, -f <path>        attach a local file (repeatable, <= 10 MiB each)',
    '  --context <text>         pass extra conversation/workspace context',
    '  --save-assets            request generated output files from cloud execution',
    '  --out-dir <dir>          save returned assets to a local directory',
    '  --json                   print raw JSON response',
    '',
    'Examples:',
    '  sisu advisor reviewer gpt-6.3-astra --file ./plan.md "检查实验设计漏洞"',
    '  sisu advisor executor opus-5.6 "调研近半年 H5N1 疫苗临床进展"',
    '  sisu advisor collaborator gpt-6.3-astra --persist "一起优化这套架构"',
    '',
  ].join('\n')
}

export function parseAdvisorArgs(argv: string[]): ParsedAdvisorArgs {
  const base: ParsedAdvisorArgs = {
    action: 'run',
    role: 'advisor',
    persistSession: false,
    saveAssets: false,
    files: [],
    asJson: false,
    prompt: '',
  }
  if (!argv.length) {
    return { ...base, action: 'help' }
  }
  const first = argv[0].toLowerCase()
  if (first === 'help' || first === '-h' || first === '--help') {
    return { ...base, action: 'help' }
  }
  if (
    first === 'models' ||
    first === 'list-models' ||
    (first === 'model' &&
      (argv.length === 1 || (argv.length === 2 && argv[1].toLowerCase() === '--json')))
  ) {
    return { ...base, action: 'models', asJson: argv.some((a) => a.toLowerCase() === '--json') }
  }
  if (first === 'status' || first === 'usage') {
    return { ...base, action: 'status', asJson: argv.includes('--json') }
  }

  let roleSet = false
  let saveAssetsExplicit: boolean | undefined
  const promptParts: string[] = []
  let inPrompt = false

  for (let i = 0; i < argv.length; i += 1) {
    const tok = argv[i]
    const low = tok.toLowerCase()

    if (!inPrompt) {
      if (low === '--json') {
        base.asJson = true
        continue
      }
      if (low === '--persist') {
        base.persistSession = true
        continue
      }
      if (low === '--save-assets') {
        saveAssetsExplicit = true
        continue
      }
      if ((low === '--role' || low === '-r') && i + 1 < argv.length) {
        const mapped = ROLE_ALIASES[argv[i + 1].toLowerCase()]
        if (!mapped) throw new Error(`unsupported advisor role: ${argv[i + 1]}`)
        base.role = mapped
        roleSet = true
        i += 1
        continue
      }
      if ((low === '--model' || low === '-m') && i + 1 < argv.length) {
        base.model = resolveModel(argv[i + 1])
        i += 1
        continue
      }
      if ((low === '--effort' || low === '-e') && i + 1 < argv.length) {
        base.effort = argv[i + 1].toLowerCase()
        i += 1
        continue
      }
      if ((low === '--session' || low === '--resume' || low === '-s') && i + 1 < argv.length) {
        base.sessionId = argv[i + 1]
        base.persistSession = true
        i += 1
        continue
      }
      if ((low === '--file' || low === '-f') && i + 1 < argv.length) {
        base.files.push(argv[i + 1])
        i += 1
        continue
      }
      if (low === '--context' && i + 1 < argv.length) {
        base.context = argv[i + 1]
        i += 1
        continue
      }
      if (low === '--conversation' && i + 1 < argv.length) {
        base.conversationId = argv[i + 1]
        i += 1
        continue
      }
      if (low === '--out-dir' && i + 1 < argv.length) {
        base.outDir = argv[i + 1]
        saveAssetsExplicit = true
        i += 1
        continue
      }
      if (tok.includes('=')) {
        const idx = tok.indexOf('=')
        const k = tok.slice(0, idx).toLowerCase()
        const v = tok.slice(idx + 1)
        if (k === 'role' && ROLE_ALIASES[v.toLowerCase()]) {
          base.role = ROLE_ALIASES[v.toLowerCase()]
          roleSet = true
          continue
        }
        if (k === 'model' && v) {
          base.model = resolveModel(v)
          continue
        }
        if (k === 'effort' && v) {
          base.effort = v.toLowerCase()
          continue
        }
        if ((k === 'session' || k === 'session_id') && v) {
          base.sessionId = v
          base.persistSession = true
          continue
        }
      }
      if (!roleSet && ROLE_ALIASES[low]) {
        base.role = ROLE_ALIASES[low]
        roleSet = true
        continue
      }
      if (!base.model && (KNOWN_MODELS.has(low) || low.startsWith('pplx_'))) {
        base.model = tok
        continue
      }
      inPrompt = true
    }

    promptParts.push(tok)
  }

  base.prompt = promptParts.join(' ').trim()
  base.saveAssets = saveAssetsExplicit ?? base.role === 'executor'
  if (base.role === 'collaborator') {
    base.persistSession = true
  }
  if (!base.prompt) {
    if (base.role === 'reviewer' && (base.files.length > 0 || base.context || base.conversationId)) {
      base.prompt = '请严格评审提供的材料，按 Critical / Major / Minor 列出问题与具体修改建议。'
    } else {
      return { ...base, action: 'help' }
    }
  }
  return base
}

function resolveAttachment(fp: string): string {
  if (fp === '~' || fp.startsWith('~/')) return path.join(os.homedir(), fp.slice(2))
  return path.resolve(fp)
}

function notebookText(value: unknown): string {
  const text = Array.isArray(value) ? value.join('') : value
  return typeof text === 'string' ? text.slice(0, 4000) : ''
}

function compactNotebook(raw: Buffer): Buffer {
  let notebook
  try {
    notebook = JSON.parse(raw.toString('utf8'))
  } catch {
    return raw
  }
  if (!Array.isArray(notebook?.cells)) return raw
  delete notebook.metadata?.widgets
  for (const cell of notebook.cells) {
    if (!Array.isArray(cell?.outputs)) continue
    for (const output of cell.outputs) {
      if (!output || typeof output !== 'object') continue
      if (output.output_type === 'stream') output.text = notebookText(output.text)
      if (output.data) {
        const plain = output.data['text/plain']
        output.data = plain == null ? {} : { 'text/plain': notebookText(plain) }
      }
      delete output.traceback
    }
  }
  return Buffer.from(JSON.stringify(notebook))
}

function loadAttachments(filePaths: string[]) {
  const compacted: string[] = []
  const attachments = filePaths.map((fp) => {
    let resolved = resolveAttachment(fp)
    if (!fs.existsSync(resolved) && fp.startsWith('@')) resolved = resolveAttachment(fp.slice(1))
    if (!fs.existsSync(resolved)) {
      throw new Error(`attachment not found: ${fp}`)
    }
    const stat = fs.statSync(resolved)
    if (!stat.isFile()) {
      throw new Error(`attachment is not a file: ${fp}`)
    }
    const filename = path.basename(resolved)
    const notebook = filename.toLowerCase().endsWith('.ipynb')
    if (notebook && stat.size > MAX_RAW_NOTEBOOK_BYTES) {
      throw new Error(`notebook exceeds 100 MiB limit: ${fp}`)
    }
    if (!notebook && stat.size > MAX_ATTACHMENT_BYTES) {
      throw new Error(`attachment exceeds 10 MiB limit: ${fp}`)
    }
    const raw = fs.readFileSync(resolved)
    const buf = notebook && raw.length > COMPACT_NOTEBOOK_BYTES ? compactNotebook(raw) : raw
    if (buf.length > MAX_ATTACHMENT_BYTES) {
      throw new Error(`attachment exceeds 10 MiB limit: ${fp}`)
    }
    if (buf !== raw) compacted.push(filename)
    return {
      filename,
      content_base64: buf.toString('base64'),
    }
  })
  return { attachments, compacted }
}

function writeReturnedAssets(
  outDir: string | undefined,
  assets: Array<{ filename?: string; content_base64?: string | null; truncated?: boolean }>,
): string[] {
  if (!outDir || !assets.length) return []
  const saved: string[] = []
  const root = path.resolve(outDir)
  fs.mkdirSync(root, { recursive: true })
  for (const item of assets) {
    if (!item.filename || !item.content_base64 || item.truncated) continue
    const safeName = path.basename(item.filename)
    const dest = path.join(root, safeName)
    fs.writeFileSync(dest, Buffer.from(item.content_base64, 'base64'))
    saved.push(dest)
  }
  return saved
}

async function readErrorBody(res: HttpResponse): Promise<unknown> {
  try {
    return JSON.parse(await res.text())
  } catch {
    return {}
  }
}

async function readJsonObject(res: HttpResponse, label: string, suffix = ''): Promise<Record<string, any>> {
  let raw: string
  try {
    raw = await res.text()
  } catch (error) {
    const cause = error instanceof Error ? error.message : String(error)
    throw new Error(`${label} response interrupted (HTTP ${res.status}): ${cause}${suffix}`)
  }
  if (!raw.trim()) {
    throw new Error(`${label} returned an empty response body (HTTP ${res.status})${suffix}`)
  }
  let body
  try {
    body = JSON.parse(raw)
  } catch {
    throw new Error(`${label} returned invalid or truncated JSON (HTTP ${res.status}, ${raw.length} chars)${suffix}`)
  }
  if (!body || typeof body !== 'object' || Array.isArray(body)) {
    throw new Error(`${label} returned an unexpected JSON value (HTTP ${res.status})${suffix}`)
  }
  return body
}

export async function advisorCommand(
  argv: string[],
  http: HttpClient = defaultHttp,
): Promise<string> {
  const parsed = parseAdvisorArgs(argv)
  if (parsed.action === 'help') {
    return advisorHelpText()
  }

  const auth = requireAuth()
  const baseUrl = auth.api_base.replace(/\/+$/, '')

  if (parsed.action === 'models') {
    const res = await http(`${baseUrl}/api/advisor/models`, {
      headers: authHeaders(auth.token),
    })
    if (!res.ok) {
      throw new Error(errorDetail(await readErrorBody(res), `advisor models failed (${res.status})`))
    }
    const body = await readJsonObject(res, 'advisor models')
    if (parsed.asJson) return JSON.stringify(body, null, 2)
    const lines: string[] = ['Modes:']
    for (const m of body.modes || []) {
      lines.push(`  ${m.mode}  (${m.label}) — ${m.description || ''}`)
    }
    lines.push('', 'Models:')
    for (const m of body.models || []) {
      lines.push(`  ${m.model}  (${m.label})`)
    }
    lines.push('', `Roles: ${(body.roles || ['advisor', 'reviewer', 'executor', 'collaborator']).join(', ')}`)
    lines.push(`High-cost allowed: ${body.allow_high_cost ? 'yes' : 'no'}`)
    return lines.join('\n')
  }

  if (parsed.action === 'status') {
    const res = await http(`${baseUrl}/api/advisor/status`, {
      headers: authHeaders(auth.token),
    })
    if (!res.ok) {
      throw new Error(errorDetail(await readErrorBody(res), `advisor status failed (${res.status})`))
    }
    const body = await readJsonObject(res, 'advisor status')
    if (parsed.asJson) return JSON.stringify(body, null, 2)
    const comp = body.account?.capabilities?.computer || {}
    const plan = body.account?.capabilities?.plan || {}
    const eng = body.usage?.engineering || {}
    const bal = body.usage?.balance || {}
    const engOk = typeof eng.credits_left === 'number' && eng.credits_left > 0
    return [
      `gateway      ${body.ok ? 'ok' : 'down'} (in_flight ${body.in_flight ?? 0}/${body.max_concurrent ?? '?'})`,
      `plan         ${plan.tier || 'unknown'} (signed_in=${Boolean(body.account?.signed_in)})`,
      `engineering  ${engOk ? `available (${eng.credits_left}/${eng.credits_total}, ${eng.percent_left ?? '?'}% left)` : 'unavailable'}`,
      `cloud        ${comp.out_of_credits ? 'out of credits' : 'available'}${bal.credits !== undefined ? ` (balance=${bal.credits})` : ''}`,
    ].join('\n')
  }

  const { attachments, compacted } = loadAttachments(parsed.files)
  const payload: Record<string, unknown> = {
    prompt: parsed.prompt,
    role: parsed.role,
    model: parsed.model ?? null,
    effort: parsed.effort ?? null,
    context: parsed.context ?? null,
    conversation_id: parsed.conversationId ?? null,
    persist_session: parsed.persistSession,
    session_id: parsed.sessionId ?? null,
    save_assets: parsed.saveAssets,
    attachments,
  }

  const res = await http(`${baseUrl}/api/advisor/run`, {
    method: 'POST',
    headers: { ...authHeaders(auth.token), 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  })
  if (!res.ok) {
    throw new Error(errorDetail(await readErrorBody(res), `advisor failed (${res.status})`))
  }
  const body = await readJsonObject(res, 'advisor', RUN_SUFFIX)
  if (body.ok === false) {
    const code = typeof body.error === 'string' && body.error.trim() ? body.error : 'UNKNOWN'
    throw new Error(`advisor failed [${code}]: ${errorDetail(body, 'no error detail returned')}`)
  }

  const answer = typeof body.answer === 'string' ? body.answer.trim() : ''
  const role = body.role || parsed.role
  const model = body.model || parsed.model || 'standard'
  const assets = Array.isArray(body.assets) ? body.assets : []
  if (!answer) {
    const saved = writeReturnedAssets(parsed.outDir, assets)
    const fields = [`role=${role}`, `model=${model}`]
    if (typeof body.duration_ms === 'number') fields.push(`duration=${(body.duration_ms / 1000).toFixed(1)}s`)
    if (body.credits_used != null) fields.push(`credits=${body.credits_used}`)
    if (body.session_id && parsed.persistSession) fields.push(`session=${body.session_id}`)
    if (saved.length) fields.push(`saved=${saved.join(', ')}`)
    throw new Error(`advisor returned an empty answer (${fields.join(', ')})${RUN_SUFFIX}`)
  }
  if (parsed.asJson) return JSON.stringify(body, null, 2)

  const savedAssets = writeReturnedAssets(parsed.outDir, assets)
  const header = `[advisor · role=${role} · model=${model}]`
  const meta: string[] = []
  if (typeof body.duration_ms === 'number') meta.push(`${(body.duration_ms / 1000).toFixed(1)}s`)
  if (body.credits_used !== undefined && body.credits_used !== null) meta.push(`credits=${body.credits_used}`)
  if (body.session_id && parsed.persistSession) meta.push(`session=${body.session_id}`)
  if (savedAssets.length) meta.push(`saved=${savedAssets.join(', ')}`)
  for (const filename of compacted) meta.push(`compacted=${filename}`)

  const parts = [header, '', answer]
  if (meta.length) {
    parts.push('', `(${meta.join(' · ')})`)
  }
  return parts.join('\n')
}

export async function advisorFromSlashPrompt(
  rawPrompt: string,
  options: { conversationId?: string } = {},
  http: HttpClient = defaultHttp,
): Promise<string> {
  const rest = rawPrompt.trimStart().slice('/advisor'.length).trim()
  const argv = rest ? rest.split(/\s+/) : ['help']
  if (options.conversationId && argv[0] !== 'help' && argv[0] !== 'models' && argv[0] !== 'status') {
    argv.unshift('--conversation', options.conversationId)
  }
  return advisorCommand(argv, http)
}
