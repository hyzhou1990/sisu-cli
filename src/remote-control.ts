import { execFile } from 'child_process'
import fs from 'fs'
import os from 'os'
import path from 'path'
import { promisify } from 'util'
import { authHeaders, defaultHttp, HttpClient } from './http'
import { renderQrUnicode } from './qr'
import { getSisuHome, requireAuth } from './store'

const execFileAsync = promisify(execFile)

export interface ExecResult {
  stdout: string
  stderr: string
  exitCode: number
}

export type CommandRunner = (
  file: string,
  args: string[],
  options?: { env?: NodeJS.ProcessEnv; timeoutMs?: number },
) => Promise<ExecResult>

export interface RemoteControlOptions {
  http?: HttpClient
  runner?: CommandRunner
  cwd?: string
  home?: string
  columns?: number
  theme?: 'dark' | 'light'
  showQr?: boolean
  sleep?: (ms: number) => Promise<void>
}

interface UpJsonResult {
  host_id?: string
  backend?: string
  roots?: string[]
  e2ee?: boolean
  log_path?: string
  remote_url?: string
}

interface ServiceStatusJson {
  backend?: string
  host_id?: string
  roots?: string[]
  installed?: boolean
  running?: boolean
  pid?: number | null
  log_path?: string
  host_key_persisted?: boolean
}

const LOOPBACK_RE = /^(?:localhost|127\.0\.0\.1|\[::1\])(?::\d+)?$/i

export function buildRemoteControlUrl(apiBase: string, hostId: string): string {
  const base = apiBase.replace(/\/+$/, '')
  const trimmedHost = hostId.trim()
  if (!trimmedHost) return `${base}/remote`
  return `${base}/remote?host=${encodeURIComponent(trimmedHost)}`
}

function isSafeInstallerBase(apiBase: string): boolean {
  try {
    const parsed = new URL(apiBase)
    if (parsed.protocol === 'https:') return true
    if (parsed.protocol === 'http:' && LOOPBACK_RE.test(parsed.host)) return true
    return false
  } catch {
    return false
  }
}

function isExecutableFile(candidate: string): boolean {
  try {
    fs.accessSync(candidate, fs.constants.X_OK)
    return fs.statSync(candidate).isFile()
  } catch {
    return false
  }
}

export function findSisuRemoteBinary(
  home: string = getSisuHome(),
  envPath: string = process.env.PATH || '',
): string | null {
  const directCandidates = [
    path.join(home, 'bin', 'sisu-remote'),
    path.join(home, 'remote-venv', 'bin', 'sisu-remote'),
  ]
  for (const candidate of directCandidates) {
    if (isExecutableFile(candidate)) return candidate
  }
  for (const dir of envPath.split(path.delimiter)) {
    if (!dir) continue
    const candidate = path.join(dir, 'sisu-remote')
    if (isExecutableFile(candidate)) return candidate
  }
  return null
}

function readSavedRemoteConfig(home: string): { host_id?: string; roots?: string[] } {
  try {
    const raw = JSON.parse(fs.readFileSync(path.join(home, 'remote-config.json'), 'utf8'))
    return raw && typeof raw === 'object' ? raw : {}
  } catch {
    return {}
  }
}

export const defaultCommandRunner: CommandRunner = async (file, args, options) => {
  try {
    const { stdout, stderr } = await execFileAsync(file, args, {
      env: options?.env ?? process.env,
      timeout: options?.timeoutMs ?? 60_000,
      maxBuffer: 2 * 1024 * 1024,
    })
    return { stdout: String(stdout || ''), stderr: String(stderr || ''), exitCode: 0 }
  } catch (error: any) {
    return {
      stdout: String(error?.stdout || ''),
      stderr: String(error?.stderr || error?.message || ''),
      exitCode: typeof error?.code === 'number' ? error.code : 1,
    }
  }
}

function parseJsonSafe<T>(text: string): T | null {
  const trimmed = text.trim()
  if (!trimmed) return null
  try {
    return JSON.parse(trimmed) as T
  } catch {
    const start = trimmed.indexOf('{')
    const end = trimmed.lastIndexOf('}')
    if (start >= 0 && end > start) {
      try {
        return JSON.parse(trimmed.slice(start, end + 1)) as T
      } catch {
        return null
      }
    }
    return null
  }
}

async function fetchOnlineHosts(
  apiBase: string,
  token: string,
  http: HttpClient,
): Promise<Array<{ host_id?: string; hostname?: string; cwd_roots?: string[] }> | null> {
  try {
    const res = await http(`${apiBase}/api/remote/hosts`, {
      headers: authHeaders(token),
    })
    if (!res.ok) return null
    const body = await res.json().catch(() => null)
    return Array.isArray(body?.hosts) ? body.hosts : []
  } catch {
    return null
  }
}

async function waitForHostOnline(
  apiBase: string,
  token: string,
  hostId: string,
  http: HttpClient,
  sleep: (ms: number) => Promise<void>,
): Promise<boolean> {
  for (let attempt = 0; attempt < 3; attempt += 1) {
    const hosts = await fetchOnlineHosts(apiBase, token, http)
    if (hosts && hosts.some((h) => h.host_id === hostId || h.hostname === hostId)) {
      return true
    }
    if (attempt < 2) await sleep(600)
  }
  return false
}

async function ensureSisuRemote(
  apiBase: string,
  home: string,
  runner: CommandRunner,
): Promise<{ binary: string | null; error?: string }> {
  const existing = findSisuRemoteBinary(home)
  if (existing) return { binary: existing }

  const installUrl = `${apiBase.replace(/\/+$/, '')}/install-remote.sh`
  if (!isSafeInstallerBase(apiBase)) {
    return {
      binary: null,
      error: `sisu-remote is not installed. Run:\n  curl -fsSL ${installUrl} | bash -s -- --up`,
    }
  }

  const env: NodeJS.ProcessEnv = { ...process.env, SISU_HOME: home }
  const installScript = `curl -fsSL --proto '=https' --tlsv1.2 "$1" | bash`
  const script = installUrl.startsWith('https://')
    ? installScript
    : `curl -fsSL "$1" | bash`
  const res = await runner('bash', ['-c', script, '_', installUrl], {
    env,
    timeoutMs: 120_000,
  })
  const installed = findSisuRemoteBinary(home)
  if (res.exitCode === 0 && installed) {
    return { binary: installed }
  }
  const reason = (res.stderr || res.stdout || '').trim().split('\n')[0]
  return {
    binary: null,
    error: [
      `Could not auto-install sisu-remote${reason ? ` (${reason})` : ''}.`,
      `Install manually:\n  curl -fsSL ${installUrl} | bash -s -- --up`,
    ].join('\n'),
  }
}

function parseRemoteArgs(rawArg: string): {
  action: 'up' | 'status' | 'stop' | 'help'
  noQr: boolean
  explicitRoot?: string
} {
  const tokens = rawArg.trim().split(/\s+/).filter(Boolean)
  let action: 'up' | 'status' | 'stop' | 'help' = 'up'
  let noQr = false
  let explicitRoot: string | undefined

  for (let i = 0; i < tokens.length; i += 1) {
    const tok = tokens[i]
    if (tok === '--no-qr') {
      noQr = true
      continue
    }
    if (tok === '--root' && tokens[i + 1]) {
      explicitRoot = tokens[i + 1]
      i += 1
      continue
    }
    if (tok === 'status') {
      action = 'status'
    } else if (tok === 'stop' || tok === 'off' || tok === 'down') {
      action = 'stop'
    } else if (tok === 'help' || tok === '--help' || tok === '-h') {
      action = 'help'
    } else if (tok === 'up' || tok === 'start' || tok === 'on') {
      action = 'up'
    } else {
      action = 'help'
    }
  }
  return { action, noQr, explicitRoot }
}

function formatRemoteControlUsage(): string {
  return [
    'Usage: /remote-control [status|stop] [--no-qr] [--root <dir>]',
    '  /remote-control         bind this machine to your SiSu account & show URL + QR',
    '  /remote-control status  check local daemon & cloud online status',
    '  /remote-control stop    stop and remove the background remote daemon',
  ].join('\n')
}

export async function remoteControlCommand(
  rawArg = '',
  options: RemoteControlOptions = {},
): Promise<string> {
  const parsed = parseRemoteArgs(rawArg)
  if (parsed.action === 'help') return formatRemoteControlUsage()

  const auth = requireAuth()
  const http = options.http ?? defaultHttp
  const runner = options.runner ?? defaultCommandRunner
  const home = options.home ?? getSisuHome()
  const cwd = options.cwd ?? process.cwd()
  const columns = options.columns ?? process.stdout.columns ?? 80
  const theme = options.theme ?? 'dark'
  const showQr = (options.showQr ?? true) && !parsed.noQr
  const sleep = options.sleep ?? ((ms: number) => new Promise((r) => setTimeout(r, ms)))
  const env: NodeJS.ProcessEnv = { ...process.env, SISU_HOME: home }

  if (parsed.action === 'stop') {
    const binary = findSisuRemoteBinary(home)
    if (!binary) return 'sisu-remote is not installed (nothing to stop).'
    const res = await runner(binary, ['down'], { env })
    if (res.exitCode !== 0) {
      const detail = (res.stderr || res.stdout || '').trim()
      return `Failed to stop sisu-remote${detail ? `: ${detail}` : ''}`
    }
    return 'Remote control stopped and background service removed.\nRun /remote-control anytime to re-enable.'
  }

  if (parsed.action === 'status') {
    const binary = findSisuRemoteBinary(home)
    const saved = readSavedRemoteConfig(home)
    let svc: ServiceStatusJson | null = null
    if (binary) {
      const res = await runner(binary, ['service', 'status'], { env })
      if (res.exitCode === 0) svc = parseJsonSafe<ServiceStatusJson>(res.stdout)
    }
    const hostId = svc?.host_id || saved.host_id || os.hostname()
    const onlineHosts = await fetchOnlineHosts(auth.api_base, auth.token, http)
    const isOnline = Boolean(
      onlineHosts?.some((h) => h.host_id === hostId || h.hostname === hostId),
    )
    const url = buildRemoteControlUrl(auth.api_base, hostId)
    const roots = svc?.roots?.length ? svc.roots : saved.roots || []
    return [
      `Remote control: ${svc?.running ? 'running' : 'stopped'} · cloud: ${isOnline ? 'online' : 'offline'}`,
      `Host: ${hostId}${svc?.backend ? ` (${svc.backend})` : ''}`,
      `URL:  ${url}`,
      roots.length ? `Roots: ${roots.join(', ')}` : 'Roots: (default)',
      !binary ? 'Note: sisu-remote binary not found — run /remote-control to install & start.' : '',
    ]
      .filter(Boolean)
      .join('\n')
  }

  // Default action: `up`
  const ensured = await ensureSisuRemote(auth.api_base, home, runner)
  if (!ensured.binary) {
    return ensured.error || 'sisu-remote is not installed.'
  }

  const targetRoot = parsed.explicitRoot ? path.resolve(cwd, parsed.explicitRoot) : cwd
  let upInfo: UpJsonResult | null = null
  const primary = await runner(
    ensured.binary,
    ['up', '--add-root', targetRoot, '--json'],
    { env },
  )
  if (primary.exitCode === 0) {
    upInfo = parseJsonSafe<UpJsonResult>(primary.stdout)
  } else {
    // Graceful fallback for older sisu-remote versions without --add-root / --json
    const fallback = await runner(ensured.binary, ['up', '--root', targetRoot], { env })
    if (fallback.exitCode !== 0) {
      const detail = (fallback.stderr || primary.stderr || fallback.stdout || '').trim()
      return `Failed to start remote control${detail ? `: ${detail}` : ''}`
    }
  }

  const saved = readSavedRemoteConfig(home)
  const hostId = upInfo?.host_id || saved.host_id || os.hostname()
  const url = upInfo?.remote_url || buildRemoteControlUrl(auth.api_base, hostId)
  const roots = upInfo?.roots?.length ? upInfo.roots : saved.roots?.length ? saved.roots : [targetRoot]
  const e2eeLabel = upInfo?.e2ee === false ? 'E2EE off' : 'E2EE on'
  const online = await waitForHostOnline(auth.api_base, auth.token, hostId, http, sleep)

  const lines: string[] = [
    `Remote control active · ${e2eeLabel} · host ${hostId} (${online ? 'online' : 'connecting...'})`,
    `URL: ${url}`,
  ]

  if (showQr) {
    const qr = renderQrUnicode(url, { invert: theme === 'dark', quietZone: 2 })
    if (qr) {
      const qrWidth = qr.split('\n')[0]?.length ?? 0
      if (columns >= qrWidth + 2) {
        lines.push('', qr, '')
      }
    }
  }

  lines.push(
    `Roots: ${roots.join(', ')}`,
    'Open this URL on phone or any browser (signed into your SiSu account):',
    '  • Control this entire machine — not limited to this single chat',
    '  • Start new chats, 1-click resume local chats, review Git diffs & approve tools',
    'Tip: /remote-control status · /remote-control stop',
  )

  return lines.join('\n')
}
