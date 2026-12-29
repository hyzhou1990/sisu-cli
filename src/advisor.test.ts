import fs from 'fs'
import os from 'os'
import path from 'path'
import { advisorCommand, isAdvisorSlashPrompt, parseAdvisorArgs } from './advisor'
import { execCommand } from './commands'
import { syncAdvisorAssets } from './runtime/advisorAssets'
import { writeAuth } from './store'
import type { HttpClient } from './http'

function makeFakeHttp(handler: (url: string, init?: RequestInit) => { status: number; body: unknown }): HttpClient {
  return (async (url: string, init?: RequestInit) => {
    const { status, body } = handler(url, init)
    return {
      ok: status >= 200 && status < 300,
      status,
      json: async () => body,
      text: async () => JSON.stringify(body),
    } as unknown as Response
  }) as HttpClient
}

describe('advisor CLI & TUI integration', () => {
  const origHome = process.env.SISU_HOME
  let tmpDir: string

  beforeEach(() => {
    tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'sisu-advisor-test-'))
    process.env.SISU_HOME = tmpDir
    writeAuth({
      token: 'jwt-test-token',
      email: 'steve@wulab.cn',
      user_id: 'u-1',
      api_base: 'https://sisu.example.com',
      plan_code: 'pro',
      name: 'Steve',
    })
  })

  afterEach(() => {
    if (origHome === undefined) delete process.env.SISU_HOME
    else process.env.SISU_HOME = origHome
    fs.rmSync(tmpDir, { recursive: true, force: true })
  })

  it('parses roles, models, flags, and positional prompts', () => {
    expect(isAdvisorSlashPrompt('/advisor reviewer gpt-6.3-astra check this')).toBe(true)
    expect(isAdvisorSlashPrompt('/advisory nope')).toBe(false)

    const p1 = parseAdvisorArgs(['reviewer', 'gpt-6.3-astra', '检查统计方法'])
    expect(p1.action).toBe('run')
    expect(p1.role).toBe('reviewer')
    expect(p1.model).toBe('gpt-6.3-astra')
    expect(p1.prompt).toBe('检查统计方法')

    const p2 = parseAdvisorArgs(['--role', 'collaborator', '-m', 'opus-5.6', '--effort', 'high', '一起优化'])
    expect(p2.role).toBe('collaborator')
    expect(p2.model).toBe('opus-5.6')
    expect(p2.effort).toBe('high')
    expect(p2.persistSession).toBe(true)
    expect(p2.prompt).toBe('一起优化')

    const p3 = parseAdvisorArgs(['models'])
    expect(p3.action).toBe('models')

    const p4 = parseAdvisorArgs(['model'])
    expect(p4.action).toBe('models')
    expect(p4.asJson).toBe(false)

    const p5 = parseAdvisorArgs(['model', '--json'])
    expect(p5.action).toBe('models')
    expect(p5.asJson).toBe(true)

    const p6 = parseAdvisorArgs(['model', 'compare', 'options'])
    expect(p6.action).toBe('run')
    expect(p6.prompt).toBe('model compare options')
  })

  it('calls /api/advisor/models and /api/advisor/status with SiSu auth', async () => {
    const calls: string[] = []
    const http = makeFakeHttp((url) => {
      calls.push(url)
      if (url.endsWith('/api/advisor/models')) {
        return {
          status: 200,
          body: {
            modes: [{ mode: 'standard', label: 'Standard', description: 'Opus 5.6' }],
            models: [{ model: 'pplx_asi_gpt_6_3_astra', label: 'GPT-6.3 Astra' }],
            roles: ['advisor', 'reviewer', 'executor', 'collaborator'],
            allow_high_cost: true,
          },
        }
      }
      return {
        status: 200,
        body: {
          ok: true,
          in_flight: 0,
          max_concurrent: 3,
          account: { signed_in: true, capabilities: { plan: { tier: 'max' }, computer: { out_of_credits: false } } },
          usage: { balance: { credits: 5000 } },
        },
      }
    })

    const mOut = await advisorCommand(['models'], http)
    expect(mOut).toContain('GPT-6.3 Astra')
    expect(mOut).toContain('High-cost allowed: yes')

    const sOut = await advisorCommand(['status'], http)
    expect(sOut).toContain('gateway')
    expect(sOut).toContain('ok')
    expect(sOut).toContain('available')
    expect(calls).toEqual([
      'https://sisu.example.com/api/advisor/models',
      'https://sisu.example.com/api/advisor/status',
    ])
  })

  it('sends attachments, executes /advisor via execCommand, and saves returned assets', async () => {
    const sampleFile = path.join(tmpDir, 'notes.md')
    fs.writeFileSync(sampleFile, '# Experiment\n', 'utf8')
    const outDir = path.join(tmpDir, 'out')

    let seenBody: Record<string, unknown> = {}
    const http = makeFakeHttp((_url, init) => {
      seenBody = JSON.parse(String(init?.body || '{}'))
      return {
        status: 200,
        body: {
          role: seenBody.role,
          model: seenBody.model || 'standard',
          answer: 'Critical finding: add a negative control.',
          duration_ms: 2100,
          credits_used: 4.5,
          session_id: 'sess_xyz',
          assets: [
            {
              filename: 'review.md',
              content_base64: Buffer.from('# Review\n', 'utf8').toString('base64'),
              truncated: false,
            },
          ],
        },
      }
    })

    const out = await advisorCommand(
      ['reviewer', 'gpt-6.3-astra', '--file', sampleFile, '--out-dir', outDir, 'review this'],
      http,
    )
    expect(out).toContain('Critical finding: add a negative control.')
    expect(fs.readFileSync(path.join(outDir, 'review.md'), 'utf8')).toBe('# Review\n')
    expect((seenBody.attachments as Array<{ filename: string }>)[0].filename).toBe('notes.md')

    // Also works via `sisu exec "/advisor ..."`
    const execRes = await execCommand('/advisor executor opus-5.6 build summary', {}, http)
    expect(execRes.text).toContain('role=executor')
    expect(execRes.text).toContain('model=opus-5.6')
  })

  it('surfaces 403 feature denial cleanly', async () => {
    const http = makeFakeHttp(() => ({
      status: 403,
      body: { detail: { code: 'FEATURE_NOT_AVAILABLE', message: '外部顾问 (/advisor)功能仍在灰度开放中，当前账号暂未开放。' } },
    }))
    await expect(advisorCommand(['standard', 'hi'], http)).rejects.toThrow('灰度开放中')
  })

  it('syncs advisor.rhai workflow into engine home, upgrades unmodified managed files, and preserves user edits', () => {
    const eng = path.join(tmpDir, 'engine')
    const r1 = syncAdvisorAssets(tmpDir, eng)
    expect(r1.synced).toBe(true)
    const wf = path.join(eng, 'workflows', 'advisor.rhai')
    expect(fs.existsSync(wf)).toBe(true)

    // Simulate an upgrade from an unmodified older release (manifest hash matches installed file)
    const fakeAssets = path.join(tmpDir, 'upgraded-assets')
    fs.mkdirSync(path.join(fakeAssets, 'workflows'), { recursive: true })
    fs.writeFileSync(path.join(fakeAssets, 'workflows', 'advisor.rhai'), '// upgraded managed workflow\n', 'utf8')
    const rUpgrade = syncAdvisorAssets(tmpDir, eng, fakeAssets)
    expect(rUpgrade.synced).toBe(true)
    expect(rUpgrade.preservedUserFile).toBeUndefined()
    expect(fs.readFileSync(wf, 'utf8')).toBe('// upgraded managed workflow\n')

    // User-customized file must NOT be overwritten
    fs.writeFileSync(wf, '// custom user workflow\n', 'utf8')
    const r2 = syncAdvisorAssets(tmpDir, eng)
    expect(r2.preservedUserFile).toBe(true)
    expect(fs.readFileSync(wf, 'utf8')).toBe('// custom user workflow\n')
  })

  it('keeps advisor.rhai compliant with grok-build Rhai host workflow contracts', () => {
    const wfPath = path.resolve(__dirname, '..', 'assets', 'advisor', 'workflows', 'advisor.rhai')
    const src = fs.readFileSync(wfPath, 'utf8')

    // Must never call non-existent run_agent(...); host engine exposes 2-arg agent(prompt, opts)
    expect(src).not.toMatch(/\brun_agent\s*\(/)
    expect(src).toMatch(/\bagent\s*\(\s*consult_prompt\s*,\s*#\{/)
    expect(src).toMatch(/capability_mode:\s*"execute"/)
    expect(src).toMatch(/output_schema:\s*consult_schema/)

    // Must guard `args == ()` before reading any property on `args`
    const unitGuardIdx = src.indexOf('if args == ()')
    const firstArgsPropIdx = src.search(/\bargs\.[a-zA-Z_]/)
    expect(unitGuardIdx).toBeGreaterThan(-1)
    expect(firstArgsPropIdx).toBeGreaterThan(unitGuardIdx)

    // Rhai String::trim mutates in-place and returns (); never use `.trim()` as a value expression
    expect(src).not.toMatch(/\.trim\(\)\s*[!=]=/)
    expect(src).not.toMatch(/=\s*[^;\n]+\.trim\(\)/)
    expect(src).toMatch(/\bfn\s+trimmed\s*\(/)

    // Workflow exits must use `complete(#{ ... })` instead of bare top-level `return "..."`
    expect(src).toMatch(/\bcomplete\s*\(\s*#\{/)
    expect(src).not.toMatch(/^\s*return\s+"/m)
  })
})
