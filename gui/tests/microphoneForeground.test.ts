import { EventEmitter } from 'node:events'
import { PassThrough } from 'node:stream'
import type { BrowserWindow } from 'electron'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { registerMicrophoneForegroundHandlers } from '../src/main/handlers/microphoneForeground'

const { handlers, spawn } = vi.hoisted(() => ({
  handlers: new Map<string, (...args: unknown[]) => unknown>(),
  spawn: vi.fn()
}))

vi.mock('electron', () => ({
  ipcMain: { handle: (name: string, handler: never) => handlers.set(name, handler) }
}))
vi.mock('child_process', () => ({ spawn }))
vi.mock('../src/main/window', () => ({
  isTrustedRendererUrl: (url: string) => url === 'file:///app/index.html'
}))
vi.mock('../src/main/bridgeResolver', () => ({
  bridgeSpawnOptions: () => ({}),
  resolveBridgePath: (name: string) => name,
  resolvePythonCommand: () => 'python'
}))

function fixture() {
  const frame = { url: 'file:///app/index.html' }
  const contents = Object.assign(new EventEmitter(), { mainFrame: frame, isDestroyed: () => false })
  const window = Object.assign(new EventEmitter(), {
    webContents: contents, isDestroyed: () => false, isFocused: vi.fn(() => true)
  })
  registerMicrophoneForegroundHandlers(window as unknown as BrowserWindow)
  const event = { sender: contents, senderFrame: frame }
  const begin = (sender = event) => handlers.get('rex:beginMicrophoneCapture')!(sender)
  const end = (id: unknown, sender = event) => handlers.get('rex:endMicrophoneCapture')!(sender, id)
  return { contents, window, event, begin, end }
}

function bridge() {
  const child = Object.assign(new EventEmitter(), {
    stdin: Object.assign(new EventEmitter(), { end: vi.fn() }),
    stdout: new PassThrough(), exitCode: null, kill: vi.fn()
  })
  spawn.mockReturnValueOnce(child)
  return child
}

beforeEach(() => {
  handlers.clear()
  spawn.mockReset()
  vi.stubEnv('ASKREX_TRACK_FOREGROUND', '1')
})
afterEach(() => vi.unstubAllEnvs())

it('starts no bridge when tracking is off and denies a non-main or unfocused frame', async () => {
  const { begin, event, window } = fixture()
  vi.stubEnv('ASKREX_TRACK_FOREGROUND', '0')
  await expect(begin()).resolves.toEqual({ ok: true })
  await expect(begin({ ...event, senderFrame: { ...event.senderFrame } })).resolves.toEqual({ ok: false })
  window.isFocused.mockReturnValue(false)
  await expect(begin()).resolves.toEqual({ ok: false })
  expect(spawn).not.toHaveBeenCalled()
})

it('waits for the exact lease and retires it on document or renderer exit', async () => {
  const { contents, event, begin, end } = fixture()
  const retired = bridge()
  const first = begin()
  await expect(begin()).resolves.toEqual({ ok: false })
  contents.emit('did-start-navigation', { isMainFrame: true, isSameDocument: false })
  await expect(first).resolves.toEqual({ ok: false })
  expect(retired.kill).toHaveBeenCalledOnce()

  const live = bridge()
  const pending = begin()
  live.stdout.write('ready\n')
  const result = await pending as { ok: boolean; id: string }
  expect(result).toEqual({ ok: true, id: expect.any(String) })
  end(result.id, { ...event, senderFrame: { ...event.senderFrame } })
  end('another-capture')
  contents.emit('did-start-navigation', { isMainFrame: true, isSameDocument: true })
  expect(live.stdin.end).not.toHaveBeenCalled()
  contents.emit('render-process-gone')
  expect(live.stdin.end).toHaveBeenCalledOnce()
  expect(live.stdin.end).toHaveBeenCalledWith('1')
  expect(live.kill).not.toHaveBeenCalled()

  const next = bridge()
  const third = begin()
  next.stdout.write('ready\n')
  const active = await third as { ok: boolean; id: string }
  end(result.id)
  expect(next.stdin.end).not.toHaveBeenCalled()
  end(active.id)
  expect(next.stdin.end).toHaveBeenCalledOnce()
  expect(next.stdin.end).toHaveBeenCalledWith('1')
})

it('recovers only the exact failed observer after the capture ends', async () => {
  const { begin, event, end } = fixture()
  const child = bridge()
  const pending = begin()
  child.stdout.write('ready\n')
  const capture = await pending as { id: string }
  child.emit('exit', 1)
  end(capture.id, { ...event, senderFrame: { ...event.senderFrame } })
  end('another-capture')
  expect(spawn).toHaveBeenCalledOnce()
  await expect(begin()).resolves.toEqual({ ok: false })
  bridge()
  end(capture.id)
  expect(spawn).toHaveBeenLastCalledWith('python', ['rex_microphone_foreground_bridge.py', '--confirm', capture.id], expect.anything())
  end(capture.id)
  expect(spawn).toHaveBeenCalledTimes(2)
})

it('preserves a marker when the capture becomes uncertain at navigation', async () => {
  const { begin, contents, end } = fixture()
  const child = bridge()
  const pending = begin()
  child.stdout.write('ready\n')
  const capture = await pending as { id: string }
  contents.emit('did-start-navigation', { isMainFrame: true, isSameDocument: false })
  child.emit('exit', 0)
  end(capture.id)
  expect(child.stdin.end).toHaveBeenCalledExactlyOnceWith(undefined)
  expect(spawn).toHaveBeenCalledOnce()
})
