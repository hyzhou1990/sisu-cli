import fs from 'fs'
import os from 'os'
import path from 'path'
import { advisorCommand, isAdvisorSlashPrompt, parseAdvisorArgs } from './advisor'
import { execCommand } from './commands'
import { syncAdvisorAssets } from './runtime/advisorAssets'
import { writeAuth } from './store'
import { errorDetail, type HttpClient } from './http'

function rawHttp(raw: string | Error, status = 200) {
  const calls: string[] = []
  const http: HttpClient = async (url) => {
    calls.push(url)
    return {
      ok: status >= 200 && status < 300,
      status,
      json: async () => { throw new Error('expected text()') },
      text: async () => {
        if (raw instanceof Error) throw raw
        return raw
      },
    }
  }
  return { calls, http }
}

const runUrl = 'https://sisu.example.com/api/advisor/run'
const runSuffix = '. The run may already have used credits; it was not retried.'

async function expectRunFailure(raw: string | Error, message: string, flags: string[] = [], status = 200) {
  const { http, calls } = rawHttp(raw, status)
  await expect(advisorCommand([...flags, 'check this'], http)).rejects.toThrow(new Error(message))
  expect(calls).toEqual([runUrl])
}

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

  it('rejects whitespace-only keepalives without retrying', async () => {
    await expectRunFailure(' \n\t ', 'advisor returned an empty response body (HTTP 200)' + runSuffix)
  })

  it('reports the full raw length of truncated JSON after keepalives', async () => {
    const raw = '  \n{"answer":'
    await expectRunFailure(raw, `advisor returned invalid or truncated JSON (HTTP 200, ${raw.length} chars)${runSuffix}`)
  })

  it('includes the cause when reading the response is interrupted', async () => {
    await expectRunFailure(new Error('socket closed'), 'advisor response interrupted (HTTP 200): socket closed' + runSuffix)
  })

  it.each(['null', '[]', '"x"'])('rejects non-object JSON: %s', async (raw) => {
    await expectRunFailure(raw, 'advisor returned an unexpected JSON value (HTTP 200)' + runSuffix)
  })

  it('accepts valid JSON after whitespace and preserves raw answer formatting in JSON mode', async () => {
    const body = { ok: true, answer: '  result  ' }
    const { http } = rawHttp(' \n ' + JSON.stringify(body))
    await expect(advisorCommand(['--json', 'check'], http)).resolves.toBe(JSON.stringify(body, null, 2))
  })

  it.each([false, true])('rejects ok:false before writing assets or returning an answer (json=%s)', async (json) => {
    const outDir = path.join(tmpDir, 'failed')
    const body = {
      ok: false, error: 'UPSTREAM', detail: 'not available', answer: 'failure text',
      assets: [{ filename: 'ignored', content_base64: 'YQ==' }],
    }
    const flags = [...(json ? ['--json'] : []), '--out-dir', outDir]
    await expectRunFailure(JSON.stringify(body), 'advisor failed [UPSTREAM]: not available', flags)
    expect(fs.existsSync(outDir)).toBe(false)
    await expectRunFailure('{"ok":false,"error":" "}', 'advisor failed [UNKNOWN]: no error detail returned', flags)
  })

  it.each([false, true])('rejects missing, blank and non-string answers (json=%s)', async (json) => {
    for (const body of [{}, { ok: true, answer: ' \n' }, { answer: 42, session_id: 'not-persisted' }]) {
      await expectRunFailure(
        JSON.stringify(body),
        'advisor returned an empty answer (role=advisor, model=standard)' + runSuffix,
        json ? ['--json'] : [],
      )
    }
  })

  it('saves assets on empty answers and reports the path and available metadata even in JSON mode', async () => {
    const saved = path.join(tmpDir, 'result.txt')
    const body = {
      answer: '', duration_ms: 1200, credits_used: 0, session_id: 'abc',
      assets: [{ filename: 'result.txt', content_base64: Buffer.from('result').toString('base64') }],
    }
    await expectRunFailure(
      JSON.stringify(body),
      `advisor returned an empty answer (role=collaborator, model=neon, duration=1.2s, credits=0, session=abc, saved=${saved})${runSuffix}`,
      ['collaborator', 'neon', '--out-dir', tmpDir, '--json'],
    )
    expect(fs.readFileSync(saved, 'utf8')).toBe('result')
  })

  it('accepts older responses without ok', async () => {
    const { http } = rawHttp('{"answer":" yes "}')
    await expect(advisorCommand(['check'], http)).resolves.toBe('[advisor · role=advisor · model=standard]\n\nyes')
  })

  it('makes just one run request even if the server error body cannot be read', async () => {
    await expectRunFailure(new Error('disconnected'), 'advisor failed (503)', [], 503)
  })

  it('uses the HTTP fallback for non-JSON gateway errors', async () => {
    await expectRunFailure('<html>Bad gateway</html>', 'advisor failed (502)', [], 502)
  })

  it.each(['models', 'status'])('rejects malformed %s responses without a billing warning', async (action) => {
    const { http, calls } = rawHttp(' {')
    await expect(advisorCommand([action], http)).rejects.toThrow(
      new Error(`advisor ${action} returned invalid or truncated JSON (HTTP 200, 2 chars)`),
    )
    expect(calls).toEqual([`https://sisu.example.com/api/advisor/${action}`])
  })

  it('still displays down for a negative gateway status', async () => {
    await expect(advisorCommand(['status'], rawHttp('{"ok":false}').http)).resolves.toContain('down')
  })

  it('skips blank errors and combines FastAPI 422 validation messages', async () => {
    expect(errorDetail({ detail: ' ', error: 'code', message: 'later' }, 'fallback')).toBe('code')
    expect(errorDetail({ detail: { message: ' ' }, error: '\t', message: ' ' }, 'fallback')).toBe('fallback')
    const detail = [{ msg: 'missing field' }, { msg: ' ' }, null, {}, { msg: 'bad value' }]
    expect(errorDetail({ detail, error: 'later' }, 'fallback')).toBe('missing field; bad value')
    await expectRunFailure(JSON.stringify({ detail }), 'missing field; bad value', [], 422)
  })

  it('resolves ~/ and @~/ attachments using the home directory', async () => {
    const home = jest.spyOn(os, 'homedir').mockReturnValue(tmpDir)
    try {
      fs.writeFileSync(path.join(tmpDir, 'sample.txt'), 'a')
      const http = makeFakeHttp((_url, init) => {
        const sample = { filename: 'sample.txt', content_base64: 'YQ==' }
        expect(JSON.parse(String(init?.body)).attachments).toEqual([sample, sample])
        return { status: 200, body: { answer: 'ok' } }
      })
      await advisorCommand(['-f', '~/sample.txt', '-f', '@~/sample.txt', 'read'], http)
    } finally {
      home.mockRestore()
    }
  })

  it('compacts only large notebooks in memory before applying the upload limit', async () => {
    const large = path.join(tmpDir, 'large.ipynb')
    const small = path.join(tmpDir, 'small.ipynb')
    const sources = [['x = 1\n', 'print(x)'], '# Notes']
    const original = JSON.stringify({
      metadata: { widgets: { state: 1 }, other: true },
      cells: [
        { source: sources[0], outputs: [
          { output_type: 'stream', text: ['abc', 'd'.repeat(5000)] },
          { output_type: 'display_data', data: { 'image/png': 'a'.repeat(10 * 1024 * 1024), 'text/plain': ['x'.repeat(5000)] } },
          { output_type: 'error', traceback: ['trace'], ename: 'Error' },
        ] },
        { source: sources[1] },
      ],
    })
    const tiny = '{ "cells": [], "metadata": {"widgets":{}} }\n'
    fs.writeFileSync(large, original)
    fs.writeFileSync(small, tiny)
    const http = makeFakeHttp((_url, init) => {
      const [big, little] = JSON.parse(String(init?.body)).attachments
      const notebook = JSON.parse(Buffer.from(big.content_base64, 'base64').toString())
      expect(notebook.metadata).toEqual({ other: true })
      expect(notebook.cells.map((cell: { source: unknown }) => cell.source)).toEqual(sources)
      const outputs = notebook.cells[0].outputs
      expect(outputs[0].text).toBe('abc' + 'd'.repeat(3997))
      expect(outputs[1].data).toEqual({ 'text/plain': 'x'.repeat(4000) })
      expect(outputs[2]).not.toHaveProperty('traceback')
      expect(little.content_base64).toBe(Buffer.from(tiny).toString('base64'))
      return { status: 200, body: { answer: 'ok' } }
    })
    const text = await advisorCommand(['-f', large, '-f', small, 'read'], http)
    expect(text).toContain('(compacted=large.ipynb)')
    expect(fs.readFileSync(large, 'utf8')).toBe(original)
  })

  it('preserves unparseable notebook bytes and enforces the raw and final size limits', async () => {
    const file = path.join(tmpDir, 'invalid.ipynb')
    const bytes = Buffer.alloc(256 * 1024 + 1, 0xff)
    fs.writeFileSync(file, bytes)
    const args = ['-f', file, 'read']
    const http = makeFakeHttp((_url, init) => {
      expect(JSON.parse(String(init?.body)).attachments[0].content_base64).toBe(bytes.toString('base64'))
      return { status: 200, body: { answer: 'ok' } }
    })
    await expect(advisorCommand(args, http)).resolves.not.toContain('compacted=')
    const unused = rawHttp('{}')
    fs.truncateSync(file, 10 * 1024 * 1024 + 1)
    await expect(advisorCommand(args, unused.http)).rejects.toThrow('10 MiB')
    fs.truncateSync(file, 100 * 1024 * 1024 + 1)
    await expect(advisorCommand(args, unused.http)).rejects.toThrow('100 MiB')
    expect(unused.calls).toEqual([])
  })

  it('normalizes only known explicit model aliases', () => {
    expect(parseAdvisorArgs(['--model', 'gemini 4Neon', 'ask']).model).toBe('gemini-neon')
    expect(parseAdvisorArgs(['-m', 'GPT_6.3 Astra-Fast', 'ask']).model).toBe('gpt-6.3-astra-fast')
    expect(parseAdvisorArgs(['model=Gemini 4Neon', 'ask']).model).toBe('gemini-neon')
    expect(parseAdvisorArgs(['-m', 'neon', 'ask']).model).toBe('neon')
    expect(parseAdvisorArgs(['model=Custom_v1.0-Model', 'ask']).model).toBe('Custom_v1.0-Model')
  })

  it('propagates a blank 200 through exec /advisor without retrying', async () => {
    const { http, calls } = rawHttp('   ')
    await expect(execCommand('/advisor check', {}, http)).rejects.toThrow('empty response body')
    expect(calls).toEqual([runUrl])
  })

  it('requires a real answer in Rhai and instructs the agent to attach files, select models and never retry', () => {
    const src = fs.readFileSync(path.resolve(__dirname, '../assets/advisor/workflows/advisor.rhai'), 'utf8')
    expect(src).toContain('fn answer_body(s)')
    expect(src).toContain('text.starts_with("[advisor ·")')
    expect(src).toContain('answer_body(out) != ""')
    expect(src).toContain('type_of(out.ok) == "bool" && out.ok == true && answer_body(out.answer) != ""')
    expect(src).toContain('/advisor failed:')
    expect(src).toMatch(/every .*@path.*--file/i)
    expect(src).toMatch(/--model.*gemini 4Neon.*gemini-neon/)
    expect(src).toMatch(/never retry.*bill twice/i)
    expect(src).not.toContain('json_encode(out)')
  })
})
