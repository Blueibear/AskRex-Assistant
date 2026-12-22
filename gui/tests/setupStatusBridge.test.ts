import { EventEmitter } from 'node:events'
import { PassThrough } from 'node:stream'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const { handlers, spawn } = vi.hoisted(() => ({
  handlers: new Map<string, (...args: unknown[]) => unknown>(),
  spawn: vi.fn()
}))

vi.mock('electron', () => ({
  ipcMain: { handle: (name: string, handler: (...args: unknown[]) => unknown) => handlers.set(name, handler) }
}))
vi.mock('child_process', () => ({ spawn }))
vi.mock('../src/main/bridgeResolver', () => ({
  resolvePythonCommand: () => 'python',
  resolveBridgePath: (name: string) => name,
  bridgeSpawnOptions: () => ({})
}))

import { readSetupStatus, registerSetupHandlers } from '../src/main/handlers/setup'

function setupChild() {
  const child = Object.assign(new EventEmitter(), {
    stdout: new PassThrough(),
    stderr: new PassThrough(),
    stdin: new PassThrough(),
    kill: vi.fn()
  })
  spawn.mockReturnValueOnce(child)
  return child
}

beforeEach(() => {
  vi.useFakeTimers()
  handlers.clear()
  spawn.mockReset()
})

afterEach(() => vi.useRealTimers())

describe('setup status bridge', () => {
  it('stops waiting at the status deadline even when a terminated child never closes', async () => {
    const child = setupChild()
    const result = readSetupStatus()
    const check = expect(result).rejects.toThrow(
      'AskRex could not check setup in time. Close and reopen AskRex to try again.'
    )
    await vi.advanceTimersByTimeAsync(19_999)
    expect(child.kill).not.toHaveBeenCalled()
    await vi.advanceTimersByTimeAsync(1)
    expect(child.kill).toHaveBeenCalledOnce()
    await check
    child.emit('close', 0)
    expect(child.kill).toHaveBeenCalledOnce()
  })

  it('clears the deadline after a successful read', async () => {
    const child = setupChild()
    const result = readSetupStatus()
    child.stdout.write('{"needs_setup":false,"background_voice_enabled":true}')
    child.emit('close', 0)
    await expect(result).resolves.toEqual({ needs_setup: false, background_voice_enabled: true })
    await vi.advanceTimersByTimeAsync(20_000)
    expect(child.kill).not.toHaveBeenCalled()
  })

  it('reports a broken input pipe without an uncaught error or stale startup consent', async () => {
    const child = setupChild()
    const result = readSetupStatus()
    child.stdin.emit('error', new Error('private diagnostic'))
    child.stdout.emit('data', '{"needs_setup":false,"background_voice_enabled":true}')
    child.emit('close', 0)
    await expect(result).rejects.toThrow('Setup service is unavailable.')
  })

  it('stops a status child that streams more than a setup response can contain', async () => {
    const child = setupChild()
    const result = readSetupStatus()
    child.stdout.write(' '.repeat(5000))
    await expect(result).rejects.toThrow('Setup service returned an invalid response.')
    expect(child.kill).toHaveBeenCalledWith('SIGKILL')
  })

  it.each([
    ['null', 0, 'Setup service returned an invalid response.'],
    ['{"ok":false,"needs_setup":false,"error":"Setup could not read settings."}', 0, 'Setup could not read settings.'],
    ['{"needs_setup":false,"background_voice_enabled":true}', 1, 'Setup service is unavailable.']
  ])('rejects unusable status %s with exit code %s', async (body, code, message) => {
    const child = setupChild()
    const result = readSetupStatus()
    child.stdout.write(body)
    child.emit('close', code)
    await expect(result).rejects.toThrow(message)
  })

  it('lets a speaker test finish after the short status deadline', async () => {
    const child = setupChild()
    registerSetupHandlers()
    const result = handlers.get('rex:testSetupAudioDevice')!(undefined, 'speaker', 0)
    await vi.advanceTimersByTimeAsync(20_000)
    expect(child.kill).not.toHaveBeenCalled()
    child.stdout.write('{"ok":true}')
    child.emit('close', 0)
    await expect(result).resolves.toEqual({ ok: true })
  })
})
