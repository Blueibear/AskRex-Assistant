import { readFileSync } from 'fs'
import { join } from 'path'
import { EventEmitter } from 'node:events'
import type { BrowserWindow } from 'electron'
import { beforeEach, describe, expect, it, vi } from 'vitest'

const { handlers, spawn, showMessageBox } = vi.hoisted(() => ({
  handlers: new Map<string, (...args: unknown[]) => unknown>(),
  spawn: vi.fn(),
  showMessageBox: vi.fn()
}))

vi.mock('electron', () => ({
  ipcMain: { handle: (name: string, handler: (...args: unknown[]) => unknown) => handlers.set(name, handler) },
  dialog: { showMessageBox }
}))
vi.mock('child_process', () => ({ spawn }))
vi.mock('../src/main/bridgeResolver', () => ({
  resolveBridgePath: () => 'rex_memories_bridge.py',
  resolvePythonCommand: () => 'python',
  bridgeSpawnOptions: () => ({})
}))
vi.mock('../src/main/window', () => ({
  isTrustedRendererUrl: (url: string) => url === 'file:///app/index.html'
}))

import { registerMemoriesHandlers } from '../src/main/handlers/memories'

describe('guarded procedural memory UI', () => {
  it('keeps procedures separate from ordinary memory creation and exposes audit controls', () => {
    const root = join(__dirname, '..')
    const page = readFileSync(join(root, 'src/pages/MemoriesPage.tsx'), 'utf8')
    const modal = readFileSync(join(root, 'src/components/memory/ProceduresModal.tsx'), 'utf8')
    const types = readFileSync(join(root, 'src/types/ipc.ts'), 'utf8')
    const preload = readFileSync(join(root, 'src/preload/index.ts'), 'utf8')

    expect(page).toContain('Learned Procedures')
    expect(page).toContain('+ Add Memory')
    expect(modal).not.toContain('Add Procedure')
    expect(modal).toContain('verified action')
    expect(modal).toContain('Stored permissions are requirements, not grants')
    for (const label of ['Approve', 'Disable', 'Revoke', 'Delete', 'Provenance and audit']) {
      expect(modal).toContain(label)
    }
    for (const method of [
      'getProcedures',
      'approveProcedure',
      'disableProcedure',
      'revokeProcedure',
      'deleteProcedure'
    ]) {
      expect(types).toContain(method)
      expect(preload).toContain(method)
    }
  })

})

const id = `proc_${'a'.repeat(24)}`
const revision = 'b'.repeat(64)
const procedure = { id, ownerId: 'alice', status: 'pending_approval', name: 'Check the kitchen' }
const pending = { ok: true, revision, procedure, steps: ['home_assistant.call_service'] }
const frame = { url: 'file:///app/index.html' }
const sender = Object.assign(new EventEmitter(), { mainFrame: frame, isDestroyed: () => false })
const window = Object.assign(new EventEmitter(), {
  webContents: sender, isDestroyed: () => false, isVisible: () => true
}) as unknown as BrowserWindow
const event = { sender, senderFrame: frame }
const invoke = (source: unknown = event) => handlers.get('rex:approveProcedure')!(source, id)

beforeEach(() => {
  spawn.mockReset()
  showMessageBox.mockReset()
  handlers.clear()
  sender.removeAllListeners()
  window.removeAllListeners()
  registerMemoriesHandlers({ userId: 'alice', sessionId: 'visit', authentication: 'local-os-session' }, window)
})

function reply(body: unknown, raw = false) {
  const child = new EventEmitter()
  const stdout = new EventEmitter()
  const write = vi.fn()
  spawn.mockReturnValueOnce(Object.assign(child, {
    stdout, stderr: new EventEmitter(), stdin: { write, end: () => {
      stdout.emit('data', Buffer.from(raw ? String(body) : JSON.stringify(body)))
      child.emit('close', 0)
    } }
  }))
  return write
}

it('does not disclose malformed private memory output in errors', async () => {
  reply('invalid private memory canary', true)
  await expect(handlers.get('rex:getMemories')!(event)).rejects.toThrow(
    /^Failed to parse memories bridge response\.$/
  )
})

it('shows the saved steps and forwards only the exact confirmed revision for the owner', async () => {
  const preview = reply(pending)
  const approved = { ...procedure, status: 'active' }
  const approval = reply({ ok: true, procedure: approved })
  showMessageBox.mockResolvedValueOnce({ response: 1 })

  await expect(invoke()).resolves.toEqual(approved)
  expect(JSON.parse(preview.mock.calls[0][0])).toMatchObject({ command: 'procedures-review', id, user: 'alice' })
  expect(showMessageBox).toHaveBeenCalledWith(window, expect.objectContaining({
    message: procedure.name, detail: expect.stringContaining(pending.steps[0]), defaultId: 0, cancelId: 0
  }))
  expect(JSON.parse(approval.mock.calls[0][0])).toEqual({
    command: 'procedures-approve', id, expected_revision: revision, confirmed: true,
    user: 'alice', session_id: 'visit', data_scope: 'private'
  })
})

it('rejects an untrusted frame and a review belonging to another owner', async () => {
  await expect(invoke({ ...event, senderFrame: {} })).rejects.toThrow(/current desktop/)
  expect(spawn).not.toHaveBeenCalled()
  reply({ ...pending, procedure: { ...procedure, ownerId: 'bob' } })
  await expect(invoke()).rejects.toThrow(/Could not confirm/)
  expect(showMessageBox).not.toHaveBeenCalled()
})

it('shows the exact verified light command and rejects a malformed preview', async () => {
  reply({ ...pending, reviewedLight: 'Turn on light.kitchen\nApprove something else' })
  await expect(invoke()).rejects.toThrow(/Could not confirm/)
  expect(showMessageBox).not.toHaveBeenCalled()

  reply({ ...pending, reviewedLight: 'Turn off light.kitchen' })
  showMessageBox.mockResolvedValueOnce({ response: 0 })
  await expect(invoke()).rejects.toThrow(/approval cancelled/)
  expect(showMessageBox).toHaveBeenCalledWith(window, expect.objectContaining({
    detail: expect.stringMatching(/^Turn off light\.kitchen\n\n/),
    defaultId: 0
  }))
  expect(spawn).toHaveBeenCalledTimes(2)
})

it('withholds approval when the window retires and returns during the native dialog', async () => {
  reply(pending)
  showMessageBox.mockImplementationOnce((_window, options) => {
    window.emit('hide')
    expect(options.signal.aborted).toBe(true)
    window.emit('show')
    return Promise.resolve({ response: 1 })
  })
  await expect(invoke()).rejects.toThrow(/approval cancelled/)
  expect(spawn).toHaveBeenCalledTimes(1)
})
