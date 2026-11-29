import { EventEmitter } from 'node:events'
import { PassThrough } from 'node:stream'
import type { BrowserWindow } from 'electron'
import { beforeEach, expect, it, vi } from 'vitest'

const { execFile, handlers } = vi.hoisted(() => ({
  execFile: vi.fn(),
  handlers: new Map<string, (...args: unknown[]) => unknown>()
}))

vi.mock('electron', () => ({
  app: { on: vi.fn(), removeListener: vi.fn() },
  ipcMain: { handle: handlers.set.bind(handlers), removeHandler: handlers.delete.bind(handlers) }
}))
vi.mock('node:child_process', () => ({ execFile }))
vi.mock('../src/main/bridgeResolver', () => ({
  bridgeSpawnOptions: () => ({}),
  resolvePythonCommand: () => 'python',
  resolveBridgePath: (name: string) => name
}))
vi.mock('../src/main/window', () => ({
  isTrustedRendererUrl: (url: string) => url === 'file:///AskRex/index.html'
}))

import { registerDesktopAgentHandlers } from '../src/main/handlers/desktopAgent'

const owner = {
  userId: 'owner-a',
  sessionId: '8993fab2-df86-4ab3-9552-1984b125c89a',
  authentication: 'local-os-session'
} as const
const id = '69c7fa19-de16-4065-a668-71a54f2bd12d'
const unavailable = { status: 'unavailable' }

function setup() {
  const frame = { url: 'file:///AskRex/index.html' }
  const contents = Object.assign(new EventEmitter(), { mainFrame: frame, isDestroyed: () => false })
  const window = Object.assign(new EventEmitter(), {
    webContents: contents, isDestroyed: () => false, isVisible: () => true, isFocused: () => true
  })
  const stdin = new PassThrough()
  const input: string[] = []
  stdin.on('data', (chunk: Buffer) => input.push(chunk.toString()))
  let finish: ((error: Error | null, stdout: string) => void) | undefined
  execFile.mockImplementation((_command, _args, _options, callback: typeof finish) => {
    finish = callback
    return { stdin, kill: vi.fn() }
  })
  registerDesktopAgentHandlers(window as unknown as BrowserWindow, owner)
  const sender = { sender: contents, senderFrame: frame }
  return {
    window, contents, sender, stdin, input,
    run: (event = sender) => handlers.get('rex:runDesktopAgent')!(event, id, 'agent', 'scope', 'synthetic'),
    review: (event = sender) => handlers.get('rex:reviewDesktopSuggestions')!(event, id),
    cancel: (requestId: string) => handlers.get('rex:cancelDesktopAgent')!(sender, requestId),
    reply: (output = '{"status":"ready","reply":"private reply","user":"untrusted"}') => finish!(null, output),
  }
}

beforeEach(() => {
  handlers.clear()
  execFile.mockReset()
})

it('projects only the current trusted main-frame response and supplies the owner itself', async () => {
  const { run, sender, input, reply } = setup()
  await expect(run({ ...sender, senderFrame: { ...sender.senderFrame } })).resolves.toEqual(unavailable)
  expect(execFile).not.toHaveBeenCalled()
  const output = run()
  expect(JSON.parse(input[0])).toEqual({
    user: owner.userId, session_id: owner.sessionId, data_scope: 'private',
    agent_id: 'agent', workspace: 'scope', transcript: 'synthetic'
  })
  reply()
  await expect(output).resolves.toEqual({ status: 'ready', reply: 'private reply' })
})

it('ends the bridge visit on main-frame navigation', async () => {
  const { run, cancel, contents, stdin, reply } = setup()
  const output = run()
  await expect(run()).resolves.toEqual(unavailable)
  cancel('800bce26-73a6-4717-adff-b7cd3fffd977')
  contents.emit('did-start-navigation', { isMainFrame: false })
  expect(stdin.writableEnded).toBe(false)
  contents.emit('did-start-navigation', { isMainFrame: true })
  expect(stdin.writableEnded).toBe(true)
  reply()
  await expect(output).resolves.toEqual(unavailable)
})

it('ends the bridge visit when the owning request is cancelled', async () => {
  const { run, cancel, stdin, reply } = setup()
  const output = run()
  cancel(id)
  expect(stdin.writableEnded).toBe(true)
  reply()
  await expect(output).resolves.toEqual(unavailable)
})

it('withdraws private output when the visit ends after the bridge callback', async () => {
  const { run, window, reply } = setup()
  const output = run()
  reply()
  window.emit('blur')
  await expect(output).resolves.toEqual(unavailable)
})

it('reads only bounded advice for the main-process owner', async () => {
  const { review, sender, input, reply } = setup()
  await expect(review({ ...sender, senderFrame: { ...sender.senderFrame } })).resolves.toEqual(unavailable)
  expect(execFile).not.toHaveBeenCalled()
  const pending = review()
  expect(execFile.mock.calls[0][1]).toEqual(['rex_desktop_agent_bridge.py', '--review-suggestions'])
  expect(JSON.parse(input[0])).toEqual({
    user: owner.userId, session_id: owner.sessionId, data_scope: 'private'
  })
  reply('{"status":"ready","items":["Deferred advice"],"ignored":"private bridge field"}')
  await expect(pending).resolves.toEqual({ status: 'ready', items: ['Deferred advice'] })
  const malformed = review()
  reply('{"status":"ready","items":[{"action":"untrusted"}]}')
  await expect(malformed).resolves.toEqual(unavailable)
})

it('withholds deferred advice from a retired desktop visit', async () => {
  const { review, window, stdin, reply } = setup()
  const pending = review()
  window.emit('blur')
  expect(stdin.writableEnded).toBe(true)
  reply('{"status":"ready","items":["Deferred advice"]}')
  await expect(pending).resolves.toEqual(unavailable)
})
