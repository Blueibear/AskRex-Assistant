import { EventEmitter } from 'node:events'
import { PassThrough } from 'node:stream'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { getCurrentVoiceUpdate, registerVoiceHandlers } from '../src/main/handlers/voice'

const { handlers, spawn, send, appendElectronLog } = vi.hoisted(() => ({
  handlers: new Map<string, (...args: unknown[]) => unknown>(),
  spawn: vi.fn(),
  send: vi.fn(),
  appendElectronLog: vi.fn()
}))

vi.mock('electron', () => ({
  app: { isPackaged: true },
  BrowserWindow: { getAllWindows: () => [{ webContents: { send, isDestroyed: () => false } }] },
  ipcMain: { handle: (name: string, handler: never) => handlers.set(name, handler) }
}))
vi.mock('child_process', () => ({ spawn }))
vi.mock('../src/main/bridgeResolver', () => ({
  bridgeSpawnOptions: () => ({ cwd: 'synthetic-private-path' }),
  resolveBridgePath: (name: string) => name,
  resolvePythonCommand: () => 'python'
}))
vi.mock('../src/main/handlers/logs', () => ({ appendElectronLog }))

const privacyCanary = 'synthetic-private-voice-content'

function start() {
  const child = Object.assign(new EventEmitter(), {
    pid: 123,
    exitCode: null,
    stdout: new PassThrough(),
    stderr: new PassThrough(),
    stdin: new PassThrough(),
    kill: vi.fn()
  })
  spawn.mockReturnValueOnce(child)
  const result = handlers.get('rex:startVoice')!({ sender: { send } }, { microphoneLabel: privacyCanary })
  const emitEvent = (body: Record<string, unknown>) => child.stdout.write(`${JSON.stringify(body)}\n`)
  return { child, emitEvent, result }
}

beforeEach(() => {
  vi.clearAllMocks()
  vi.useFakeTimers()
  registerVoiceHandlers({ userId: 'alice', sessionId: 'desktop', authentication: 'local-os-session' })
})

afterEach(() => {
  handlers.get('rex:stopVoice')!()
  vi.useRealTimers()
})

it('keeps transcript delivery and known lifecycle events without persisting private payloads', async () => {
  const { child, emitEvent, result } = start()
  emitEvent({ type: 'state', state: 'wake_listening' })
  emitEvent({ type: 'ready' })
  await expect(result).resolves.toEqual({ ok: true })
  const transcript = { role: 'user', text: privacyCanary, timestamp: 1234 }
  emitEvent({ type: 'transcript', ...transcript })
  emitEvent({ type: 'log', level: privacyCanary, message: privacyCanary, extra: { event: 'wakeword_detected', preview: privacyCanary } })
  emitEvent({ type: 'state', state: privacyCanary })
  emitEvent({ type: 'status', status: privacyCanary })
  emitEvent({ type: 'error', error: privacyCanary, traceback: privacyCanary, code: privacyCanary, device_kind: privacyCanary })
  expect(send).toHaveBeenCalledWith('rex:voiceTranscript', transcript)
  expect(send).toHaveBeenCalledWith('rex:voiceState', { state: 'wake_listening' })
  expect(send).toHaveBeenCalledWith('rex:voiceError', { error: expect.stringContaining('Voice settings') })
  expect(appendElectronLog).toHaveBeenCalledWith('INFO', expect.any(String), expect.objectContaining({ event: 'wakeword_detected' }))
  expect(JSON.stringify(appendElectronLog.mock.calls)).not.toMatch(/synthetic-private/)
  child.emit('close', 0)
})

it.each([
  ['microphone_unavailable', 'microphone permissions'],
  ['speaker_unavailable', 'sound output'],
  ['dependencies_unavailable', 'repair'],
  ['wake_model_unavailable', 'model could not be loaded'],
  ['wake_listener_timeout', 'wake-word']
])('gives fixed recovery guidance for %s', async (code, guidance) => {
  const { emitEvent, result } = start()
  emitEvent({ type: 'error', code, error: privacyCanary, traceback: privacyCanary })
  const expected = expect.stringMatching(new RegExp(guidance, 'i'))
  await expect(result).resolves.toEqual({ ok: false, error: expected })
  expect(send).toHaveBeenCalledWith('rex:voiceError', { error: expected })
  expect(JSON.stringify([send.mock.calls, appendElectronLog.mock.calls])).not.toContain(privacyCanary)
})

it.each(['ready', 'error'])('waits for the same bridge startup result on overlapping requests (%s)', async (type) => {
  const first = start()
  const startVoice = handlers.get('rex:startVoice')!
  const second = Promise.resolve(startVoice({ sender: { send } }))
  const settled = vi.fn()
  void second.then(settled)
  await Promise.resolve()
  await Promise.resolve()

  expect(settled).not.toHaveBeenCalled()
  expect(spawn).toHaveBeenCalledTimes(1)
  if (type === 'ready') first.emitEvent({ type: 'state', state: 'wake_listening' })
  first.emitEvent(type === 'ready' ? { type } : { type, code: 'microphone_unavailable' })

  const expected = type === 'ready'
    ? { ok: true }
    : { ok: false, error: expect.stringContaining('microphone permissions') }
  await expect(first.result).resolves.toEqual(expected)
  await expect(second).resolves.toEqual(expected)
})

it('ignores late output from a wake bridge after it is replaced', async () => {
  const retired = start()
  const joined = handlers.get('rex:startVoice')!({ sender: { send } })
  handlers.get('rex:stopVoice')!()
  const cancelled = { ok: false, error: 'Voice startup was cancelled.' }
  await expect(retired.result).resolves.toEqual(cancelled)
  await expect(joined).resolves.toEqual(cancelled)

  const current = start()
  retired.emitEvent({ type: 'transcript', text: privacyCanary })
  retired.emitEvent({ type: 'ready' })
  retired.child.emit('error', new Error(privacyCanary))
  retired.child.emit('close', 1)
  expect(send).not.toHaveBeenCalledWith('rex:voiceError', expect.anything())
  expect(send).not.toHaveBeenCalledWith('rex:voiceState', { state: 'error' })
  const currentJoin = handlers.get('rex:startVoice')!({ sender: { send } })
  current.emitEvent({ type: 'error', code: 'wake_listener_timeout' })

  const failed = { ok: false, error: expect.stringContaining('listener did not start') }
  await expect(current.result).resolves.toEqual(failed)
  await expect(currentJoin).resolves.toEqual(failed)
  expect(send.mock.calls.filter(([channel]) => channel === 'rex:voiceError')).toEqual([
    ['rex:voiceError', { error: failed.error }]
  ])
  expect(send).not.toHaveBeenCalledWith('rex:voiceTranscript', expect.anything())
})

it('publishes only bounded detector selections from the current bridge and clears them on retirement', async () => {
  const old = start()
  const selection = (backend: string, fallbackReason: unknown) => ({
    type: 'log',
    extra: {
      event: 'wakeword_detector_selected', backend, fallback_reason: fallbackReason, filename: privacyCanary
    }
  })
  old.emitEvent(selection('custom_onnx', null))
  expect(getCurrentVoiceUpdate()).toEqual({
    state: 'starting', wakeDetector: { backend: 'custom_onnx', fallbackReason: null }
  })
  old.emitEvent({ type: 'state', state: 'wake_listening' })
  old.emitEvent({ type: 'ready' })
  await old.result
  for (const fallbackReason of ['asset_load_failed', 'builtin_keyword_unavailable', 'asset_unreadable']) {
    old.emitEvent(selection('openwakeword', fallbackReason))
    expect(send).toHaveBeenLastCalledWith('rex:voiceState', {
      state: 'wake_listening', wakeDetector: { backend: 'openwakeword', fallbackReason }
    })
  }

  old.emitEvent(selection(privacyCanary, null))
  old.emitEvent(selection('openwakeword', privacyCanary))
  old.emitEvent(selection('custom_embedding', 'asset_load_failed'))
  expect(getCurrentVoiceUpdate()).toEqual({
    state: 'wake_listening', wakeDetector: { backend: 'openwakeword', fallbackReason: 'asset_unreadable' }
  })
  expect(JSON.stringify([send.mock.calls, appendElectronLog.mock.calls])).not.toContain(privacyCanary)

  handlers.get('rex:stopVoice')!()
  const current = start()
  old.emitEvent(selection('openwakeword', 'custom_model_unreliable'))
  old.child.emit('close', 0)
  expect(getCurrentVoiceUpdate()).toEqual({ state: 'starting' })
  current.emitEvent(selection('custom_embedding', null))
  current.emitEvent({ type: 'ready' })
  await current.result
  current.child.emit('close', 0)
  expect(getCurrentVoiceUpdate()).toEqual({ state: 'idle' })
  expect(send).toHaveBeenLastCalledWith('rex:voiceState', { state: 'idle' })
})

it('shows file permission guidance when an inaccessible wake file prevents startup', async () => {
  const { emitEvent, result } = start()
  emitEvent({ type: 'error', code: 'wake_model_inaccessible', message: privacyCanary })
  await expect(result).resolves.toEqual({ ok: false, error: expect.stringContaining('Check file permissions') })
  expect(JSON.stringify([send.mock.calls, appendElectronLog.mock.calls])).not.toContain(privacyCanary)
})

it('retires a ready listener after a detector failure and permits a fresh start', async () => {
  const failed = start()
  failed.emitEvent({ type: 'state', state: 'wake_listening' })
  failed.emitEvent({ type: 'ready' })
  await expect(failed.result).resolves.toEqual({ ok: true })

  failed.emitEvent({ type: 'error', code: 'wake_detector_inference_failed', error: privacyCanary })
  expect(getCurrentVoiceUpdate()).toEqual({ state: 'error' })
  expect(send).toHaveBeenCalledWith('rex:voiceError', {
    error: expect.stringContaining('stopped processing audio')
  })
  expect(failed.child.kill).toHaveBeenCalledOnce()
  expect(JSON.stringify([send.mock.calls, appendElectronLog.mock.calls])).not.toContain(privacyCanary)

  const replacement = start()
  failed.emitEvent({ type: 'state', state: 'wake_listening' })
  failed.child.emit('close', 1)
  expect(getCurrentVoiceUpdate()).toEqual({ state: 'starting' })
  replacement.emitEvent({ type: 'state', state: 'wake_listening' })
  replacement.emitEvent({ type: 'ready' })
  await expect(replacement.result).resolves.toEqual({ ok: true })
})

it('reports a ready bridge that exits unexpectedly without a diagnostic', async () => {
  const { child, emitEvent, result } = start()
  emitEvent({ type: 'state', state: 'wake_listening' })
  emitEvent({ type: 'ready' })
  await expect(result).resolves.toEqual({ ok: true })

  child.emit('close', 1)
  expect(getCurrentVoiceUpdate()).toEqual({ state: 'error' })
  expect(send).toHaveBeenCalledWith('rex:voiceError', {
    error: expect.stringContaining('Wake listening stopped unexpectedly')
  })
})

it.each(['timeout', 'close', 'spawn error'])('keeps process details private after %s', async (failure) => {
  const { child, emitEvent, result } = start()
  child.stderr.write(privacyCanary)
  emitEvent({ type: 'status', status: 'initializing_microphone' })
  emitEvent({ type: 'status', status: privacyCanary })
  if (failure === 'timeout') vi.advanceTimersByTime(90_000)
  else if (failure === 'close') child.emit('close', 1)
  else child.emit('error', new Error(privacyCanary))

  const message = failure === 'timeout' ? 'initializing microphone' : 'Voice settings'
  await expect(result).resolves.toEqual({ ok: false, error: expect.stringContaining(message) })
  expect(JSON.stringify([send.mock.calls, appendElectronLog.mock.calls])).not.toContain(privacyCanary)
})
