import crypto from 'crypto'
import fs from 'fs'
import path from 'path'
import { getSisuHome, sisuEngineHome } from '../store'

export interface SyncAdvisorAssetsResult {
  synced: boolean
  reason?: string
  workflowPath?: string
  preservedUserFile?: boolean
}

export function advisorAssetsRoot(): string {
  return path.resolve(__dirname, '..', '..', 'assets', 'advisor')
}

function sha256(buf: Buffer): string {
  return crypto.createHash('sha256').update(buf).digest('hex')
}

export function syncAdvisorAssets(
  sisuHome = getSisuHome(),
  engineHome = sisuEngineHome(),
  assetsRoot = advisorAssetsRoot(),
): SyncAdvisorAssetsResult {
  const src = path.join(assetsRoot, 'workflows', 'advisor.rhai')
  if (!fs.existsSync(src)) {
    return { synced: false, reason: 'missing advisor.rhai asset' }
  }
  const dest = path.join(engineHome, 'workflows', 'advisor.rhai')
  const manifestPath = path.join(sisuHome, '.advisor-assets-manifest.json')
  try {
    const nextBuf = fs.readFileSync(src)
    const nextHash = sha256(nextBuf)
    let prevHash = ''
    try {
      const m = JSON.parse(fs.readFileSync(manifestPath, 'utf8')) as { hash?: string }
      if (typeof m.hash === 'string') prevHash = m.hash
    } catch {
      // fresh install
    }
    if (fs.existsSync(dest)) {
      const curHash = sha256(fs.readFileSync(dest))
      if (curHash === nextHash) {
        fs.writeFileSync(manifestPath, JSON.stringify({ version: 1, hash: nextHash }), 'utf8')
        return { synced: true, workflowPath: dest }
      }
      if (!prevHash || curHash !== prevHash) {
        return { synced: true, workflowPath: dest, preservedUserFile: true }
      }
    }
    fs.mkdirSync(path.dirname(dest), { recursive: true })
    fs.writeFileSync(dest, nextBuf)
    fs.mkdirSync(path.dirname(manifestPath), { recursive: true })
    fs.writeFileSync(manifestPath, JSON.stringify({ version: 1, hash: nextHash }), 'utf8')
    return { synced: true, workflowPath: dest }
  } catch (err) {
    return { synced: false, reason: err instanceof Error ? err.message : String(err) }
  }
}
