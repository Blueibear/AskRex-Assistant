import { runInNewContext } from 'node:vm'
import type { BrowserWindow } from 'electron'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

const { hasSwitch, getAppMetrics, quit, writeFileSync } = vi.hoisted(() => ({
  hasSwitch: vi.fn(),
  getAppMetrics: vi.fn(),
  quit: vi.fn(),
  writeFileSync: vi.fn()
}))

vi.mock('electron', () => ({ app: { commandLine: { hasSwitch }, getAppMetrics, quit } }))
vi.mock('fs', () => ({ writeFileSync }))
vi.mock('../src/main/handlers/logs', () => ({ appendElectronLog: vi.fn() }))

import { runInstalledArtifactSmoke, runInstalledFirstRunSmoke } from '../src/main/artifactSmoke'

const rendererPid = 1234

beforeEach(() => {
  vi.stubEnv('ASKREX_ARTIFACT_SMOKE_OUTPUT', 'synthetic-result.json')
  hasSwitch.mockReturnValue(false)
  getAppMetrics.mockReturnValue([{ pid: rendererPid, sandboxed: true }])
  writeFileSync.mockClear()
})

afterEach(() => vi.unstubAllEnvs())

function windowFixture(globals: Record<string, unknown> = {}) {
  const executeJavaScript = vi.fn<(source: string) => Promise<unknown>>()
    .mockImplementationOnce(async (source) => runInNewContext(source, { window: globals }))
    .mockResolvedValueOnce({ ok: true })
  const once = vi.fn()
  const window = {
    webContents: { executeJavaScript, once, getOSProcessId: () => rendererPid }
  } as unknown as BrowserWindow
  return { window, once, executeJavaScript }
}

it.each([runInstalledFirstRunSmoke, runInstalledArtifactSmoke])(
  'checks renderer globals before the installed smoke exercises IPC',
  async (runSmoke) => {
    const { window, once, executeJavaScript } = windowFixture({ rex: {} })
    expect(runSmoke(window)).toBe(true)
    const [event, didLoad] = once.mock.calls[0]
    expect(event).toBe('did-finish-load')
    didLoad()
    await vi.waitFor(() => expect(writeFileSync).toHaveBeenCalled())
    expect(executeJavaScript).toHaveBeenCalledTimes(2)
    expect(JSON.parse(writeFileSync.mock.calls[0][1])).toMatchObject({ ok: true })
  }
)

it('fails first-run smoke when the renderer exposes generic IPC', async () => {
  const { window, once, executeJavaScript } = windowFixture({ rex: { invoke: () => undefined } })
  runInstalledFirstRunSmoke(window)
  once.mock.calls[0][1]()
  await vi.waitFor(() => expect(writeFileSync).toHaveBeenCalled())
  expect(executeJavaScript).toHaveBeenCalledTimes(1)
  expect(JSON.parse(writeFileSync.mock.calls[0][1])).toMatchObject({
    ok: false,
    error: 'The installed renderer exposes privileged globals'
  })
})

it('fails authenticated smoke when sandboxing is explicitly disabled', async () => {
  hasSwitch.mockReturnValue(true)
  const { window, once, executeJavaScript } = windowFixture()
  runInstalledArtifactSmoke(window)
  once.mock.calls[0][1]()
  await vi.waitFor(() => expect(writeFileSync).toHaveBeenCalled())
  expect(hasSwitch).toHaveBeenCalledWith('no-sandbox')
  expect(executeJavaScript).not.toHaveBeenCalled()
  expect(JSON.parse(writeFileSync.mock.calls[0][1])).toMatchObject({
    ok: false,
    error: 'The installed smoke requires Chromium sandboxing'
  })
})
