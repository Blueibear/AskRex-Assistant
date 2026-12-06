import { EventEmitter } from 'node:events'
import type { BrowserWindow } from 'electron'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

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
  resolvePythonCommand: () => 'python',
  resolveBridgePath: () => 'rex_tasks_bridge.py',
  bridgeSpawnOptions: () => ({})
}))
vi.mock('../src/main/window', () => ({
  isTrustedRendererUrl: (url: string) => url.split('#')[0] === 'file:///app/index.html'
}))

import { registerTaskHandlers } from '../src/main/handlers/tasks'

const frame = { url: 'file:///app/index.html' }
const sender = Object.assign(new EventEmitter(), { mainFrame: frame, isDestroyed: () => false })
const event = { sender, senderFrame: frame }
const isVisible = vi.fn()
const window = Object.assign(new EventEmitter(), {
  webContents: sender, isDestroyed: () => false, isVisible
}) as unknown as BrowserWindow
const invoke = (source: unknown, ...args: unknown[]) =>
  handlers.get('rex:saveWorkflowDraft')!(source, ...args)

beforeEach(() => {
  vi.stubEnv('ASKREX_LEARNED_LIGHT_PILOT', '0')
  spawn.mockReset()
  showMessageBox.mockReset()
  handlers.clear()
  sender.removeAllListeners()
  window.removeAllListeners()
  isVisible.mockReset().mockReturnValue(true)
  frame.url = 'file:///app/index.html'
  registerTaskHandlers({ userId: 'alice', sessionId: 'local-visit', authentication: 'local-os-session' }, window)
})

afterEach(() => { vi.unstubAllEnvs() })

function reply(body: unknown, defer = false, once = false) {
  const child = new EventEmitter()
  const stdout = new EventEmitter()
  const write = vi.fn()
  const finish = () => {
    stdout.emit('data', Buffer.from(JSON.stringify(body)))
    child.emit('close', 0)
  }
  const childProcess = {
    on: child.on.bind(child),
    stdout,
    stderr: { resume: vi.fn() },
    stdin: {
      on: vi.fn(),
      write,
      end: () => { if (!defer) finish() }
    }
  }
  if (once) spawn.mockReturnValueOnce(childProcess)
  else spawn.mockReturnValue(childProcess)
  return Object.assign(write, { finish })
}

it('passes the draft fields with the main-process owner and handles verified readback', async () => {
  const write = reply({ ok: true })
  await expect(invoke(event, 'Check backup', 'Review archive', { user: 'bob' })).resolves.toBeUndefined()
  expect(JSON.parse(write.mock.calls[0][0])).toEqual({
    command: 'save_workflow_draft', title: 'Check backup', planned_step: 'Review archive',
    user: 'alice', session_id: 'local-visit', data_scope: 'private'
  })
})

it('rejects other senders, subframes, hidden windows and invalid draft fields without spawn', async () => {
  await expect(invoke({ ...event, sender: {} }, 'Title', 'Step')).rejects.toThrow(/current desktop/)
  await expect(invoke({ ...event, senderFrame: {} }, 'Title', 'Step')).rejects.toThrow(/current desktop/)
  await expect(invoke(event, 'Title', { user: 'bob' })).rejects.toThrow(/planned step/)
  isVisible.mockReturnValueOnce(false)
  await expect(invoke(event, 'Title', 'Step')).rejects.toThrow(/current desktop/)
  frame.url = 'https://untrusted.example/'
  await expect(invoke(event, 'Title', 'Step')).rejects.toThrow(/current desktop/)
  expect(spawn).not.toHaveBeenCalled()
})

it('keeps private error details out of the renderer', async () => {
  reply({ ok: false, error: 'private bridge detail' })
  await expect(invoke(event, 'Title', 'Step')).rejects.toThrow('Could not confirm that the draft was saved.')
  spawn.mockImplementationOnce(() => { throw new Error('private path') })
  await expect(invoke(event, 'Title', 'Step')).rejects.toThrow('Could not confirm that the draft was saved.')
})

it('requires the current authenticated desktop frame for every private task command', async () => {
  reply({ ok: true, tasks: [], runs: [], task: {} })
  for (const [channel, args] of [
    ['rex:getTasks', []],
    ['rex:saveTask', [{ name: 'Fixture task' }]],
    ['rex:deleteTask', ['fixture-task']],
    ['rex:setTaskEnabled', ['fixture-task', false]],
    ['rex:getTaskHistory', ['fixture-task']]
  ] as const) {
    const call = handlers.get(channel)!
    await expect(call({ ...event, sender: {} }, ...args)).rejects.toThrow(/current desktop/)
    await expect(call({ ...event, senderFrame: {} }, ...args)).rejects.toThrow(/current desktop/)
    isVisible.mockReturnValueOnce(false)
    await expect(call(event, ...args)).rejects.toThrow(/current desktop/)
  }
  expect(spawn).not.toHaveBeenCalled()
})

it('withholds a pending task read when the desktop visit ends', async () => {
  const pendingReply = reply({ ok: true, tasks: [{ id: 'private-fixture' }] }, true)
  const pending = handlers.get('rex:getTasks')!(event)
  sender.emit('did-start-navigation', { isMainFrame: true })
  pendingReply.finish()
  await expect(pending).rejects.toThrow(/current desktop/)
  const write = reply({ ok: true, tasks: [] })
  await expect(handlers.get('rex:getTasks')!(event)).resolves.toEqual([])
  expect(JSON.parse(write.mock.calls[0][0])).toMatchObject({ user: 'alice', command: 'list' })
})

const approvalId = `apr_${'a'.repeat(32)}`
const digest = 'a'.repeat(64)
const description = 'Turn off light.entry'
const confirm = (...args: unknown[]) =>
  handlers.get('rex:confirmWorkflowReview')!(event, approvalId, digest, ...args)

it('reads pages under the current owner and withholds malformed bridge pages', async () => {
  const call = handlers.get('rex:listWorkflowReviews')!
  const review = { approvalId, digest, title: 'Fixture', description }
  const write = reply({ ok: true, reviews: [{ ...review, secret: 'fixture' }], next: null })
  await expect(call(event, '')).resolves.toEqual({ reviews: [review], next: null })
  expect(JSON.parse(write.mock.calls[0][0])).toMatchObject({
    command: 'list_workflow_reviews', after: '', user: 'alice', data_scope: 'private'
  })
  await expect(call(event, approvalId)).rejects.toThrow('Could not load workflow reviews.')
  await expect(call({ ...event, senderFrame: {} }, '')).rejects.toThrow(/current desktop/)
})

it.each([[1, 'denied'], [2, 'approved']])('uses native choice %s instead of renderer fields', async (response, decision) => {
  const read = reply({ ok: true, description }, false, true)
  const write = reply({ ok: true, decision })
  showMessageBox.mockResolvedValue({ response })
  await expect(confirm({ decision: 'approved', title: 'other' })).resolves.toBe(decision)
  expect(showMessageBox).toHaveBeenCalledWith(window, expect.objectContaining({
    message: description, defaultId: 0, cancelId: 0
  }))
  const identity = { approval_id: approvalId, digest, user: 'alice', data_scope: 'private' }
  expect(JSON.parse(read.mock.calls[0][0])).toMatchObject({ command: 'get_workflow_review', ...identity })
  expect(JSON.parse(write.mock.calls[0][0])).toMatchObject({
    command: 'decide_workflow_review', decision, ...identity
  })
})

it('never decides when cancelled, stale, or when the preview does not describe a supported step', async () => {
  reply({ ok: true, description })
  showMessageBox.mockResolvedValue({ response: 0 })
  await expect(confirm()).resolves.toBe('cancelled')
  expect(spawn).toHaveBeenCalledTimes(1)
  reply({ ok: false, error: 'private details' })
  await expect(confirm()).rejects.toThrow('Could not confirm the workflow decision.')
  reply({ ok: true, description: 'Unrelated action' })
  await expect(confirm()).rejects.toThrow('Could not confirm the workflow decision.')
  expect(showMessageBox).toHaveBeenCalledTimes(1)
})

it('aborts native confirmation when a visit ends and rejects parallel decisions', async () => {
  reply({ ok: true, description })
  let finish!: (value: { response: number }) => void
  showMessageBox.mockReturnValue(new Promise((resolve) => { finish = resolve }))
  const pending = confirm()
  await vi.waitFor(() => expect(showMessageBox).toHaveBeenCalledTimes(1))
  await expect(confirm()).rejects.toThrow(/current workflow review/)
  sender.emit('did-start-navigation', { isMainFrame: true })
  expect(showMessageBox.mock.calls[0][1].signal.aborted).toBe(true)
  finish({ response: 2 })
  await expect(pending).rejects.toThrow(/current desktop/)
  expect(spawn).toHaveBeenCalledTimes(1)
})

function lightWorker() {
  const child = new EventEmitter()
  const stdout = new EventEmitter()
  const write = vi.fn()
  const end = vi.fn()
  spawn.mockReturnValueOnce({
    on: child.on.bind(child), stdout, stderr: { resume: vi.fn() },
    stdin: { on: vi.fn(), write, end }, kill: vi.fn()
  })
  return {
    write, end,
    send: (line: string) => stdout.emit('data', Buffer.from(line)),
    close: () => child.emit('close', 0)
  }
}

const lightRunPreview = { ok: true, description, connection_digest: 'b'.repeat(64) }
const actionId = `workflow:${'c'.repeat(32)}`
const verifiedLight = JSON.stringify({ status: 'verified', action_id: actionId }) + '\n'

function enableLearnedPilot(): void {
  vi.stubEnv('ASKREX_LEARNED_LIGHT_PILOT', '1')
  frame.url = 'file:///app/index.html#/tasks'
  sender.removeAllListeners()
  window.removeAllListeners()
  registerTaskHandlers({ userId: 'alice', sessionId: 'local-visit', authentication: 'local-os-session' }, window)
}

it('keeps the learned light pilot disabled by default', async () => {
  frame.url = 'file:///app/index.html#/tasks'
  await expect(handlers.get('rex:isLearnedLightPilotEnabled')!(event)).resolves.toBe(false)
  await expect(handlers.get('rex:runLearnedLight')!(event, description)).resolves.toBe('not_run')
  expect(spawn).not.toHaveBeenCalled()
})

it.each([
  ['declined', 'cancelled', 'cancelled'],
  ['missing-receipt', 'verified', 'unknown'],
  ['no-readback', 'attempted_unverified', 'attempted_unverified'],
  ['verified', 'verified', 'verified']
])('gates the learned light result on native review and readback for %s', async (scenario, status, expected) => {
  enableLearnedPilot()
  const worker = lightWorker()
  const call = handlers.get('rex:runLearnedLight')!
  await expect(call({ ...event, senderFrame: {} }, description)).rejects.toThrow(/current desktop/)
  frame.url = 'file:///app/index.html#/chat'
  await expect(call(event, description)).rejects.toThrow(/current desktop/)
  frame.url = 'file:///app/index.html#/tasks'
  showMessageBox.mockResolvedValue({ response: scenario === 'declined' ? 0 : 1 })
  const pending = call(event, 'Turn LIGHT.ENTRY OFF', { user: 'bob', confirmed: true })
  expect(spawn.mock.calls[0][1]).toContain('--run-learned-light')
  expect(JSON.parse(worker.write.mock.calls[0][0])).toEqual({
    query: 'Turn LIGHT.ENTRY OFF', user: 'alice', session_id: 'local-visit', data_scope: 'private'
  })
  worker.send(`check-owner\n${JSON.stringify({ confirm: description })}\n`)
  await vi.waitFor(() => expect(worker.write).toHaveBeenCalledTimes(3))
  expect(showMessageBox).toHaveBeenCalledWith(window, expect.objectContaining({ message: description, defaultId: 0 }))
  expect(worker.write.mock.calls[2]).toEqual([scenario === 'declined' ? 'decline\n' : 'confirm\n'])
  if (scenario !== 'declined') worker.send('check-owner\n')
  const action_id = scenario === 'verified' ? `learned-light:${'c'.repeat(32)}` : undefined
  worker.send(`${JSON.stringify({ status, action_id })}\n`)
  worker.close()
  await expect(pending).resolves.toBe(expected)
})

it('retires a learned confirmation on navigation before dispatch', async () => {
  enableLearnedPilot()
  const worker = lightWorker()
  let choose!: (value: { response: number }) => void
  showMessageBox.mockReturnValue(new Promise((resolve) => { choose = resolve }))
  const pending = handlers.get('rex:runLearnedLight')!(event, description)
  worker.send(`check-owner\n${JSON.stringify({ confirm: description })}\n`)
  sender.emit('did-start-navigation', { isMainFrame: true })
  expect(showMessageBox.mock.calls[0][1].signal.aborted).toBe(true)
  choose({ response: 1 })
  await vi.waitFor(() => expect(worker.end).toHaveBeenCalled())
  expect(worker.write).toHaveBeenCalledTimes(2)
  worker.close()
  await expect(pending).rejects.toThrow(/current desktop/)
})

it('requires a reviewed Home Assistant connection before asking to run a light step', async () => {
  reply({ ok: true, description }, false, true)
  showMessageBox.mockResolvedValue({ response: 0 })
  await expect(handlers.get('rex:runApprovedWorkflow')!(event, approvalId, digest)).resolves.toBe('not_run')
  expect(showMessageBox).not.toHaveBeenCalled()
  expect(spawn).toHaveBeenCalledTimes(1)
})

it('runs the exact approved step only after a separate native confirmation', async () => {
  const read = reply(lightRunPreview, false, true)
  const worker = lightWorker()
  showMessageBox.mockResolvedValueOnce({ response: 1 }).mockResolvedValueOnce({ response: 0 })
  const pending = handlers.get('rex:runApprovedWorkflow')!(event, approvalId, digest, { user: 'bob' })
  await vi.waitFor(() => expect(worker.write).toHaveBeenCalledTimes(1))
  const identity = { approval_id: approvalId, digest, user: 'alice', data_scope: 'private' }
  expect(JSON.parse(read.mock.calls[0][0])).toMatchObject({ command: 'get_approved_light_review', ...identity })
  expect(JSON.parse(worker.write.mock.calls[0][0])).toEqual({
    ...identity, session_id: 'local-visit', connection_digest: lightRunPreview.connection_digest
  })
  expect(showMessageBox).toHaveBeenCalledWith(window, expect.objectContaining({
    message: description, buttons: ['Cancel', 'Run once'], defaultId: 0, cancelId: 0
  }))
  worker.send('check-')
  worker.send('owner\r\n')
  worker.send('check-owner\n'.repeat(8))
  expect(worker.write.mock.calls.slice(1)).toEqual(Array.from({ length: 9 }, () => ['authorized\n']))
  worker.send(verifiedLight)
  worker.close()
  await expect(pending).resolves.toBe('verified')
  expect(showMessageBox).toHaveBeenNthCalledWith(2, window, expect.objectContaining({
    message: description, buttons: ['Skip', 'Save for review'], defaultId: 0, cancelId: 0
  }))
  expect(spawn).toHaveBeenCalledTimes(2)
})

it.each(['saved', 'failed', 'retired'])('keeps learning separate from light execution when %s', async (outcome) => {
  reply(lightRunPreview, false, true)
  const worker = lightWorker()
  const learner = lightWorker()
  let chooseLearning!: (response: { response: number }) => void
  showMessageBox.mockResolvedValueOnce({ response: 1 })
    .mockReturnValueOnce(new Promise((resolve) => { chooseLearning = resolve }))
  const pending = handlers.get('rex:runApprovedWorkflow')!(event, approvalId, digest, { action_id: 'forged' })
  await vi.waitFor(() => expect(worker.write).toHaveBeenCalledTimes(1))
  worker.send('check-owner\n'.repeat(9))
  worker.send(verifiedLight)
  worker.close()
  await vi.waitFor(() => expect(showMessageBox).toHaveBeenCalledTimes(2))
  expect(learner.write).not.toHaveBeenCalled()
  if (outcome === 'retired') {
    window.emit('hide')
    expect(showMessageBox.mock.calls[1][1].signal.aborted).toBe(true)
    chooseLearning({ response: 1 })
    await expect(pending).rejects.toThrow(/current desktop/)
    expect(learner.write).not.toHaveBeenCalled()
    return
  }
  chooseLearning({ response: 1 })
  await vi.waitFor(() => expect(learner.write).toHaveBeenCalledTimes(1))
  expect(spawn.mock.calls[2][1]).toContain('--learn-approved-light')
  expect(JSON.parse(learner.write.mock.calls[0][0])).toEqual({
    approval_id: approvalId, digest, user: 'alice', session_id: 'local-visit',
    data_scope: 'private', connection_digest: lightRunPreview.connection_digest, action_id: actionId
  })
  if (outcome === 'saved') learner.send('check-owner\n')
  learner.send('{"status":"learning_pending"}\n')
  learner.close()
  await expect(pending).resolves.toBe(outcome === 'saved' ? 'learning_pending' : 'learning_unknown')
})

it('withholds authority and delivery if the desktop visit ends before dispatch', async () => {
  reply(lightRunPreview, false, true)
  const worker = lightWorker()
  showMessageBox.mockResolvedValue({ response: 1 })
  const pending = handlers.get('rex:runApprovedWorkflow')!(event, approvalId, digest)
  await vi.waitFor(() => expect(worker.write).toHaveBeenCalledTimes(1))
  worker.send('check-owner\n')
  sender.emit('did-start-navigation', { isMainFrame: true })
  worker.send('check-owner\n')
  expect(worker.write).toHaveBeenCalledTimes(2)
  expect(worker.end).toHaveBeenCalledTimes(1)
  worker.send('{"status":"verified"}\n')
  worker.close()
  await expect(pending).rejects.toThrow(/current desktop/)
})

it('keeps a cancelled run inert and rejects a verified claim without readback checks', async () => {
  const call = handlers.get('rex:runApprovedWorkflow')!
  reply(lightRunPreview, false, true)
  showMessageBox.mockResolvedValueOnce({ response: 0 })
  await expect(call(event, approvalId, digest)).resolves.toBe('cancelled')
  expect(spawn).toHaveBeenCalledTimes(1)

  reply(lightRunPreview, false, true)
  const worker = lightWorker()
  showMessageBox.mockResolvedValueOnce({ response: 1 })
  const pending = call(event, approvalId, digest)
  await vi.waitFor(() => expect(worker.write).toHaveBeenCalledTimes(1))
  worker.send('check-owner\n'.repeat(3))
  worker.send('{"status":"verified"}\n')
  worker.close()
  await expect(pending).resolves.toBe('unknown')
})

it.each([
  [3, 'attempted_unverified', 'unknown'],
  [5, 'attempted_unverified', 'attempted_unverified'],
  [4, 'verified', 'unknown'],
  [5, 'verified', 'unknown'],
  [9, 'invalid_receipt', 'unknown'],
  [0, 'schedule_conflict', 'unknown'],
  [1, 'schedule_conflict', 'schedule_conflict'],
  [9, 'verified', 'verified'],
  [13, 'verified', 'verified'],
  [21, 'verified', 'verified'],
  [22, 'verified', 'unknown']
])('settles %s owner checks and a %s worker result as %s', async (checks, status, expected) => {
  reply(lightRunPreview, false, true)
  const worker = lightWorker()
  showMessageBox.mockResolvedValueOnce({ response: 1 }).mockResolvedValueOnce({ response: 0 })
  const pending = handlers.get('rex:runApprovedWorkflow')!(event, approvalId, digest)
  await vi.waitFor(() => expect(worker.write).toHaveBeenCalledTimes(1))
  worker.send('check-owner\n'.repeat(checks))
  worker.send(status === 'verified' ? verifiedLight : status === 'invalid_receipt' ?
    '{"status":"verified","action_id":"malformed"}\n' : `${JSON.stringify({ status })}\n`)
  worker.close()
  await expect(pending).resolves.toBe(expected)
})

const schedulePreview = {
  status: 'preview',
  preview: {
    description, connection: 'https://synthetic.invalid:8123', tlsVerified: true,
    firstRun: '2026-11-26T04:53:00+00:00', intervalSeconds: 3600
  }
}

it('sends one exact scheduled-light confirmation after the native prompt', async () => {
  const worker = lightWorker()
  showMessageBox.mockResolvedValue({ response: 1 })
  const pending = handlers.get('rex:scheduleApprovedWorkflow')!(event, approvalId, digest, { user: 'bob' })
  expect(JSON.parse(worker.write.mock.calls[0][0])).toEqual({
    user: 'alice', session_id: 'local-visit', data_scope: 'private', approval_id: approvalId, digest
  })
  expect(showMessageBox).not.toHaveBeenCalled()
  worker.send(JSON.stringify(schedulePreview) + '\n')
  await vi.waitFor(() => expect(worker.write).toHaveBeenCalledTimes(2))
  expect(worker.write.mock.calls[1]).toEqual(['confirm\n'])
  expect(showMessageBox).toHaveBeenCalledWith(window, expect.objectContaining({
    message: description, buttons: ['Cancel', 'Schedule'], defaultId: 0, cancelId: 0,
    detail: expect.stringContaining('Repeats every hour.')
  }))
  worker.send('{"status":"ready","reply":"scheduled"}\n')
  worker.close()
  await expect(pending).resolves.toBe('scheduled')
})

it.each(['cancel', 'retire', 'early-result', 'wrong-cadence'])(
  'withholds scheduled-light confirmation for %s', async (decision) => {
    const worker = lightWorker()
    let completeDialog: (value: { response: number }) => void = () => {}
    showMessageBox.mockImplementation(() => new Promise((resolve) => { completeDialog = resolve }))
    const pending = handlers.get('rex:scheduleApprovedWorkflow')!(event, approvalId, digest)
    if (decision === 'early-result') {
      worker.send('{"status":"ready","reply":"scheduled"}\n')
    } else {
      const preview = { ...schedulePreview.preview, intervalSeconds: decision === 'wrong-cadence' ? 60 : 3600 }
      worker.send(JSON.stringify({ ...schedulePreview, preview }) + '\n')
      if (decision === 'retire') sender.emit('did-start-navigation', { isMainFrame: true })
      completeDialog({ response: decision === 'cancel' ? 0 : 1 })
    }
    if (decision === 'retire') {
      await expect(pending).rejects.toThrow(/current desktop/)
    } else {
      await expect(pending).resolves.toBe(decision === 'cancel' ? 'cancelled' : 'schedule_unknown')
    }
    expect(worker.write).toHaveBeenCalledTimes(1)
  }
)
