import fs from 'fs'
import os from 'os'
import path from 'path'
import { buildHookConfigObject, syncPaperAuditAssets } from './auditAssets'

describe('syncPaperAuditAssets', () => {
  let tmpDir: string

  beforeEach(() => {
    tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'sisu-audit-assets-'))
  })

  afterEach(() => {
    fs.rmSync(tmpDir, { recursive: true, force: true })
  })

  it('installs workflow, skills, hooks config, and paper_audit.py idempotently', () => {
    const sisuHome = path.join(tmpDir, '.sisu')
    const engineHome = path.join(sisuHome, 'engine')

    const customWf = path.join(engineHome, 'workflows', 'my-custom.rhai')
    fs.mkdirSync(path.dirname(customWf), { recursive: true })
    fs.writeFileSync(customWf, '// user custom workflow\n', 'utf8')

    const res = syncPaperAuditAssets(sisuHome, engineHome)
    expect(res.synced).toBe(true)
    expect(res.missingAssets).toEqual([])
    expect(res.preservedUserFiles).toEqual([])
    expect(res.skills).toEqual([
      'audit-bioinfo-stats',
      'audit-compliance',
      'audit-wetlab',
      'paper-audit-core',
    ])

    expect(fs.existsSync(path.join(engineHome, 'workflows', 'audit.rhai'))).toBe(true)
    expect(fs.readFileSync(customWf, 'utf8')).toBe('// user custom workflow\n')

    for (const s of res.skills) {
      expect(fs.existsSync(path.join(engineHome, 'skills', s, 'SKILL.md'))).toBe(true)
    }

    const toolsDir = path.join(sisuHome, 'tools', 'paper_audit')
    expect(fs.existsSync(path.join(toolsDir, 'paper_audit.py'))).toBe(true)
    expect(fs.existsSync(path.join(toolsDir, 'hooks', 'pre_tool_guard.py'))).toBe(true)
    expect(fs.existsSync(path.join(toolsDir, 'hooks', 'post_tool_verify.py'))).toBe(true)
    expect(fs.existsSync(path.join(toolsDir, 'hooks', 'on_interrupt_export.py'))).toBe(true)

    const hookJsonPath = path.join(engineHome, 'hooks', 'paper-audit.json')
    const parsed = JSON.parse(fs.readFileSync(hookJsonPath, 'utf8'))
    expect(parsed.hooks.PreToolUse[0].hooks[0].command).toContain(path.join(toolsDir, 'hooks'))
    expect(parsed.hooks.PostToolUse[0].hooks[0].command).toContain('post_tool_verify.py')
    expect(parsed.hooks.StopCancelled[0].hooks[0].command).toContain('on_interrupt_export.py')

    // Second run is idempotent
    const res2 = syncPaperAuditAssets(sisuHome, engineHome)
    expect(res2.synced).toBe(true)
  })

  it('handles paths with spaces, quotes, and $& safely without broken JSON or replacement leaks', () => {
    const weirdHome = path.join(tmpDir, 'Si Su "$&" 论文')
    const engineHome = path.join(weirdHome, 'engine')
    const res = syncPaperAuditAssets(weirdHome, engineHome)
    expect(res.synced).toBe(true)

    const hookJsonPath = path.join(engineHome, 'hooks', 'paper-audit.json')
    const raw = fs.readFileSync(hookJsonPath, 'utf8')
    expect(raw).not.toContain('__SISU_AUDIT_HOOKS_DIR__')
    const parsed = JSON.parse(raw)
    expect(parsed.hooks.PreToolUse[0].hooks[0].command).toContain('Si Su "$&" 论文')

    // Windows quoting check
    const winObj = buildHookConfigObject('C:\\Users\\Alice Smith\\.sisu\\tools\\paper_audit\\hooks', 'win32') as {
      hooks: { PreToolUse: Array<{ hooks: Array<{ command: string }> }> }
    }
    expect(winObj.hooks.PreToolUse[0].hooks[0].command).toMatch(/^python "C:\\Users\\Alice Smith\\/)
  })

  it('preserves both pre-existing and post-sync user-modified audit.rhai instead of overwriting', () => {
    const sisuHome = path.join(tmpDir, '.sisu')
    const engineHome = path.join(sisuHome, 'engine')
    const wfPath = path.join(engineHome, 'workflows', 'audit.rhai')

    // Case 1: Pre-existing user file BEFORE first sync must NOT be overwritten
    fs.mkdirSync(path.dirname(wfPath), { recursive: true })
    fs.writeFileSync(wfPath, '// pre-existing user audit.rhai\n', 'utf8')
    const firstPre = syncPaperAuditAssets(sisuHome, engineHome)
    expect(firstPre.synced).toBe(true)
    expect(firstPre.preservedUserFiles).toContain(wfPath)
    expect(fs.readFileSync(wfPath, 'utf8')).toBe('// pre-existing user audit.rhai\n')

    // Case 2: Post-sync modification on a managed file must also be preserved
    const sisuHome2 = path.join(tmpDir, '.sisu2')
    const engineHome2 = path.join(sisuHome2, 'engine')
    const wfPath2 = path.join(engineHome2, 'workflows', 'audit.rhai')
    const first = syncPaperAuditAssets(sisuHome2, engineHome2)
    expect(first.synced).toBe(true)

    fs.writeFileSync(wfPath2, '// user customized audit.rhai\n', 'utf8')
    const second = syncPaperAuditAssets(sisuHome2, engineHome2)
    expect(second.synced).toBe(true)
    expect(second.preservedUserFiles).toContain(wfPath2)
    expect(fs.readFileSync(wfPath2, 'utf8')).toBe('// user customized audit.rhai\n')
  })

  it('fails closed when assets root is absent or any required domain Skill is missing', () => {
    const sisuHome = path.join(tmpDir, '.sisu')
    const engineHome = path.join(sisuHome, 'engine')

    const missing = syncPaperAuditAssets(sisuHome, engineHome, path.join(tmpDir, 'nonexistent'))
    expect(missing.synced).toBe(false)
    expect(missing.missingAssets.length).toBeGreaterThan(0)

    const emptyRoot = path.join(tmpDir, 'empty-assets')
    fs.mkdirSync(emptyRoot, { recursive: true })
    const incomplete = syncPaperAuditAssets(sisuHome, engineHome, emptyRoot)
    expect(incomplete.synced).toBe(false)
    expect(incomplete.reason).toContain('incomplete assets')
    expect(incomplete.missingAssets.length).toBeGreaterThan(0)

    // Partial copy missing audit-compliance/SKILL.md must fail closed!
    const partialRoot = path.join(tmpDir, 'partial-assets')
    fs.cpSync(path.resolve(__dirname, '..', '..', 'assets', 'paper-audit'), partialRoot, { recursive: true })
    fs.rmSync(path.join(partialRoot, 'skills', 'audit-compliance', 'SKILL.md'))
    const missingSkill = syncPaperAuditAssets(sisuHome, engineHome, partialRoot)
    expect(missingSkill.synced).toBe(false)
    expect(missingSkill.missingAssets.some((m) => m.includes('audit-compliance'))).toBe(true)
  })

  it('withholds workflow activation when a critical protection component has incompatible user edits (P1 #9)', () => {
    const sisuHome = path.join(tmpDir, '.sisu-incompat')
    const engineHome = path.join(sisuHome, 'engine')
    const guardPath = path.join(sisuHome, 'tools', 'paper_audit', 'hooks', 'pre_tool_guard.py')
    fs.mkdirSync(path.dirname(guardPath), { recursive: true })
    fs.writeFileSync(guardPath, '# custom user guard\n', 'utf8')

    const res = syncPaperAuditAssets(sisuHome, engineHome)
    expect(res.synced).toBe(false)
    expect(res.reason).toContain('incompatible customized protection files')
    expect(res.preservedUserFiles).toContain(guardPath)
    expect(fs.readFileSync(guardPath, 'utf8')).toBe('# custom user guard\n')
    expect(fs.existsSync(path.join(engineHome, 'workflows', 'audit.rhai'))).toBe(false)
  })

  it('returns structured error instead of throwing when filesystem write fails (P2 #17)', () => {
    // Point sisuHome to a regular file so mkdirSync fails cleanly without crashing caller!
    const blockingFile = path.join(tmpDir, 'not-a-dir')
    fs.writeFileSync(blockingFile, 'x', 'utf8')
    const res = syncPaperAuditAssets(blockingFile, path.join(tmpDir, 'eng'))
    expect(res.synced).toBe(false)
    expect(res.reason).toContain('audit assets sync error')
  })
})
