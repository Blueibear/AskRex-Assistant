import { createHash } from 'node:crypto'
import { EventEmitter } from 'node:events'
import { readFileSync } from 'node:fs'
import { lstat, mkdir, mkdtemp, readFile, rm, symlink, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { PassThrough } from 'node:stream'
import type { BrowserWindow } from 'electron'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

const { execFile, handlers, showMessageBox, showSaveDialog } = vi.hoisted(() => ({
  execFile: vi.fn(),
  showMessageBox: vi.fn(),
  showSaveDialog: vi.fn(),
  handlers: new Map<string, (...args: unknown[]) => unknown>()
}))

vi.mock('electron', () => ({
  app: { on: vi.fn(), removeListener: vi.fn() },
  dialog: { showMessageBox, showSaveDialog },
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
import { exportDocument, projectCorePreview } from '../src/main/handlers/turnDiagnostics'

const owner = {
  userId: 'owner-a',
  sessionId: '8993fab2-df86-4ab3-9552-1984b125c89a',
  authentication: 'local-os-session'
} as const
const id = '69c7fa19-de16-4065-a668-71a54f2bd12d'
const otherId = '800bce26-73a6-4717-adff-b7cd3fffd977'
const unavailable = { status: 'unavailable' }

const coreTrace = {
  trace_id: 'a1b2c3d4e5f6', source: 'electron', outcome: 'failed', turns: 1, truncated: false, dropped_details: 1,
  events: [
    { origin: 'turn', name: 'turn_started', offset_ms: 0, details: {} },
    { origin: 'turn', name: 'model_progress', offset_ms: 1.5, details: { status: 'started' } },
    { origin: 'turn', name: 'failed', offset_ms: 2.25, details: { exception_type: 'ConnectionError' } }
  ],
  explanation: {
    failing_stage: 'model',
    facts: ['The turn ended failed after the model stage.', 'Exception type: ConnectionError.'],
    next_evidence: ["Check the configured model provider's health and recent error logs for this time."],
    complete_timeline: true
  }
}
const projected = {
  source: 'electron', outcome: 'failed', turns: 1, truncated: false, droppedDetails: 1,
  events: [
    { origin: 'turn', name: 'turn_started', offsetMs: 0, durationMs: null, details: {} },
    { origin: 'turn', name: 'model_progress', offsetMs: 1.5, durationMs: null, details: { status: 'started' } },
    { origin: 'turn', name: 'failed', offsetMs: 2.25, durationMs: null, details: { exception_type: 'ConnectionError' } }
  ],
  failingStage: 'model',
  facts: ['The turn ended failed after the model stage.', 'Exception type: ConnectionError.'],
  nextEvidence: ["Check the configured model provider's health and recent error logs for this time."],
  completeTimeline: true
}
const coreReply = (traces: unknown[] = [coreTrace], enabled = true): string => JSON.stringify({
  status: 'ready', preview: { schema: 'askrex.flight_recorder.v1', enabled, traces }
})

const folders: string[] = []
async function scratch(): Promise<string> {
  const folder = await mkdtemp(join(tmpdir(), 'askrex-turn-diagnostic-'))
  folders.push(folder)
  return folder
}

function setup() {
  const frame = { url: 'file:///AskRex/index.html' }
  const contents = Object.assign(new EventEmitter(), { mainFrame: frame, isDestroyed: () => false })
  const focus = { current: true }
  const window = Object.assign(new EventEmitter(), {
    webContents: contents, isDestroyed: () => false, isVisible: () => true, isFocused: () => focus.current
  })
  const input: string[] = []
  let finish: ((error: Error | null, stdout: string) => void) | undefined
  execFile.mockImplementation((_command, _args, _options, callback: typeof finish) => {
    const stdin = new PassThrough()
    stdin.on('data', (chunk: Buffer) => input.push(chunk.toString()))
    finish = callback
    return { stdin, stdout: new PassThrough(), kill: vi.fn() }
  })
  registerDesktopAgentHandlers(window as unknown as BrowserWindow, owner)
  const sender = { sender: contents, senderFrame: frame }
  return {
    window, contents, sender, input, focus,
    preview: (event: unknown = sender) => handlers.get('rex:previewTurnDiagnostics')!(event, id),
    exportTrace: (event: unknown = sender, requestId = id) =>
      handlers.get('rex:exportTurnDiagnostics')!(event, requestId),
    review: (event: unknown = sender) => handlers.get('rex:reviewDesktopSuggestions')!(event, otherId),
    cancelDiagnostics: (requestId = id) => handlers.get('rex:cancelTurnDiagnostics')!(sender, requestId),
    reply: (output: string) => finish!(null, output)
  }
}

async function previewed() {
  const context = setup()
  const pending = context.preview()
  context.reply(coreReply())
  await expect(pending).resolves.toEqual({ status: 'ready', enabled: true, trace: projected })
  return context
}

beforeEach(() => {
  handlers.clear()
  execFile.mockReset()
  showMessageBox.mockReset()
  showSaveDialog.mockReset()
})

afterEach(async () => {
  vi.useRealTimers()
  await Promise.all(folders.splice(0).map((folder) => rm(folder, { recursive: true, force: true })))
})

it('previews only the strict Core diagnostic for the main-process owner', async () => {
  const { preview, sender, input, reply } = setup()
  await expect(preview({ ...sender, senderFrame: { ...sender.senderFrame } })).resolves.toEqual(unavailable)
  expect(execFile).not.toHaveBeenCalled()
  const pending = preview()
  expect(execFile.mock.calls[0][1]).toEqual(['rex_desktop_agent_bridge.py', '--preview-flight-recorder'])
  expect(JSON.parse(input[0])).toEqual({ user: owner.userId, session_id: owner.sessionId, data_scope: 'private' })
  reply(coreReply())
  await expect(pending).resolves.toEqual({ status: 'ready', enabled: true, trace: projected })

  const off = preview()
  reply(coreReply([], false))
  await expect(off).resolves.toEqual({ status: 'ready', enabled: false, trace: null })
  const empty = preview()
  reply(coreReply([]))
  await expect(empty).resolves.toEqual({ status: 'ready', enabled: true, trace: null })
})

const event0 = coreTrace.events[0]
it.each([
  ['an unknown trace field', { ...coreTrace, transcript: 'private words' }],
  ['a free-form detail value', { ...coreTrace, events: [{ ...event0, details: { status: 'call me at 555 0100' } }] }],
  ['an unknown event origin', { ...coreTrace, events: [{ ...event0, origin: 'model' }] }],
  ['a control character in a fact', { ...coreTrace, explanation: { ...coreTrace.explanation, facts: ['a\nb'] } }],
  ['an open trace', { ...coreTrace, outcome: 'open' }],
  ['a contradictory timeline flag', { ...coreTrace, explanation: { ...coreTrace.explanation, complete_timeline: false } }],
  ['too many events', { ...coreTrace, events: Array.from({ length: 65 }, () => event0) }],
  ['a missing explanation', { ...coreTrace, explanation: undefined }],
  ['a negative offset', { ...coreTrace, events: [{ ...event0, offset_ms: -1 }] }]
])('refuses a Core preview with %s', async (_label, trace) => {
  const { preview, reply } = setup()
  const pending = preview()
  reply(coreReply([JSON.parse(JSON.stringify(trace))]))
  await expect(pending).resolves.toEqual(unavailable)
})

it('refuses more than one trace or a disabled recorder that returns traces', async () => {
  const { preview, reply } = setup()
  const two = preview()
  reply(coreReply([coreTrace, coreTrace]))
  await expect(two).resolves.toEqual(unavailable)
  const disabled = preview()
  reply(coreReply([coreTrace], false))
  await expect(disabled).resolves.toEqual(unavailable)
})

it('saves only after native review and reads the exact bytes back', async () => {
  const folder = await scratch()
  const { exportTrace } = await previewed()
  showMessageBox.mockResolvedValue({ response: 1 })
  const target = join(folder, 'turn.json')
  showSaveDialog.mockResolvedValue({ canceled: false, filePath: target })
  const result = await exportTrace() as { status: string; sha256: string; fileName: string }
  expect(showMessageBox.mock.calls[0][1]).toMatchObject({
    message: 'Save this turn diagnostic to a file?', defaultId: 0, cancelId: 0
  })
  expect(showMessageBox.mock.calls[0][1].detail).toContain('Stage where it was observed: model')
  expect(result.status).toBe('saved')
  expect(result.fileName).toBe('turn.json')
  const bytes = await readFile(target)
  expect(createHash('sha256').update(bytes).digest('hex')).toBe(result.sha256)
  const saved = JSON.parse(bytes.toString('utf8'))
  expect(saved).toMatchObject({ schema: 'askrex.flight_recorder.v1', kind: 'askrex.turn_diagnostic_export' })
  expect(saved.trace).toEqual({
    source: 'electron', outcome: 'failed', turns: 1, truncated: false, dropped_details: 1,
    events: coreTrace.events, explanation: coreTrace.explanation
  })
  expect(bytes.toString('utf8')).not.toContain(owner.userId)
  expect(bytes.toString('utf8')).not.toContain(coreTrace.trace_id)
  // A saved preview is single use.
  await expect(exportTrace()).resolves.toEqual(unavailable)
})

it('writes nothing when the owner declines the review or the save dialog', async () => {
  const { exportTrace } = await previewed()
  showMessageBox.mockResolvedValueOnce({ response: 0 })
  await expect(exportTrace()).resolves.toEqual({ status: 'cancelled' })
  expect(showSaveDialog).not.toHaveBeenCalled()
  showMessageBox.mockResolvedValueOnce({ response: 1 })
  showSaveDialog.mockResolvedValueOnce({ canceled: true, filePath: '' })
  await expect(exportTrace()).resolves.toEqual({ status: 'cancelled' })
})

it('refuses an export for another visit or after the visit ends', async () => {
  const { exportTrace, sender, window } = await previewed()
  await expect(exportTrace(sender, otherId)).resolves.toEqual(unavailable)
  window.emit('blur')
  await expect(exportTrace()).resolves.toEqual(unavailable)
  expect(showMessageBox).not.toHaveBeenCalled()
})

it('refuses an export after the hold expires', async () => {
  const { exportTrace } = await previewed()
  vi.useFakeTimers({ toFake: ['Date'] })
  vi.setSystemTime(Date.now() + 11 * 60_000)
  await expect(exportTrace()).resolves.toEqual({ status: 'expired' })
  await expect(exportTrace()).resolves.toEqual(unavailable)
  expect(showMessageBox).not.toHaveBeenCalled()
})

it('discards the held preview only when the renderer cancels its own visit', async () => {
  const { exportTrace, cancelDiagnostics } = await previewed()
  cancelDiagnostics(otherId)
  showMessageBox.mockResolvedValueOnce({ response: 0 })
  await expect(exportTrace()).resolves.toEqual({ status: 'cancelled' })
  cancelDiagnostics()
  await expect(exportTrace()).resolves.toEqual(unavailable)
  expect(showMessageBox).toHaveBeenCalledTimes(1)
})

it('drops the held trace when its hold timer ends, even with the window focused', async () => {
  vi.useFakeTimers()
  const { exportTrace } = await previewed()
  vi.advanceTimersByTime(10 * 60_000 + 1)
  // Date is also faked, so this proves the timer itself discarded the trace.
  vi.setSystemTime(Date.now() - 20 * 60_000)
  await expect(exportTrace()).resolves.toEqual({ status: 'expired' })
  await expect(exportTrace()).resolves.toEqual(unavailable)
  expect(showMessageBox).not.toHaveBeenCalled()
})

it('refuses an export from another frame, an unfocused window or during another request', async () => {
  const { exportTrace, sender, focus, review } = await previewed()
  await expect(exportTrace({ ...sender, senderFrame: { ...sender.senderFrame } })).resolves.toEqual(unavailable)
  focus.current = false
  await expect(exportTrace()).resolves.toEqual(unavailable)
  focus.current = true
  const pending = review()
  await expect(exportTrace()).resolves.toEqual(unavailable)
  expect(showMessageBox).not.toHaveBeenCalled()
  void pending
})

it('completes an approved export while its own dialog still holds focus', async () => {
  const folder = await scratch()
  const { exportTrace, focus } = await previewed()
  showMessageBox.mockImplementation(async () => {
    focus.current = false
    return { response: 1 }
  })
  showSaveDialog.mockResolvedValue({ canceled: false, filePath: join(folder, 'focus.json') })
  await expect(exportTrace()).resolves.toMatchObject({ status: 'saved', fileName: 'focus.json' })
})

it('ends the visit when focus does not return after the dialogs close', async () => {
  vi.useFakeTimers()
  const { exportTrace, focus } = await previewed()
  showMessageBox.mockImplementation(async () => {
    focus.current = false
    return { response: 0 }
  })
  await expect(exportTrace()).resolves.toEqual({ status: 'cancelled' })
  vi.advanceTimersByTime(1000)
  focus.current = true
  showMessageBox.mockReset()
  await expect(exportTrace()).resolves.toEqual(unavailable)
  expect(showMessageBox).not.toHaveBeenCalled()
})

it('keeps the visit when focus returns after the dialogs close', async () => {
  vi.useFakeTimers()
  const { exportTrace, focus } = await previewed()
  showMessageBox.mockImplementation(async () => {
    focus.current = false
    return { response: 0 }
  })
  await expect(exportTrace()).resolves.toEqual({ status: 'cancelled' })
  focus.current = true
  vi.advanceTimersByTime(1000)
  await expect(exportTrace()).resolves.toEqual({ status: 'cancelled' })
})

it('refuses a folder target', async () => {
  const folder = await scratch()
  const { exportTrace } = await previewed()
  showMessageBox.mockResolvedValue({ response: 1 })
  const target = join(folder, 'folder.json')
  await mkdir(target)
  showSaveDialog.mockResolvedValue({ canceled: false, filePath: target })
  await expect(exportTrace()).resolves.toEqual(unavailable)
  expect((await lstat(target)).isDirectory()).toBe(true)
})

const vectors = JSON.parse(readFileSync(
  fileURLToPath(new URL('../../tests/fixtures/flight_preview_vectors.json', import.meta.url)), 'utf8'
)) as { schema: string; max_reply_chars: number; vectors: { name: string; preview: { traces: Record<string, unknown>[] } }[] }

it.each(vectors.vectors.map((vector) => [vector.name, vector.preview] as const))(
  'accepts and exports the real Core vector %s unchanged', (_name, preview) => {
    expect(JSON.stringify(preview).length).toBeLessThanOrEqual(vectors.max_reply_chars)
    const projected = projectCorePreview(preview)
    expect(projected?.trace).toBeTruthy()
    const saved = JSON.parse(exportDocument(projected!.trace!, new Date(0)))
    const { trace_id: _traceId, ...expected } = preview.traces[0]
    expect(saved.trace).toEqual(expected)
  })

it('writes nothing when the visit leaves during the native review', async () => {
  const folder = await scratch()
  const { exportTrace, contents } = await previewed()
  let accept!: (value: { response: number }) => void
  showMessageBox.mockReturnValue(new Promise(resolve => { accept = resolve }))
  showSaveDialog.mockResolvedValue({ canceled: false, filePath: join(folder, 'turn.json') })
  const pending = exportTrace()
  contents.emit('did-start-navigation', { isMainFrame: true })
  accept({ response: 1 })
  await expect(pending).resolves.toEqual(unavailable)
  expect(showSaveDialog).not.toHaveBeenCalled()
  await expect(readFile(join(folder, 'turn.json'))).rejects.toThrow()
})

it('keeps the export through the blur its own dialog causes', async () => {
  const folder = await scratch()
  const { exportTrace, window } = await previewed()
  showMessageBox.mockImplementation(async () => {
    window.emit('blur')
    return { response: 1 }
  })
  showSaveDialog.mockResolvedValue({ canceled: false, filePath: join(folder, 'kept.json') })
  await expect(exportTrace()).resolves.toMatchObject({ status: 'saved', fileName: 'kept.json' })
})

it('refuses a non-JSON target', async () => {
  const folder = await scratch()
  const { exportTrace } = await previewed()
  showMessageBox.mockResolvedValue({ response: 1 })
  showSaveDialog.mockResolvedValueOnce({ canceled: false, filePath: join(folder, 'turn.txt') })
  await expect(exportTrace()).resolves.toEqual(unavailable)
  await expect(readFile(join(folder, 'turn.txt'))).rejects.toThrow()
})

it('refuses an existing link instead of replacing or following it', async (context) => {
  const folder = await scratch()
  const real = join(folder, 'real.json')
  await writeFile(real, 'original')
  const link = join(folder, 'link.json')
  try {
    await symlink(real, link, 'file')
  } catch {
    context.skip() // Creating file links needs Developer Mode or extra rights on Windows.
  }
  const { exportTrace } = await previewed()
  showMessageBox.mockResolvedValue({ response: 1 })
  showSaveDialog.mockResolvedValueOnce({ canceled: false, filePath: link })
  await expect(exportTrace()).resolves.toEqual(unavailable)
  expect((await lstat(link)).isSymbolicLink()).toBe(true)
  await expect(readFile(real, 'utf8')).resolves.toBe('original')
})
