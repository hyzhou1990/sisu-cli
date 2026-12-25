import crypto from 'crypto'
import fs from 'fs'
import path from 'path'
import { getSisuHome, sisuEngineHome } from '../store'

export interface SyncPaperAuditResult {
  synced: boolean
  reason?: string
  missingAssets: string[]
  preservedUserFiles: string[]
  workflowPath?: string
  hookConfigPath?: string
  toolsDir?: string
  skills: string[]
}

const REQUIRED_RELATIVE_ASSETS = [
  path.join('workflows', 'audit.rhai'),
  path.join('tools', 'paper_audit.py'),
  path.join('hooks', 'pre_tool_guard.py'),
  path.join('hooks', 'post_tool_verify.py'),
  path.join('hooks', 'on_interrupt_export.py'),
  path.join('skills', 'paper-audit-core', 'SKILL.md'),
  path.join('skills', 'audit-wetlab', 'SKILL.md'),
  path.join('skills', 'audit-bioinfo-stats', 'SKILL.md'),
  path.join('skills', 'audit-compliance', 'SKILL.md'),
] as const

export function paperAuditAssetsRoot(): string {
  // Works from both src/runtime/ (ts-jest) and dist/runtime/ (compiled package)
  return path.resolve(__dirname, '..', '..', 'assets', 'paper-audit')
}

function sha256Buffer(buf: Buffer): string {
  return crypto.createHash('sha256').update(buf).digest('hex')
}

function atomicWriteBuffer(dest: string, content: Buffer, mode?: number): void {
  const dir = path.dirname(dest)
  fs.mkdirSync(dir, { recursive: true })
  const tmp = path.join(dir, `.${path.basename(dest)}.${process.pid}.${crypto.randomBytes(4).toString('hex')}.tmp`)
  try {
    fs.writeFileSync(tmp, content)
    if (mode !== undefined && process.platform !== 'win32') {
      fs.chmodSync(tmp, mode)
    }
    fs.renameSync(tmp, dest)
  } finally {
    if (fs.existsSync(tmp)) {
      try {
        fs.unlinkSync(tmp)
      } catch {
        // ignore cleanup race
      }
    }
  }
}

interface ManagedManifest {
  version: number
  files: Record<string, string> // destPath -> sha256 last written by sisu
}

function readManagedManifest(manifestPath: string): ManagedManifest {
  try {
    const parsed = JSON.parse(fs.readFileSync(manifestPath, 'utf8')) as Partial<ManagedManifest>
    if (parsed && typeof parsed.files === 'object' && parsed.files !== null) {
      return { version: 1, files: { ...parsed.files } }
    }
  } catch {
    // fresh install
  }
  return { version: 1, files: {} }
}

/**
 * Write a managed file atomically ONLY if:
 *  - dest does not exist yet, OR
 *  - dest already matches our previous managed hash (or already equals next).
 * If a user customized dest locally, preserve it and record in preservedUserFiles.
 */
function syncManagedBuffer(
  dest: string,
  next: Buffer,
  managed: ManagedManifest,
  preservedUserFiles: string[],
  mode?: number,
): void {
  const nextHash = sha256Buffer(next)
  if (fs.existsSync(dest)) {
    const curBuf = fs.readFileSync(dest)
    const curHash = sha256Buffer(curBuf)
    if (curHash === nextHash) {
      managed.files[dest] = nextHash
      return
    }
    const prevManagedHash = managed.files[dest]
    if (!prevManagedHash || curHash !== prevManagedHash) {
      // Either a pre-existing user-authored file (first sync) or modified after install — preserve!
      preservedUserFiles.push(dest)
      return
    }
  }
  atomicWriteBuffer(dest, next, mode)
  managed.files[dest] = nextHash
}

function shellQuote(arg: string, platform: NodeJS.Platform): string {
  if (platform === 'win32') {
    // PowerShell / cmd compatible double-quoted path escaping
    return `"${arg.replace(/"/g, '""')}"`
  }
  // POSIX single-quote escaping: safe against spaces, $, `, ", \, and $&
  return `'${arg.replace(/'/g, "'\\''")}'`
}

export function buildHookConfigObject(
  hooksScriptDir: string,
  platform: NodeJS.Platform = process.platform,
): Record<string, unknown> {
  const pyCmd = platform === 'win32' ? 'python' : 'python3'
  const cmdFor = (scriptName: string) => `${pyCmd} ${shellQuote(path.join(hooksScriptDir, scriptName), platform)}`

  return {
    hooks: {
      PreToolUse: [
        {
          matcher: '*',
          hooks: [
            {
              type: 'command',
              command: cmdFor('pre_tool_guard.py'),
              timeout: 5,
            },
          ],
        },
      ],
      PostToolUse: [
        {
          matcher: '*',
          hooks: [
            {
              type: 'command',
              command: cmdFor('post_tool_verify.py'),
              timeout: 10,
            },
          ],
        },
      ],
      StopCancelled: [
        {
          matcher: '*',
          hooks: [
            {
              type: 'command',
              command: cmdFor('on_interrupt_export.py'),
              timeout: 30,
            },
          ],
        },
      ],
      StopFailure: [
        {
          matcher: '*',
          hooks: [
            {
              type: 'command',
              command: cmdFor('on_interrupt_export.py'),
              timeout: 30,
            },
          ],
        },
      ],
    },
  }
}

/**
 * Atomically and idempotently install/update the bundled /audit workflow, domain Skills,
 * Hooks, and deterministic paper_audit Python toolkit into ~/.sisu/engine and ~/.sisu/tools/paper_audit.
 *
 * Publishes dependencies FIRST (tools -> hooks -> skills) and the entrypoint workflow LAST,
 * validates required assets before claiming synced=true, and preserves user-edited files.
 */
export function syncPaperAuditAssets(
  sisuHome = getSisuHome(),
  engineHome = sisuEngineHome(),
  assetsRoot = paperAuditAssetsRoot(),
  platform: NodeJS.Platform = process.platform,
): SyncPaperAuditResult {
  if (!fs.existsSync(assetsRoot)) {
    return {
      synced: false,
      reason: 'assets missing',
      missingAssets: [...REQUIRED_RELATIVE_ASSETS],
      preservedUserFiles: [],
      skills: [],
    }
  }

  const missingAssets = REQUIRED_RELATIVE_ASSETS.filter(
    (rel) => !fs.existsSync(path.join(assetsRoot, rel)),
  )
  if (missingAssets.length > 0) {
    return {
      synced: false,
      reason: `incomplete assets: missing ${missingAssets.join(', ')}`,
      missingAssets,
      preservedUserFiles: [],
      skills: [],
    }
  }

  // Persist ownership manifest atomically, and guard against incompatible customized protection components (P1 #9 & P2 #17)
  try {
    const toolsDir = path.join(sisuHome, 'tools', 'paper_audit')
    const hooksScriptDir = path.join(toolsDir, 'hooks')
    const managedManifestPath = path.join(toolsDir, 'managed_assets.json')
    const managed = readManagedManifest(managedManifestPath)
    const preservedUserFiles: string[] = []
    const criticalProtectionPaths = new Set<string>()

    // 1. Deterministic Python toolkit FIRST
    const toolSrc = path.join(assetsRoot, 'tools', 'paper_audit.py')
    const toolDest = path.join(toolsDir, 'paper_audit.py')
    criticalProtectionPaths.add(toolDest)
    syncManagedBuffer(
      toolDest,
      fs.readFileSync(toolSrc),
      managed,
      preservedUserFiles,
      0o755,
    )

    // 2. Hook scripts + JSON.stringify-generated hook config (no string template injection!)
    const hooksAssetsDir = path.join(assetsRoot, 'hooks')
    for (const fn of fs.readdirSync(hooksAssetsDir).sort()) {
      if (!fn.endsWith('.py')) continue
      const hDest = path.join(hooksScriptDir, fn)
      criticalProtectionPaths.add(hDest)
      syncManagedBuffer(
        hDest,
        fs.readFileSync(path.join(hooksAssetsDir, fn)),
        managed,
        preservedUserFiles,
        0o755,
      )
    }
    const hookConfigPath = path.join(engineHome, 'hooks', 'paper-audit.json')
    criticalProtectionPaths.add(hookConfigPath)
    const hookJson = `${JSON.stringify(buildHookConfigObject(hooksScriptDir, platform), null, 2)}\n`
    syncManagedBuffer(hookConfigPath, Buffer.from(hookJson, 'utf8'), managed, preservedUserFiles)

    // 3. Domain Skills -> <engineHome>/skills/<skill>/SKILL.md
    const skills: string[] = []
    const skillsRoot = path.join(assetsRoot, 'skills')
    for (const entry of fs.readdirSync(skillsRoot, { withFileTypes: true })) {
      if (!entry.isDirectory()) continue
      const skillFile = path.join(skillsRoot, entry.name, 'SKILL.md')
      if (!fs.existsSync(skillFile)) continue
      syncManagedBuffer(
        path.join(engineHome, 'skills', entry.name, 'SKILL.md'),
        fs.readFileSync(skillFile),
        managed,
        preservedUserFiles,
      )
      skills.push(entry.name)
    }
    skills.sort()

    // Check if any critical protection component (paper_audit.py, hooks, hook config) was preserved as an incompatible user override!
    const incompatibleProtection = preservedUserFiles.filter((p) => criticalProtectionPaths.has(p))
    const workflowPath = path.join(engineHome, 'workflows', 'audit.rhai')
    if (incompatibleProtection.length > 0) {
      // Withhold activation of the managed workflow until required protection components are compatible.
      // If we previously installed a managed audit.rhai (matching managed hash), remove it so stale activation cannot run.
      if (fs.existsSync(workflowPath) && managed.files[workflowPath]) {
        const curWfHash = sha256Buffer(fs.readFileSync(workflowPath))
        if (curWfHash === managed.files[workflowPath]) {
          fs.unlinkSync(workflowPath)
          delete managed.files[workflowPath]
        }
      }
      atomicWriteBuffer(managedManifestPath, Buffer.from(`${JSON.stringify(managed, null, 2)}\n`, 'utf8'))
      return {
        synced: false,
        reason: `incompatible customized protection files preserved (workflow withheld): ${incompatibleProtection.join(', ')}`,
        missingAssets: [],
        preservedUserFiles,
        hookConfigPath,
        toolsDir,
        skills,
      }
    }

    // 4. Entrypoint workflow LAST (only visible once tools, hooks, and skills are all compatible and in place)
    const workflowSrc = path.join(assetsRoot, 'workflows', 'audit.rhai')
    syncManagedBuffer(workflowPath, fs.readFileSync(workflowSrc), managed, preservedUserFiles)

    // Persist ownership manifest atomically
    atomicWriteBuffer(managedManifestPath, Buffer.from(`${JSON.stringify(managed, null, 2)}\n`, 'utf8'))

    return {
      synced: true,
      missingAssets: [],
      preservedUserFiles,
      workflowPath,
      hookConfigPath,
      toolsDir,
      skills,
    }
  } catch (err) {
    const msg = err instanceof Error ? err.message : String(err)
    return {
      synced: false,
      reason: `audit assets sync error: ${msg}`,
      missingAssets: [],
      preservedUserFiles: [],
      skills: [],
    }
  }
}
