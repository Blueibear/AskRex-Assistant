import { EventEmitter } from 'events'
import { expect, it, vi } from 'vitest'

const { handlers, log, send, spawn } = vi.hoisted(() => ({
  handlers: new Map<string, (...args: unknown[]) => unknown>(),
  log: vi.fn(),
  send: vi.fn(),
  spawn: vi.fn()
}))

vi.mock('electron', () => ({
  app: { isPackaged: false },
  BrowserWindow: { getAllWindows: () => [{ webContents: { isDestroyed: () => false, send } }] },
  ipcMain: { handle: (key: string, fn: (...args: unknown[]) => unknown) => handlers.set(key, fn) }
}))
vi.mock('child_process', () => ({ spawn }))
vi.mock('../src/main/handlers/logs', () => ({ appendElectronLog: log }))
vi.mock('../src/main/bridgeResolver', () => ({
  resolvePythonCommand: () => 'python',
  resolveBridgePath: (name: string) => name,
  bridgeSpawnOptions: () => ({ cwd: '/runtime' })
}))

import { registerVoiceHandlers } from '../src/main/handlers/voice'

it('shows voice turns in the UI without copying their text into Electron logs', async () => {
  const stdout = new EventEmitter()
  const child = Object.assign(new EventEmitter(), {
    pid: 123,
    stdout,
    stderr: new EventEmitter(),
    stdin: { write: vi.fn(), end: vi.fn() }
  })
  spawn.mockReturnValue(child)
  registerVoiceHandlers({ userId: 'test', sessionId: 'test', authentication: 'local-os-session' })
  const ready = handlers.get('rex:startVoice')!(null)
  stdout.emit('data', Buffer.from('{"type":"ready"}\n'))
  await expect(ready).resolves.toEqual({ ok: true })
  try {
    for (const role of ['user', 'rex']) {
      const turn = { role, text: 'private voice sample ' + role, timestamp: 12345 }
      stdout.emit('data', Buffer.from(JSON.stringify({ type: 'transcript', ...turn }) + '\n'))
      expect(send).toHaveBeenCalledWith('rex:voiceTranscript', turn)
      expect(JSON.stringify(log.mock.calls)).not.toContain(turn.text)
      expect(log).toHaveBeenCalledWith('INFO', 'GUI voice bridge transcript event', {
        event: 'voice_bridge_transcript', role, text_chars: turn.text.length, pid: 123
      })
    }
    const invalid = { type: 'transcript', role: 'private-role', timestamp: 'private-time' }
    stdout.emit('data', Buffer.from(JSON.stringify(invalid) + '\n'))
    expect(JSON.stringify(log.mock.calls)).not.toContain('private-')
  } finally {
    await handlers.get('rex:stopVoice')!()
  }
})
