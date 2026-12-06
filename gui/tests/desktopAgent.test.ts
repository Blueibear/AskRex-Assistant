import { EventEmitter } from 'node:events'
import { PassThrough } from 'node:stream'
import type { BrowserWindow } from 'electron'
import { beforeEach, expect, it, vi } from 'vitest'

const { execFile, handlers, showMessageBox } = vi.hoisted(() => ({
  execFile: vi.fn(),
  showMessageBox: vi.fn(),
  handlers: new Map<string, (...args: unknown[]) => unknown>()
}))

vi.mock('electron', () => ({
  app: { on: vi.fn(), removeListener: vi.fn() },
  dialog: { showMessageBox },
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
  authentication: 'local-os-session',
  selectionEpoch: '9'.repeat(32)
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
  const stdout = new PassThrough()
  const input: string[] = []
  stdin.on('data', (chunk: Buffer) => input.push(chunk.toString()))
  let finish: ((error: Error | null, stdout: string) => void) | undefined
  execFile.mockImplementation((_command, _args, _options, callback: typeof finish) => {
    finish = callback
    return { stdin, stdout, kill: vi.fn() }
  })
  registerDesktopAgentHandlers(window as unknown as BrowserWindow, owner)
  const sender = { sender: contents, senderFrame: frame }
  return {
    window, contents, sender, stdin, stdout, input,
    run: (event = sender) => handlers.get('rex:runDesktopAgent')!(event, id, 'agent', 'scope', 'synthetic'),
    review: (event = sender) => handlers.get('rex:reviewDesktopSuggestions')!(event, id),
    motion: (event = sender) => handlers.get('rex:requestDesktopAgentMotion')!(event, id, 'agent', 'scope'),
    plan: (objective: unknown = 'Check memory', event = sender) =>
      handlers.get('rex:runDesktopTypedPlan')!(event, id, objective),
    cancelPlan: (requestId: string) => handlers.get('rex:cancelDesktopTypedPlan')!(sender, requestId),
    cancel: (requestId: string) => handlers.get('rex:cancelDesktopAgent')!(sender, requestId),
    reply: (output = '{"status":"ready","reply":"private reply","user":"untrusted"}') => finish!(null, output),
  }
}

beforeEach(() => {
  handlers.clear()
  execFile.mockReset()
  showMessageBox.mockReset()
})

const motionPreview = '{"status":"preview","preview":{"phones":["Test iPhone"]}}\n'
const motionReply = '{"status":"ready","reply":"Synthetic reading"}\n'
const planDetail = '{"arguments":{"value":9223372036854775807},"operation":"mutation","step":"adjust","tool":"sample_tool"}'
const planPreview = JSON.stringify({ status: 'preview', preview: planDetail }) + '\n'
const planReply = JSON.stringify({ status: 'ready', reply: 'Synthetic plan result' }) + '\n'
const volumeSuccess = {
  target: 'windows_default_audio_output', expected_percent: 42,
  evidence: 'independent_windows_readback', readback_timeout_seconds: 10
}
const volumeReview = { arguments: { level: 42 }, operation: 'mutation', step: 'adjust', tool: 'set_volume' }

it('uses the current private desktop selection and returns a plan that needs no review', async () => {
  const { plan, sender, input, stdout, reply } = setup()
  await expect(plan('Check memory', { ...sender, senderFrame: { ...sender.senderFrame } })).resolves.toEqual(unavailable)
  await expect(plan({ objective: 'Check memory', user: 'other' })).resolves.toEqual(unavailable)
  await expect(plan('x'.repeat(513))).resolves.toEqual(unavailable)
  expect(execFile).not.toHaveBeenCalled()
  const output = plan()
  expect(execFile.mock.calls[0][1]).toEqual(['rex_desktop_agent_bridge.py', '--typed-plan'])
  expect(JSON.parse(input[0])).toEqual({
    user: owner.userId, session_id: owner.sessionId, data_scope: 'private',
    objective: 'Check memory', selection_epoch: owner.selectionEpoch
  })
  stdout.write(planReply)
  reply()
  await expect(output).resolves.toEqual({ status: 'ready', reply: 'Synthetic plan result' })
  expect(showMessageBox).not.toHaveBeenCalled()
})

it('shows the exact values from a split preview in a native modal before sending approval', async () => {
  const { plan, window, input, stdout, reply } = setup()
  let decide!: (value: { response: number }) => void
  showMessageBox.mockReturnValue(new Promise(resolve => { decide = resolve }))
  const output = plan()
  stdout.write(planPreview.slice(0, 40))
  expect(showMessageBox).not.toHaveBeenCalled()
  stdout.write(planPreview.slice(40))
  expect(showMessageBox).toHaveBeenCalledWith(window, expect.objectContaining({
    detail: planDetail, buttons: ['Cancel', 'Allow step'], defaultId: 0, cancelId: 0
  }))
  expect(input).toHaveLength(1)
  decide({ response: 1 })
  await vi.waitFor(() => expect(input[1]).toBe('confirm\n'))
  stdout.write(planReply)
  reply()
  await expect(output).resolves.toEqual({ status: 'ready', reply: 'Synthetic plan result' })
})

it('sends an explicit decline when the owner cancels the dialog', async () => {
  const { plan, input, stdout, reply } = setup()
  const detail = JSON.stringify({ ...volumeReview, success: volumeSuccess })
  showMessageBox.mockResolvedValue({ response: 0 })
  const output = plan()
  stdout.write(JSON.stringify({ status: 'preview', preview: detail }) + '\n')
  expect(showMessageBox).toHaveBeenCalledWith(expect.anything(), expect.objectContaining({
    message: 'Set the default Windows audio output to 42%?',
    detail: `A separate Windows read must report 42% within 10 seconds for Rex to verify it.\n\n${detail}`
  }))
  await vi.waitFor(() => expect(input[1]).toBe('decline\n'))
  stdout.write('{"status":"ready","reply":"cancelled"}\n')
  reply()
  await expect(output).resolves.toEqual({ status: 'ready', reply: 'cancelled' })
})

it.each([
  undefined,
  { ...volumeSuccess, expected_percent: 41 },
  { ...volumeSuccess, evidence: 'setter_response' },
  { ...volumeSuccess, readback_timeout_seconds: 11 },
  { ...volumeSuccess, fallback: true },
])('withholds approval for an invalid volume success contract (%j)', async (success) => {
  const { plan, input, stdin, stdout, reply } = setup()
  const output = plan()
  const preview = JSON.stringify({ ...volumeReview, success })
  stdout.write(JSON.stringify({ status: 'preview', preview }) + '\n')
  expect(showMessageBox).not.toHaveBeenCalled()
  expect(stdin.writableEnded).toBe(true)
  stdout.write(planReply)
  reply()
  await expect(output).resolves.toEqual(unavailable)
  expect(input).toHaveLength(1)
})

it.each(['navigation', 'cancel', 'duplicate frame'])('rejects a late approval after %s', async (cause) => {
  const { plan, cancelPlan, contents, input, stdin, stdout, reply } = setup()
  let decide!: (value: { response: number }) => void
  showMessageBox.mockReturnValue(new Promise(resolve => { decide = resolve }))
  const output = plan()
  stdout.write(planPreview)
  if (cause === 'navigation') contents.emit('did-start-navigation', { isMainFrame: true })
  if (cause === 'cancel') cancelPlan(id)
  if (cause === 'duplicate frame') stdout.write(planPreview)
  expect(stdin.writableEnded).toBe(true)
  decide({ response: 1 })
  await Promise.resolve()
  stdout.write(planReply)
  reply()
  await expect(output).resolves.toEqual(unavailable)
  expect(input).toHaveLength(1)
})

it('fails closed before displaying an incomplete action', async () => {
  const { plan, input, stdout, reply } = setup()
  const output = plan()
  stdout.write('{"status":"preview","preview":"{\\"operation\\":\\"mutation\\"}"}\n')
  reply()
  await expect(output).resolves.toEqual(unavailable)
  expect(showMessageBox).not.toHaveBeenCalled()
  expect(input).toHaveLength(1)
})

it('requires an exact native review before confirming a protected motion request', async () => {
  const { motion, input, reply, stdout } = setup()
  let accept!: (value: { response: number }) => void
  showMessageBox.mockReturnValue(new Promise(resolve => { accept = resolve }))
  const output = motion()
  expect(execFile.mock.calls[0][1]).toEqual(['rex_desktop_agent_bridge.py', '--request-motion'])
  expect(input).toHaveLength(1)
  stdout.write(motionPreview)
  expect(showMessageBox.mock.calls[0][1]).toMatchObject({
    message: 'Ask Test iPhone for one gyroscope reading?', cancelId: 0, defaultId: 0
  })
  expect(input).toHaveLength(1)
  accept({ response: 1 })
  await vi.waitFor(() => expect(input[1]).toBe('0\n'))
  reply(motionPreview + motionReply)
  await expect(output).resolves.toEqual({ status: 'ready', reply: 'Synthetic reading' })
})

it('shows the eligible phones and sends only the explicitly selected position', async () => {
  const { motion, input, reply, stdout } = setup()
  const preview = '{"status":"preview","preview":{"phones":["Old iPhone","New iPhone"]}}\n'
  showMessageBox.mockResolvedValue({ response: 2 })
  const output = motion()
  stdout.write(preview)
  expect(showMessageBox.mock.calls[0][1]).toMatchObject({
    message: 'Which iPhone should Rex ask for one gyroscope reading?',
    buttons: ['Cancel', '1. Old iPhone', '2. New iPhone'], cancelId: 0, defaultId: 0
  })
  await vi.waitFor(() => expect(input[1]).toBe('1\n'))
  reply(preview + motionReply)
  await expect(output).resolves.toEqual({ status: 'ready', reply: 'Synthetic reading' })
})

it('does not select a phone when the owner cancels the native choice', async () => {
  const { motion, input, reply, stdout, stdin } = setup()
  showMessageBox.mockResolvedValue({ response: 0 })
  const output = motion()
  stdout.write(motionPreview)
  await vi.waitFor(() => expect(stdin.writableEnded).toBe(true))
  reply(motionPreview + motionReply)
  await expect(output).resolves.toEqual(unavailable)
  expect(input).toHaveLength(1)
})

it('withholds the motion result and confirmation when the visit leaves during review', async () => {
  const { motion, input, reply, stdout, contents, stdin } = setup()
  let accept!: (value: { response: number }) => void
  showMessageBox.mockReturnValue(new Promise(resolve => { accept = resolve }))
  const output = motion()
  stdout.write(motionPreview)
  contents.emit('did-start-navigation', { isMainFrame: true })
  expect(stdin.writableEnded).toBe(true)
  accept({ response: 1 })
  reply(motionPreview + motionReply)
  await expect(output).resolves.toEqual(unavailable)
  expect(input).toHaveLength(1)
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
