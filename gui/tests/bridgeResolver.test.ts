/**
 * US-018: Vitest tests for bridgeResolver.ts
 *
 * Asserts that resolveBridgePath() returns the correct absolute path in both
 * dev mode (app.isPackaged === false) and packaged mode (app.isPackaged === true).
 */

import { join } from 'path'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

// vi.hoisted lifts this block before all imports so mockApp is available
// inside the vi.mock factory below.
const { mockApp } = vi.hoisted(() => ({
  mockApp: {
    isPackaged: false,
    getAppPath: vi.fn().mockReturnValue('/fake/app'),
    getPath: vi.fn().mockReturnValue('/fake/user-data'),
  },
}))

const { mockExistsSync } = vi.hoisted(() => ({
  mockExistsSync: vi.fn<(path: string) => boolean>().mockReturnValue(false),
}))

// Replace the 'electron' module with our controllable mock.
vi.mock('electron', () => ({ app: mockApp }))
vi.mock('fs', () => ({ existsSync: mockExistsSync }))

// Import after mocks are registered.
import {
  bridgeSpawnOptions,
  resolveBridgePath,
  resolvePythonCommand,
  resolvePythonwCommand,
  resolveRuntimeRoot,
  validateBridges
} from '../src/main/bridgeResolver'

describe('resolveBridgePath', () => {
  beforeEach(() => {
    mockApp.isPackaged = false
    mockApp.getAppPath.mockReturnValue('/fake/app')
    mockApp.getPath.mockReturnValue('/fake/user-data')
    // process.resourcesPath is an Electron global absent in plain Node.
    Object.defineProperty(process, 'resourcesPath', {
      value: '/fake/resources',
      writable: true,
      configurable: true,
    })
    mockExistsSync.mockReset().mockReturnValue(false)
  })

  it('dev mode: resolves to <appPath>/../bridge/<script>', () => {
    const result = resolveBridgePath('rex_tasks_bridge.py')
    expect(result).toBe(join('/fake/app', '..', 'bridge', 'rex_tasks_bridge.py'))
  })

  it('packaged mode: resolves to <resourcesPath>/bridge/<script>', () => {
    mockApp.isPackaged = true
    const result = resolveBridgePath('rex_tasks_bridge.py')
    expect(result).toBe(join('/fake/resources', 'bridge', 'rex_tasks_bridge.py'))
  })

  it('packaged mode: resolves only the managed Python runtime', () => {
    mockApp.isPackaged = true
    mockExistsSync.mockImplementation((path) => path === join('/fake/resources', 'python', 'python.exe'))
    expect(resolvePythonCommand()).toBe(join('/fake/resources', 'python', 'python.exe'))
  })

  it('packaged mode: fails closed when the managed runtime is missing', () => {
    mockApp.isPackaged = true
    expect(() => resolvePythonCommand()).toThrow(
      /^AskRex managed Python runtime is missing\. Reinstall AskRex to restore it\.$/
    )
  })

  it('packaged mode: resolves the managed windowless Python runtime', () => {
    mockApp.isPackaged = true
    const pythonw = join('/fake/resources', 'python', 'pythonw.exe')
    mockExistsSync.mockImplementation((path) => path === pythonw)
    expect(resolvePythonwCommand()).toBe(pythonw)
  })

  it('packaged mode: fails closed when pythonw is missing', () => {
    mockApp.isPackaged = true
    expect(() => resolvePythonwCommand()).toThrow(
      /^AskRex managed Python windowless runtime is missing\. Reinstall AskRex to restore it\.$/
    )
  })

  it('packaged bridge validation leaves background-only pythonw failure to bootstrap', () => {
    mockApp.isPackaged = true
    const pythonw = join('/fake/resources', 'python', 'pythonw.exe')
    mockExistsSync.mockImplementation((path) => path !== pythonw)
    expect(validateBridges()).toEqual({ missingScripts: [], managedPythonMissing: false })
  })

  it('reports missing packaged files by registered name without logging resource paths', () => {
    mockApp.isPackaged = true
    const missingScript = resolveBridgePath('rex_setup_bridge.py')
    const missingPython = join('/fake/resources', 'python', 'python.exe')
    mockExistsSync.mockImplementation((path) => path !== missingScript && path !== missingPython)
    const log = vi.spyOn(console, 'log').mockImplementation(() => {})
    const error = vi.spyOn(console, 'error').mockImplementation(() => {})
    try {
      expect(validateBridges()).toEqual({
        missingScripts: ['rex_setup_bridge'],
        managedPythonMissing: true
      })
      expect(log).not.toHaveBeenCalled()
      expect(error).not.toHaveBeenCalled()
    } finally {
      log.mockRestore()
      error.mockRestore()
    }
  })

  it('does not require packaged Python while developing from source', () => {
    mockExistsSync.mockImplementation((path) => path.endsWith('.py'))
    expect(validateBridges()).toEqual({ missingScripts: [], managedPythonMissing: false })
    expect(mockExistsSync.mock.calls.every(([path]) => path.endsWith('.py'))).toBe(true)
  })

  it('dev mode: prefers the repository virtual environment', () => {
    const venvPython = join('/fake/app', '..', '.venv', 'Scripts', 'python.exe')
    mockExistsSync.mockImplementation((path) => path === venvPython)
    expect(resolvePythonCommand()).toBe(venvPython)
  })
})


describe('runtime path isolation', () => {
  beforeEach(() => {
    mockApp.isPackaged = false
    mockApp.getAppPath.mockReturnValue('/fake/app')
    mockApp.getPath.mockReturnValue('/fake/user-data')
  })

  afterEach(() => vi.unstubAllEnvs())

  it('uses the repository root for development bridges', () => {
    expect(resolveRuntimeRoot()).toBe(join('/fake/app', '..'))
    const options = bridgeSpawnOptions()
    expect(options.cwd).toBe(join('/fake/app', '..'))
    expect(options.env.ASKREX_CONFIG_PATH).toBe(
      join('/fake/app', '..', 'config', 'rex_config.json')
    )
    expect(options.env.ASKREX_PROFILES_DIR).toBe(join('/fake/app', '..', 'profiles'))
  })

  it('uses Electron userData for packaged writable state', () => {
    mockApp.isPackaged = true
    expect(resolveRuntimeRoot()).toBe('/fake/user-data')
    const options = bridgeSpawnOptions()
    expect(options.cwd).toBe('/fake/user-data')
    expect(options.env.REX_DATA_DIR).toBe(join('/fake/user-data', 'data'))
    expect(options.env.ASKREX_HOUSEHOLD_DATA_DIR).toBe(
      join('/fake/user-data', 'data', 'household')
    )
    expect(options.env.ASKREX_USERS_DATA_DIR).toBe(join('/fake/user-data', 'data', 'users'))
    expect(options.env.ASKREX_MEMORY_DIR).toBe(join('/fake/user-data', 'Memory'))
  })

  it('limits the packaged bridge environment to supported inputs', () => {
    mockApp.isPackaged = true
    vi.stubEnv('UNRELATED_SERVICE_TOKEN', 'synthetic-only')
    vi.stubEnv('ASKREX_UNREVIEWED_TEST_FLAG', 'synthetic-only')
    vi.stubEnv('LOCALAPPDATA', 'C:\\synthetic-profile')
    vi.stubEnv('HOME', '/synthetic-profile')
    vi.stubEnv('ASKREX_RUNTIME_DIR', 'C:\\synthetic-parent-runtime')
    const { env } = bridgeSpawnOptions()
    expect(env.UNRELATED_SERVICE_TOKEN).toBeUndefined()
    expect(env.ASKREX_UNREVIEWED_TEST_FLAG).toBeUndefined()
    if (process.platform === 'win32') {
      expect(env.LOCALAPPDATA).toBe('C:\\synthetic-profile')
    } else {
      expect(env.HOME).toBe('/synthetic-profile')
    }
    expect(env.ASKREX_RUNTIME_DIR).toBe('/fake/user-data')
  })

  it.runIf(process.platform === 'win32')('discards conflicting runtime roots regardless of casing', () => {
    mockApp.isPackaged = true
    vi.stubEnv('AskRex_Runtime_Dir', 'C:\\synthetic-parent-runtime')
    const { env } = bridgeSpawnOptions()
    expect(Object.entries(env).filter(([key]) => key.toUpperCase() === 'ASKREX_RUNTIME_DIR'))
      .toEqual([['ASKREX_RUNTIME_DIR', '/fake/user-data']])
  })

  it('retains executable lookup while stripping ambient dependency overrides', () => {
    mockApp.isPackaged = true
    vi.stubEnv('PATH', '/synthetic-bin')
    vi.stubEnv('IMAGEIO_FFMPEG_EXE', '/synthetic-override')
    vi.stubEnv('HTTPS_PROXY', 'http://synthetic-proxy.invalid')
    const { env } = bridgeSpawnOptions()
    expect(env.PATH).toBe('/synthetic-bin')
    expect(env.IMAGEIO_FFMPEG_EXE).toBeUndefined()
    expect(env.HTTPS_PROXY).toBeUndefined()
  })

  it('allows only the designated chat child to receive the isolated smoke marker', () => {
    mockApp.isPackaged = true
    vi.stubEnv('ASKREX_ARTIFACT_SMOKE', '1')
    vi.stubEnv('ASKREX_ARTIFACT_SMOKE_RUNTIME_ROOT', undefined)
    vi.stubEnv('ASKREX_ARTIFACT_SMOKE_OUTPUT', '/synthetic-smoke/output')
    expect(bridgeSpawnOptions('artifact-smoke-chat').env.ASKREX_ARTIFACT_SMOKE).toBeUndefined()

    vi.stubEnv('ASKREX_ARTIFACT_SMOKE_RUNTIME_ROOT', '/fake/user-data')
    expect(bridgeSpawnOptions().env.ASKREX_ARTIFACT_SMOKE).toBeUndefined()
    const { env } = bridgeSpawnOptions('artifact-smoke-chat')
    expect(env.ASKREX_ARTIFACT_SMOKE).toBe('1')
    expect(env.ASKREX_ARTIFACT_SMOKE_RUNTIME_ROOT).toBeUndefined()
    expect(env.ASKREX_ARTIFACT_SMOKE_OUTPUT).toBeUndefined()
  })

  it('isolates packaged children from machine Python packages', () => {
    const previousPath = process.env.PYTHONPATH
    const previousHome = process.env.PYTHONHOME
    const previousNoUserSite = process.env.PYTHONNOUSERSITE
    process.env.PYTHONPATH = 'C:\\unsafe\\pythonpath'
    process.env.PYTHONHOME = 'C:\\unsafe\\pythonhome'
    delete process.env.PYTHONNOUSERSITE
    mockApp.isPackaged = true
    try {
      const options = bridgeSpawnOptions()
      expect(options.env.PYTHONPATH).toBeUndefined()
      expect(options.env.PYTHONHOME).toBeUndefined()
      expect(options.env.PYTHONNOUSERSITE).toBe('1')
    } finally {
      if (previousPath === undefined) delete process.env.PYTHONPATH
      else process.env.PYTHONPATH = previousPath
      if (previousHome === undefined) delete process.env.PYTHONHOME
      else process.env.PYTHONHOME = previousHome
      if (previousNoUserSite === undefined) delete process.env.PYTHONNOUSERSITE
      else process.env.PYTHONNOUSERSITE = previousNoUserSite
    }
  })

  it('actively strips the plaintext credential fallback from packaged children', () => {
    const previous = process.env.REX_ALLOW_PLAINTEXT_CREDENTIAL_FALLBACK
    const previousPythonPath = process.env.PYTHONPATH
    const previousPythonHome = process.env.PYTHONHOME
    process.env.REX_ALLOW_PLAINTEXT_CREDENTIAL_FALLBACK = '1'
    process.env.PYTHONPATH = '/operator/modules'
    process.env.PYTHONHOME = '/operator/python'
    mockApp.isPackaged = true
    try {
      const options = bridgeSpawnOptions()
      expect(options.env.REX_ALLOW_PLAINTEXT_CREDENTIAL_FALLBACK).toBeUndefined()
      expect(options.env.PYTHONPATH).toBeUndefined()
      expect(options.env.PYTHONHOME).toBeUndefined()
      expect(options.env.PYTHONNOUSERSITE).toBe('1')
      expect(options.env.ASKREX_PACKAGED).toBe('1')
    } finally {
      if (previous === undefined) delete process.env.REX_ALLOW_PLAINTEXT_CREDENTIAL_FALLBACK
      else process.env.REX_ALLOW_PLAINTEXT_CREDENTIAL_FALLBACK = previous
      if (previousPythonPath === undefined) delete process.env.PYTHONPATH
      else process.env.PYTHONPATH = previousPythonPath
      if (previousPythonHome === undefined) delete process.env.PYTHONHOME
      else process.env.PYTHONHOME = previousPythonHome
    }
  })

  it('preserves an explicit legacy operator flag only for development children', () => {
    const previous = process.env.REX_ALLOW_PLAINTEXT_CREDENTIAL_FALLBACK
    process.env.REX_ALLOW_PLAINTEXT_CREDENTIAL_FALLBACK = 'true'
    try {
      const options = bridgeSpawnOptions()
      expect(options.env.REX_ALLOW_PLAINTEXT_CREDENTIAL_FALLBACK).toBe('true')
      expect(options.env.ASKREX_PACKAGED).toBe('0')
    } finally {
      if (previous === undefined) delete process.env.REX_ALLOW_PLAINTEXT_CREDENTIAL_FALLBACK
      else process.env.REX_ALLOW_PLAINTEXT_CREDENTIAL_FALLBACK = previous
    }
  })
})
