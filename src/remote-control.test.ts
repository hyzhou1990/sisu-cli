import fs from 'fs'
import os from 'os'
import path from 'path'
import { encodeQrMatrix, renderQrUnicode } from './qr'
import {
  buildRemoteControlUrl,
  remoteControlCommand,
  type CommandRunner,
} from './remote-control'
import { writeAuth } from './store'

function makeFakeHttp(hosts: Array<{ host_id: string; hostname: string }>) {
  return jest.fn(async (url: string) => ({
    ok: true,
    status: 200,
    json: async () => (url.endsWith('/api/remote/hosts') ? { hosts } : {}),
    text: async () => '',
  })) as any
}

describe('QR code encoder & Unicode renderer', () => {
  it('encodes remote control URLs into a valid ISO QR matrix with finder and timing patterns', () => {
    const url = 'https://www.sisu.chat/remote?host=MacBook-Air.local'
    const matrix = encodeQrMatrix(url)
    expect(matrix).not.toBeNull()
    const size = matrix!.length
    expect(size).toBeGreaterThanOrEqual(29)
    expect((size - 17) % 4).toBe(0)

    const checkFinder = (r0: number, c0: number) => {
      for (let dr = 0; dr < 7; dr += 1) {
        for (let dc = 0; dc < 7; dc += 1) {
          const border = dr === 0 || dr === 6 || dc === 0 || dc === 6
          const center = dr >= 2 && dr <= 4 && dc >= 2 && dc <= 4
          expect(matrix![r0 + dr][c0 + dc]).toBe(border || center)
        }
      }
    }
    checkFinder(0, 0)
    checkFinder(0, size - 7)
    checkFinder(size - 7, 0)
    expect(matrix![size - 8][8]).toBe(true)

    const rendered = renderQrUnicode(url, { invert: true, quietZone: 2 })
    expect(rendered).not.toBeNull()
    const lines = rendered!.split('\n')
    expect(lines.length).toBe(Math.ceil((size + 4) / 2))
    for (const line of lines) {
      expect(line.length).toBe(size + 4)
      expect(line).toMatch(/^[█▀▄ ]+$/)
    }
  })
})

describe('sisu remote-control command', () => {
  let tmpHome: string
  const prevHome = process.env.SISU_HOME

  beforeEach(() => {
    tmpHome = fs.mkdtempSync(path.join(os.tmpdir(), 'sisu-cli-rc-'))
    process.env.SISU_HOME = tmpHome
    writeAuth({
      token: 'secret-jwt-token',
      email: 'alice@sisu.chat',
      user_id: 'u-1',
      api_base: 'https://www.sisu.chat',
    })
    const binDir = path.join(tmpHome, 'bin')
    fs.mkdirSync(binDir, { recursive: true })
    fs.writeFileSync(path.join(binDir, 'sisu-remote'), '#!/bin/sh\nexit 0\n', { mode: 0o755 })
  })

  afterEach(() => {
    if (prevHome === undefined) delete process.env.SISU_HOME
    else process.env.SISU_HOME = prevHome
    fs.rmSync(tmpHome, { recursive: true, force: true })
  })

  it('builds a clean host-scoped URL without embedding credentials', () => {
    expect(buildRemoteControlUrl('https://www.sisu.chat/', 'MacBook Pro')).toBe(
      'https://www.sisu.chat/remote?host=MacBook%20Pro',
    )
  })

  it('runs sisu-remote up --add-root --json and outputs host URL, QR code, and multi-session hint', async () => {
    const runner: CommandRunner = jest.fn(async (_file, args) => {
      expect(args).toEqual(['up', '--add-root', '/Users/test/proj', '--json'])
      return {
        exitCode: 0,
        stderr: '',
        stdout: JSON.stringify({
          host_id: 'dev-mac',
          backend: 'launchd',
          roots: ['/Users/test/proj', '/Users/test/other'],
          e2ee: true,
          remote_url: 'https://www.sisu.chat/remote?host=dev-mac',
        }),
      }
    })
    const http = makeFakeHttp([{ host_id: 'dev-mac', hostname: 'dev-mac' }])

    const output = await remoteControlCommand('', {
      http,
      runner,
      cwd: '/Users/test/proj',
      home: tmpHome,
      columns: 90,
      theme: 'dark',
      sleep: async () => {},
    })

    expect(output).toContain('Remote control active · E2EE on · host dev-mac (online)')
    expect(output).toContain('URL: https://www.sisu.chat/remote?host=dev-mac')
    expect(output).toContain('Roots: /Users/test/proj, /Users/test/other')
    expect(output).toContain('not limited to this single chat')
    expect(output).toMatch(/[█▀▄]{10,}/)
    expect(output).not.toContain('secret-jwt-token')
  })

  it('supports status and stop sub-actions', async () => {
    const runner: CommandRunner = jest.fn(async (_file, args) => {
      if (args[0] === 'service' && args[1] === 'status') {
        return {
          exitCode: 0,
          stderr: '',
          stdout: JSON.stringify({
            backend: 'launchd',
            host_id: 'dev-mac',
            roots: ['/Users/test/proj'],
            running: true,
          }),
        }
      }
      if (args[0] === 'down') {
        return { exitCode: 0, stderr: '', stdout: JSON.stringify({ stopped: true }) }
      }
      return { exitCode: 1, stderr: 'unexpected', stdout: '' }
    })
    const http = makeFakeHttp([{ host_id: 'dev-mac', hostname: 'dev-mac' }])

    const statusOut = await remoteControlCommand('status', {
      http,
      runner,
      home: tmpHome,
    })
    expect(statusOut).toContain('Remote control: running · cloud: online')

    const stopOut = await remoteControlCommand('stop', {
      http,
      runner,
      home: tmpHome,
    })
    expect(stopOut).toContain('Remote control stopped')
  })
})
