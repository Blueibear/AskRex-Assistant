import { EventEmitter } from 'node:events'
import type { BrowserWindow } from 'electron'
import { beforeEach, expect, it, vi } from 'vitest'
import { registerContextPolicyHandlers } from '../src/main/handlers/contextPolicy'

const { handlers, spawn } = vi.hoisted(() => ({
  handlers: new Map<string, (...args: unknown[]) => Promise<unknown>>(),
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

function windowFixture() {
  const frame = { url: 'file:///app/index.html' }
  const contents = Object.assign(new EventEmitter(), { mainFrame: frame, isDestroyed: () => false })
  const window = Object.assign(new EventEmitter(), {
    webContents: contents, isDestroyed: () => false, isFocused: vi.fn(() => true)
  })
  registerContextPolicyHandlers(window as unknown as BrowserWindow, {
    userId: 'alice', sessionId: 'desktop-session', authentication: 'local-os-session',
    selectionEpoch: 'current-selection'
  })
  const write = handlers.get('rex:updateContextPrivacy')!
  return { contents, frame, window, write }
}

beforeEach(() => {
  handlers.clear()
  spawn.mockReset()
})

it.each([
  ['set_dreaming_consent', { enabled: true }],
  ['set_commute_destination_consent', {
    source_id: `location:commute_destination:weather:fixture:${'1'.repeat(64)}`, enabled: true
  }]
])('requires the focused trusted main frame before calling %s', async (command, payload) => {
  const { contents, frame, window, write } = windowFixture()
  const update = (senderFrame: typeof frame) =>
    write({ sender: contents, senderFrame }, command, payload)
  await expect(update({ ...frame })).resolves.toMatchObject({ ok: false })
  window.isFocused.mockReturnValue(false)
  await expect(update(frame)).resolves.toMatchObject({ ok: false })
  window.isFocused.mockReturnValue(true)
  frame.url = 'file:///other/index.html'
  await expect(update(frame)).resolves.toMatchObject({ ok: false })
  expect(spawn).not.toHaveBeenCalled()
})

it('binds consent to the authenticated owner and retires delivery on navigation', async () => {
  const { contents, frame, write } = windowFixture()
  const child = Object.assign(new EventEmitter(), {
    stdout: new EventEmitter(), stdin: { write: vi.fn(), end: vi.fn() }
  })
  spawn.mockReturnValue(child)
  const pending = write({ sender: contents, senderFrame: frame }, 'set_dreaming_consent', {
    command: 'get_state', user: 'bob', data_scope: 'shared_household', enabled: true,
    selection_epoch: 'renderer-selected'
  })
  expect(JSON.parse(child.stdin.write.mock.calls[0][0])).toMatchObject({
    command: 'set_dreaming_consent', user: 'alice', data_scope: 'private', enabled: true,
    selection_epoch: 'current-selection'
  })
  contents.emit('did-start-navigation', { isMainFrame: true })
  child.stdout.emit('data', Buffer.from('{"ok":true,"dreaming_consent":true}'))
  child.emit('close', 0)
  await expect(pending).resolves.toMatchObject({ ok: false })
})

it('delivers a memory review only to the focused visit that requested it', async () => {
  const { contents, frame, window, write } = windowFixture()
  const review = handlers.get('rex:reviewDreamingConflicts')!
  const current = { sender: contents, senderFrame: frame }
  await expect(write(current, 'review_dreaming_conflicts', {})).resolves.toMatchObject({ ok: false })
  await expect(review({ ...current, senderFrame: { ...frame } })).resolves.toMatchObject({ ok: false })
  window.isFocused.mockReturnValue(false)
  await expect(review(current)).resolves.toMatchObject({ ok: false })
  expect(spawn).not.toHaveBeenCalled()
  window.isFocused.mockReturnValue(true)
  const child = Object.assign(new EventEmitter(), {
    stdout: new EventEmitter(), stdin: { write: vi.fn(), end: vi.fn() }
  })
  spawn.mockReturnValue(child)
  const result = { ok: true, dreaming_review: { status: 'ready', conflicts: [], complete: true } }
  const finish = (): void => {
    child.stdout.emit('data', Buffer.from(JSON.stringify(result)))
    child.emit('close', 0)
  }
  const retired = review(current, { user: 'bob' })
  expect(JSON.parse(child.stdin.write.mock.calls[0][0])).toMatchObject({
    command: 'review_dreaming_conflicts', user: 'alice', data_scope: 'private',
    selection_epoch: 'current-selection'
  })
  window.emit('blur')
  finish()
  await expect(retired).resolves.toMatchObject({ ok: false })
  const active = review(current)
  finish()
  await expect(active).resolves.toEqual(result)
})
