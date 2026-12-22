import { afterEach, beforeEach, expect, it, vi } from 'vitest'

const { exposeInMainWorld, invoke, on, removeListener } = vi.hoisted(() => ({
  exposeInMainWorld: vi.fn(),
  invoke: vi.fn(),
  on: vi.fn(),
  removeListener: vi.fn()
}))

vi.mock('electron', () => ({
  contextBridge: { exposeInMainWorld },
  ipcRenderer: { invoke, on, removeListener, send: vi.fn() }
}))

const proc = process as unknown as { contextIsolated?: boolean }
let original: boolean | undefined

beforeEach(() => {
  vi.resetModules()
  exposeInMainWorld.mockReset()
  invoke.mockReset()
  on.mockReset()
  removeListener.mockReset()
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

it('forwards only the Voice settings signal and removes its exact listener', async () => {
  proc.contextIsolated = true
  await import('../src/preload/index')
  const [, api] = exposeInMainWorld.mock.calls[0] as [string, Pick<
    import('../src/types/ipc').RexAPI, 'onOpenVoiceSettings'
  >]
  const callback = vi.fn()
  const unsubscribe = api.onOpenVoiceSettings(callback)
  expect(on).toHaveBeenCalledExactlyOnceWith('rex:openVoiceSettings', expect.any(Function))
  const [, listener] = on.mock.calls[0]
  listener({ sender: 'synthetic IPC event' }, '/ignored')
  expect(callback).toHaveBeenCalledExactlyOnceWith()
  unsubscribe()
  expect(removeListener).toHaveBeenCalledExactlyOnceWith('rex:openVoiceSettings', listener)
  expect(invoke).not.toHaveBeenCalled()
})
