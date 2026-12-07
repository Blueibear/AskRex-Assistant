import { afterEach, beforeEach, expect, it, vi } from 'vitest'

const { exposeInMainWorld, invoke } = vi.hoisted(() => ({
  exposeInMainWorld: vi.fn(),
  invoke: vi.fn()
}))

vi.mock('electron', () => ({
  contextBridge: { exposeInMainWorld },
  ipcRenderer: { invoke, on: vi.fn(), removeListener: vi.fn(), send: vi.fn() }
}))

const proc = process as unknown as { contextIsolated?: boolean }
let original: boolean | undefined

beforeEach(() => {
  vi.resetModules()
  exposeInMainWorld.mockReset()
  invoke.mockReset()
  original = proc.contextIsolated
})

afterEach(() => {
  proc.contextIsolated = original
  vi.restoreAllMocks()
})

it('exposes only the typed Rex API, never a generic IPC or process object', async () => {
  proc.contextIsolated = true
  await import('../src/preload/index')
  expect(exposeInMainWorld).toHaveBeenCalledTimes(1)
  const [name, api] = exposeInMainWorld.mock.calls[0] as [string, Record<string, unknown>]
  expect(name).toBe('rex')
  expect(api).not.toHaveProperty('ipcRenderer')
  expect(api).not.toHaveProperty('process')
  expect(api).not.toHaveProperty('invoke')
  for (const value of Object.values(api)) expect(typeof value).toBe('function')
})

it('exposes nothing without context isolation', async () => {
  proc.contextIsolated = false
  const error = vi.spyOn(console, 'error').mockImplementation(() => undefined)
  await import('../src/preload/index')
  expect(exposeInMainWorld).not.toHaveBeenCalled()
  expect(error).toHaveBeenCalledWith(expect.stringContaining('context isolation'))
})
