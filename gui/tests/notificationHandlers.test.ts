import { EventEmitter } from 'node:events'
import type { BrowserWindow } from 'electron'
import { beforeEach, expect, it, vi } from 'vitest'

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
vi.mock('../src/main/window', () => ({
  isTrustedRendererUrl: (url: string) => url.split('#')[0] === 'file:///app/index.html'
}))

import { parseNotification, registerNotificationHandlers } from '../src/main/handlers/notifications'

const frame = { url: 'file:///app/index.html#/notifications' }
const sender = Object.assign(new EventEmitter(), { mainFrame: frame, isDestroyed: () => false })
const event = { sender, senderFrame: frame }
const window = Object.assign(new EventEmitter(), {
  webContents: sender, isDestroyed: () => false
}) as unknown as BrowserWindow
const invoke = (name: string, source: unknown, ...args: unknown[]) => handlers.get(name)!(source, ...args)

const stored = {
  id: 'n-1', title: 'Synthetic title', body: 'Synthetic body', source: 'system',
  priority: 'high', channel: 'inbox', digest_eligible: false, quiet_hours_exempt: false,
  created_at: '2026-12-02T04:00:00Z'
}

function reply(body: unknown, {
  raw,
  code = 0,
  beforeClose
}: { raw?: string; code?: number; beforeClose?: () => void } = {}) {
  const child = new EventEmitter()
  const stdout = new EventEmitter()
  const stderr = new EventEmitter()
  const write = vi.fn()
  spawn.mockReturnValueOnce({
    on: child.on.bind(child),
    stdout,
    stderr,
    kill: vi.fn(),
    stdin: {
      write,
      end: () => {
        stderr.emit('data', Buffer.from('diagnostic only'))
        stdout.emit('data', Buffer.from(raw ?? JSON.stringify(body)))
        beforeClose?.()
        child.emit('close', code)
      }
    }
  })
  return write
}

beforeEach(() => {
  spawn.mockReset()
  handlers.clear()
  sender.removeAllListeners()
  frame.url = 'file:///app/index.html#/notifications'
  registerNotificationHandlers(window, { userId: 'alice', sessionId: 'visit-1', authentication: 'local-os-session' })
})

it('registers no sample inbox or renderer-supplied injection channel', () => {
  expect([...handlers.keys()].sort()).toEqual([
    'rex:dismissNotification',
    'rex:getNotifications',
    'rex:getUnreadNotificationCount',
    'rex:markNotificationRead',
    'rex:markNotificationsRead'
  ])
})

it('marks a bounded set in one bridge process and returns only confirmed reads', async () => {
  const readBack = { ...stored, read_at: '2026-12-02T04:01:00Z' }
  const write = reply({ ok: true, notifications: [readBack], unconfirmed: 1 })
  await expect(invoke('rex:markNotificationsRead', event, ['n-1', 'foreign-1'])).resolves.toEqual([readBack])
  expect(spawn).toHaveBeenCalledTimes(1)
  expect(JSON.parse(write.mock.calls[0][0])).toEqual({
    command: 'mark_read_many', ids: ['n-1', 'foreign-1'], user: 'alice', session_id: 'visit-1', data_scope: 'private'
  })
  reply({ ok: true, notifications: [{ ...readBack, id: 'not-requested' }] })
  await expect(invoke('rex:markNotificationsRead', event, ['n-1'])).rejects.toThrow()
  for (const bad of [[], ['n-1', 'n-1'], [7], 'n-1', Array.from({ length: 201 }, (_, i) => `n-${i}`)]) {
    await expect(invoke('rex:markNotificationsRead', event, bad)).rejects.toThrow('Choose up to 200')
  }
  expect(spawn).toHaveBeenCalledTimes(2)
})

it('reads the canonical inbox for the authenticated session owner only', async () => {
  const write = reply({ ok: true, notifications: [stored], has_more: false })
  await expect(invoke('rex:getNotifications', event)).resolves.toEqual([stored])
  expect(spawn).toHaveBeenCalledWith('python', ['rex_notifications_bridge.py'], expect.anything())
  expect(JSON.parse(write.mock.calls[0][0])).toEqual({
    command: 'list', user: 'alice', session_id: 'visit-1', data_scope: 'private'
  })
})

it('returns an empty inbox only when the store confirms it is empty', async () => {
  reply({ ok: true, notifications: [], has_more: false })
  await expect(invoke('rex:getNotifications', event)).resolves.toEqual([])
})

it('rejects instead of showing an empty or invented list when the store fails', async () => {
  reply({ ok: false, code: 'unavailable', error: 'Notifications are unavailable.' })
  await expect(invoke('rex:getNotifications', event)).rejects.toThrow('Notifications are unavailable.')
  reply(null, { raw: 'Traceback: private path', code: 1 })
  await expect(invoke('rex:getNotifications', event)).rejects.toThrow('Notifications are unavailable.')
  reply({ ok: true, notifications: [{ ...stored, priority: 'urgent' }] })
  await expect(invoke('rex:getNotifications', event)).rejects.toThrow('Notifications are unavailable.')
})

it('refuses other senders, subframes and untrusted pages without starting the bridge', async () => {
  await expect(invoke('rex:getNotifications', { ...event, sender: {} })).rejects.toThrow(/current AskRex window/)
  await expect(invoke('rex:markNotificationRead', { ...event, senderFrame: {} }, 'n-1')).rejects.toThrow(/current AskRex window/)
  frame.url = 'https://untrusted.example/'
  await expect(invoke('rex:getUnreadNotificationCount', event)).rejects.toThrow(/current AskRex window/)
  expect(spawn).not.toHaveBeenCalled()
})

it('marks read and dismisses only through stored readback', async () => {
  const readBack = { ...stored, read_at: '2026-12-02T04:01:00Z' }
  const write = reply({ ok: true, notification: readBack })
  await expect(invoke('rex:markNotificationRead', event, 'n-1')).resolves.toEqual(readBack)
  expect(JSON.parse(write.mock.calls[0][0])).toEqual({
    command: 'mark_read', id: 'n-1', user: 'alice', session_id: 'visit-1', data_scope: 'private'
  })
  reply({ ok: true, notification: readBack })
  await expect(invoke('rex:dismissNotification', event, 'n-1')).resolves.toEqual(readBack)
})

it('does not report success without a matching read record', async () => {
  reply({ ok: true, notification: stored })
  await expect(invoke('rex:markNotificationRead', event, 'n-1')).rejects.toThrow()
  reply({ ok: true, notification: { ...stored, id: 'n-2', read_at: '2026-12-02T04:01:00Z' } })
  await expect(invoke('rex:markNotificationRead', event, 'n-1')).rejects.toThrow()
  reply({ ok: false, code: 'not_found', error: 'Notification not found.' })
  await expect(invoke('rex:dismissNotification', event, 'foreign-1')).rejects.toThrow('Notification not found.')
  await expect(invoke('rex:markNotificationRead', event, { id: 'n-1' })).rejects.toThrow('Notification not found.')
})

it('reports the stored unread count and rejects malformed counts', async () => {
  reply({ ok: true, count: 3 })
  await expect(invoke('rex:getUnreadNotificationCount', event)).resolves.toBe(3)
  reply({ ok: true, count: -1 })
  await expect(invoke('rex:getUnreadNotificationCount', event)).rejects.toThrow()
})

const readBack = { ...stored, read_at: '2026-12-02T04:01:00Z' }

it.each([
  { channel: 'rex:getNotifications', args: [], response: { ok: true, notifications: [stored] } },
  { channel: 'rex:getUnreadNotificationCount', args: [], response: { ok: true, count: 1 } },
  { channel: 'rex:markNotificationRead', args: ['n-1'], response: { ok: true, notification: readBack } },
  { channel: 'rex:dismissNotification', args: ['n-1'], response: { ok: true, notification: readBack } },
  { channel: 'rex:markNotificationsRead', args: [['n-1']], response: { ok: true, notifications: [readBack] } }
])('withholds $channel after the renderer reloads the same URL', async ({ channel, args, response }) => {
  reply(response, {
    beforeClose: () => sender.emit('did-start-navigation', {
      isMainFrame: true, isSameDocument: false
    })
  })
  await expect(invoke(channel, event, ...args)).rejects.toThrow(/current AskRex window/)
})

it('allows the global badge to settle across same-document navigation', async () => {
  reply({ ok: true, count: 1 }, {
    beforeClose: () => {
      frame.url = 'file:///app/index.html#/home'
      sender.emit('did-start-navigation', { isMainFrame: true, isSameDocument: true })
    }
  })
  await expect(invoke('rex:getUnreadNotificationCount', event)).resolves.toBe(1)
})

it('drops fields outside the canonical inbox record', () => {
  const parsed = parseNotification({ ...stored, action_url: 'https://example.invalid', owner_user_id: 'bob' })
  expect(parsed).toEqual(stored)
  expect(parseNotification({ ...stored, read_at: 'not a date' })).toBeNull()
  expect(parseNotification({ ...stored, digest_eligible: 'no' })).toBeNull()
})
