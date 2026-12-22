import { beforeEach, describe, expect, it, vi } from 'vitest'

const startup = vi.hoisted(() => ({
  ready: async (): Promise<void> => {},
  readStatus: vi.fn(),
  chooseProfile: vi.fn(),
  createWindow: vi.fn(() => ({ isDestroyed: () => false })),
  quit: vi.fn(),
  completeSetup: async (): Promise<void> => {},
  registerAuthenticated: vi.fn(),
  ensureBackground: vi.fn(() => ({ attempted: true, launched: true, registrationOk: true })),
  applyBackground: vi.fn(() => ({ ok: true })),
  identity: { userId: 'synthetic-owner' }
}))

vi.mock('electron', () => ({
  app: {
    isPackaged: true,
    on: vi.fn(),
    quit: startup.quit,
    whenReady: () => ({
      then: (ready: () => Promise<void>) => { startup.ready = ready }
    })
  },
  BrowserWindow: {},
  dialog: { showMessageBoxSync: startup.chooseProfile, showErrorBox: vi.fn() }
}))
vi.mock('@electron-toolkit/utils', () => ({ electronApp: { setAppUserModelId: vi.fn() } }))
vi.mock('../src/main/tray', () => ({ createTray: vi.fn() }))
vi.mock('../src/main/handlers/logs', () => ({
  appendElectronLog: vi.fn(),
  writeElectronSessionStart: vi.fn()
}))
vi.mock('../src/main/handlers/setup', () => ({
  readSetupStatus: startup.readStatus,
  registerSetupHandlers: (complete: () => Promise<void>) => { startup.completeSetup = complete }
}))
vi.mock('../src/main/handlers/setupPreview', () => ({
  registerSetupPreviewHandlers: vi.fn(),
  unregisterSetupPreviewHandlers: vi.fn()
}))
vi.mock('../src/main/bridgeResolver', () => ({
  validateBridges: () => ({ missingScripts: [], managedPythonMissing: false })
}))
vi.mock('../src/main/backgroundRuntime', () => ({
  ensureBackgroundRuntime: startup.ensureBackground,
  applyBackgroundVoicePreference: startup.applyBackground
}))
vi.mock('../src/main/ipc', () => ({
  registerAuthenticatedIpcHandlers: startup.registerAuthenticated
}))
vi.mock('../src/main/sessionIdentity', () => {
  class AmbiguousElectronIdentityError extends Error {
    knownUserIds = ['synthetic-owner', 'other-owner']
  }
  return {
    AmbiguousElectronIdentityError,
    resolveElectronSessionIdentity: () => { throw new AmbiguousElectronIdentityError() },
    selectElectronSessionUser: () => startup.identity
  }
})
vi.mock('../src/main/window', () => ({ createWindow: startup.createWindow }))
vi.mock('../src/main/artifactSmoke', () => ({ runInstalledArtifactSmoke: () => false }))

describe('background listening consent after profile selection', () => {
  beforeEach(async () => {
    vi.clearAllMocks()
    startup.readStatus.mockReset()
    await import('../src/main/index')
  })

  it.each([true, false])('uses the changed preference when listening was initially %s', async (initial) => {
    let enabled = initial
    startup.readStatus.mockImplementation(async () => ({
      needs_setup: false, background_voice_enabled: enabled
    }))
    startup.chooseProfile.mockImplementation(() => {
      enabled = !initial
      return 0
    })

    await startup.ready()

    expect(startup.readStatus).toHaveBeenCalledTimes(2)
    const latestRead = startup.readStatus.mock.invocationCallOrder[1]
    const backgroundAction = initial ? startup.applyBackground : startup.ensureBackground
    const backgroundCall = backgroundAction.mock.invocationCallOrder[0]
    expect(backgroundCall).toBeGreaterThan(latestRead)
    expect(startup.createWindow.mock.invocationCallOrder[0]).toBeGreaterThan(backgroundCall)
    expect(startup.registerAuthenticated).toHaveBeenCalledTimes(1)
    if (initial) {
      expect(startup.ensureBackground).not.toHaveBeenCalled()
      expect(startup.applyBackground).toHaveBeenCalledWith(startup.identity, false)
    } else {
      expect(startup.ensureBackground).toHaveBeenCalledWith(startup.identity)
      expect(startup.applyBackground).not.toHaveBeenCalled()
    }
  })

  it('leaves listening untouched when the fresh settings check fails', async () => {
    startup.readStatus.mockResolvedValueOnce({ needs_setup: false, background_voice_enabled: true })
      .mockRejectedValueOnce(new Error('Synthetic status failure'))
    startup.chooseProfile.mockReturnValue(0)

    await startup.ready()

    expect(startup.registerAuthenticated).toHaveBeenCalledTimes(1)
    expect(startup.ensureBackground).not.toHaveBeenCalled()
    expect(startup.applyBackground).not.toHaveBeenCalled()
  })

  it('does not reconcile background listening when profile selection is cancelled', async () => {
    startup.readStatus.mockResolvedValue({ needs_setup: false, background_voice_enabled: true })
    startup.chooseProfile.mockReturnValue(2)

    await startup.ready()

    expect(startup.readStatus).toHaveBeenCalledTimes(1)
    expect(startup.quit).toHaveBeenCalledTimes(1)
    expect(startup.createWindow).not.toHaveBeenCalled()
    expect(startup.registerAuthenticated).not.toHaveBeenCalled()
    expect(startup.ensureBackground).not.toHaveBeenCalled()
    expect(startup.applyBackground).not.toHaveBeenCalled()
  })

  it('shares the fresh settings check and registration across concurrent setup completions', async () => {
    startup.readStatus.mockResolvedValueOnce({ needs_setup: true, background_voice_enabled: false })
      .mockRejectedValueOnce(new Error('Synthetic status failure'))
      .mockResolvedValueOnce({ needs_setup: false, background_voice_enabled: true })
    startup.chooseProfile.mockReturnValue(0)
    await startup.ready()

    await expect(startup.completeSetup()).rejects.toThrow('Setup was saved')
    expect(startup.registerAuthenticated).not.toHaveBeenCalled()
    expect(startup.ensureBackground).not.toHaveBeenCalled()

    await Promise.all([startup.completeSetup(), startup.completeSetup()])

    expect(startup.readStatus).toHaveBeenCalledTimes(3)
    expect(startup.registerAuthenticated).toHaveBeenCalledTimes(1)
    expect(startup.ensureBackground).toHaveBeenCalledTimes(1)
    expect(startup.applyBackground).not.toHaveBeenCalled()
  })
})
