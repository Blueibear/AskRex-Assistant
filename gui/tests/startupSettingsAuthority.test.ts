import { mkdirSync, mkdtempSync, readFileSync, renameSync, rmSync, writeFileSync } from 'fs'
import { tmpdir } from 'os'
import { join } from 'path'
import { expect, it, vi } from 'vitest'

const startup = vi.hoisted(() => ({
  ready: async (): Promise<void> => {},
  root: '',
  readStatus: vi.fn(),
  afterConfigRead: vi.fn(),
  beforeWindow: new Error('Stop before opening a window')
}))

vi.mock('electron', () => ({
  app: {
    isPackaged: false,
    on: vi.fn(),
    whenReady: () => ({
      then: (ready: () => Promise<void>) => { startup.ready = ready }
    })
  },
  BrowserWindow: {},
  dialog: {}
}))
vi.mock('@electron-toolkit/utils', () => ({ electronApp: { setAppUserModelId: vi.fn() } }))
vi.mock('../src/main/tray', () => ({}))
vi.mock('../src/main/handlers/logs', () => ({
  appendElectronLog: vi.fn(),
  writeElectronSessionStart: vi.fn()
}))
vi.mock('../src/main/handlers/setup', () => ({
  readSetupStatus: startup.readStatus,
  registerSetupHandlers: vi.fn()
}))
vi.mock('../src/main/handlers/setupPreview', () => ({ registerSetupPreviewHandlers: vi.fn() }))
vi.mock('../src/main/bridgeResolver', () => ({
  resolveRuntimeRoot: () => startup.root,
  validateBridges: () => ({ missingScripts: [], managedPythonMissing: false })
}))
vi.mock('../src/main/backgroundRuntime', () => ({
  applyBackgroundVoicePreference: () => ({ ok: true })
}))
vi.mock('../src/main/ipc', () => ({}))
vi.mock('../src/main/sessionIdentity', () => ({
  resolveElectronSessionIdentity: () => ({ userId: 'synthetic-user' })
}))
vi.mock('../src/main/window', () => ({
  createWindow: () => { throw startup.beforeWindow }
}))
vi.mock('../src/main/artifactSmoke', () => ({}))
vi.mock('../src/main/configStore', async (importOriginal) => {
  const store = await importOriginal<typeof import('../src/main/configStore')>()
  return {
    ...store,
    readRexConfigStrict: (...args: Parameters<typeof store.readRexConfigStrict>) => {
      const snapshot = store.readRexConfigStrict(...args)
      startup.afterConfigRead()
      return snapshot
    }
  }
})

it('preserves current runtime settings when startup encounters older saved integrations', async () => {
  startup.root = mkdtempSync(join(tmpdir(), 'askrex-startup-settings-'))
  try {
    const dir = join(startup.root, 'config')
    mkdirSync(dir)
    const configPath = join(dir, 'rex_config.json')
    const newerSettings = {
      email: { provider: 'imap' },
      runtime: { background_voice_enabled: false },
      models: { llm_model: 'new-selection' }
    }
    writeFileSync(configPath, JSON.stringify({
      ...newerSettings,
      runtime: { background_voice_enabled: true },
      models: { llm_model: 'old-selection' }
    }))
    writeFileSync(join(dir, 'gui_settings.json'), JSON.stringify({
      integrations: { emailProvider: 'gmail' }
    }))
    const newerPath = join(dir, 'newer.json')
    writeFileSync(newerPath, JSON.stringify(newerSettings))
    const settleNewerWrite = (): void => { renameSync(newerPath, configPath) }
    startup.readStatus.mockImplementationOnce(async () => {
      // A newer settings write may settle during the startup status check.
      settleNewerWrite()
      return { needs_setup: false, background_voice_enabled: false }
    }).mockResolvedValue({ needs_setup: false, background_voice_enabled: false })
    startup.afterConfigRead.mockImplementation(() => {
      // On the old startup path, a second update can settle after its file read.
      writeFileSync(newerPath, JSON.stringify({ ...newerSettings, models: { llm_model: 'current-selection' } }))
      settleNewerWrite()
    })

    await import('../src/main/index')
    await expect(startup.ready()).rejects.toBe(startup.beforeWindow)
    const persisted = JSON.parse(readFileSync(configPath, 'utf8')) as typeof newerSettings
    expect(persisted).toEqual({
      ...newerSettings,
      models: { llm_model: startup.afterConfigRead.mock.calls.length ? 'current-selection' : 'new-selection' }
    })
  } finally {
    rmSync(startup.root, { recursive: true, force: true })
  }
})
