import { EventEmitter } from 'node:events'
import { PassThrough } from 'node:stream'
import type { BrowserWindow } from 'electron'
import { beforeEach, expect, it, vi } from 'vitest'

const { handlers, showMessageBox, spawnSync, execFile } = vi.hoisted(() => ({
  handlers: new Map<string, (...args: unknown[]) => unknown>(),
  showMessageBox: vi.fn(),
  spawnSync: vi.fn(),
  execFile: vi.fn()
}))
vi.mock('electron', () => ({
  ipcMain: { handle: handlers.set.bind(handlers), removeHandler: handlers.delete.bind(handlers) },
  dialog: { showMessageBox }
}))
vi.mock('node:child_process', () => ({ spawnSync, execFile }))
vi.mock('../src/main/bridgeResolver', () => ({
  bridgeSpawnOptions: () => ({}),
  resolvePythonCommand: () => 'python',
  resolveBridgePath: (filename: string) => filename
}))
vi.mock('../src/main/window', () => ({
  isTrustedRendererUrl: (url: string) => url === 'file:///AskRex/index.html'
}))

import { registerAgentWorkspaceHandlers } from '../src/main/handlers/agentWorkspaces'

const session = {
  userId: 'fixture-owner', sessionId: '8993fab2-df86-4ab3-9552-1984b125c89a', authentication: 'local-os-session'
} as const

function setup() {
  const frame = { url: 'file:///AskRex/index.html' }
  const contents = Object.assign(new EventEmitter(), { mainFrame: frame, isDestroyed: () => false })
  const window = Object.assign(new EventEmitter(), {
    webContents: contents, isDestroyed: () => false, isVisible: () => true, isFocused: (): boolean => true
  })
  registerAgentWorkspaceHandlers(window as unknown as BrowserWindow, session)
  return {
    window, contents, frame,
    sender: { sender: contents, senderFrame: frame },
    list: handlers.get('rex:listAgentWorkspaces')!,
    listAgentRuns: handlers.get('rex:listAgentRuns')!,
    cancelAgentRunHistory: handlers.get('rex:cancelAgentRunHistory')!,
    createWorkspace: handlers.get('rex:createFirstAgentWorkspace')!,
    createDraft: handlers.get('rex:createAgentDraft')!,
    setDraftModel: handlers.get('rex:setAgentDraftModel')!,
    renameDraft: handlers.get('rex:renameAgentDraft')!,
    getDraftText: handlers.get('rex:getAgentDraftText')!,
    setDraftText: handlers.get('rex:setAgentDraftText')!,
    setDraftWallLimit: handlers.get('rex:setAgentDraftWallLimit')!,
    setDraftToolLimit: handlers.get('rex:setAgentDraftToolLimit')!,
    archiveDraft: handlers.get('rex:archiveAgentDraft')!,
    validateDraft: handlers.get('rex:validateAgentDraft')!,
    approveDraft: handlers.get('rex:approveAgentDraft')!,
    activateDraft: handlers.get('rex:activateAgentDraft')!,
    resumeAgent: handlers.get('rex:resumeAgent')!,
    reapproveAgent: handlers.get('rex:reapproveAgent')!,
    restrictAgent: handlers.get('rex:restrictAgent')!,
    cancelDraft: handlers.get('rex:cancelAgentDraftConfirmation')!,
    inspectDraft: handlers.get('rex:inspectAgentDraftReferences')!,
    removeDraftCapability: handlers.get('rex:removeAgentDraftCapability')!,
    listMcpDrafts: handlers.get('rex:listMcpDrafts')!,
    reviewMcpCatalog: handlers.get('rex:reviewMcpCatalog')!,
    replaceMcpEndpoint: handlers.get('rex:replaceMcpEndpoint')!,
    createMcpDraft: handlers.get('rex:createMcpDraft')!,
    cancelMcpDraftOperation: handlers.get('rex:cancelMcpDraftOperation')!,
    change: handlers.get('rex:setAgentWorkspaceAccess')!,
    register: handlers.get('rex:registerAgentMonitor')!,
    getNote: handlers.get('rex:getAgentNote')!,
    setNote: handlers.get('rex:setAgentNote')!,
    monitoring: handlers.get('rex:getScheduledMonitoring')!,
    changeMonitoring: handlers.get('rex:setScheduledMonitoring')!,
    calendarConsent: handlers.get('rex:getCalendarConsent')!,
    changeCalendarConsent: handlers.get('rex:setCalendarConsent')!
  }
}

beforeEach(() => {
  vi.resetAllMocks()
  handlers.clear()
})

const httpDraft = { serverId: 'saved-draft', transport: 'http', revision: 'd'.repeat(64) }

it('binds calendar permissions to the native confirmation and keeps the feed path out of the renderer', async () => {
  const { sender, calendarConsent, changeCalendarConsent, window, cancelDraft } = setup()
  const binding = 'a'.repeat(64)
  const source = 'C:\\synthetic\\calendar.ics'
  const state = { configured: true, paused: false, monitorExpiresAt: null, notifyExpiresAt: null }
  spawnSync.mockReturnValue({ status: 0, stdout: JSON.stringify({
    status: 'calendar_consent_ready', ...state, binding, source, sourceKind: 'local'
  }) })
  expect(calendarConsent(sender)).toEqual({ status: 'ready', ...state })
  await expect(changeCalendarConsent({ ...sender, senderFrame: {} }, 'monitor', true, 'calendar-1'))
    .resolves.toEqual({ status: 'unavailable' })
  await expect(changeCalendarConsent(sender, 'act', true, 'calendar-1')).resolves.toEqual({ status: 'unavailable' })
  expect(showMessageBox).not.toHaveBeenCalled()
  showMessageBox.mockImplementationOnce(async () => {
    window.emit('hide')
    return { response: 1 }
  })
  await expect(changeCalendarConsent(sender, 'monitor', true, 'calendar-1')).resolves.toEqual({ status: 'cancelled' })
  expect(execFile).not.toHaveBeenCalled()

  showMessageBox.mockResolvedValue({ response: 1 })
  const retired = pendingWorkspaceBridge()
  const retiring = changeCalendarConsent(sender, 'notify', true, 'calendar-2')
  await retired.written
  cancelDraft(sender, 'calendar-2')
  retired.reply({ status: 'calendar_consent_ready', ...state })
  await expect(retiring).resolves.toEqual({ status: 'unavailable' })

  const bridge = pendingWorkspaceBridge()
  const changing = changeCalendarConsent(sender, 'notify', true, 'calendar-3')
  await bridge.written
  expect(showMessageBox.mock.lastCall![1]).toMatchObject({ defaultId: 0, cancelId: 0 })
  expect(showMessageBox.mock.lastCall![1].detail).toContain(source)
  expect(execFile.mock.lastCall![1]).toContain('--set-calendar-consent')
  expect(bridge.payload()).toEqual({
    user: session.userId, session_id: session.sessionId, data_scope: 'private',
    action: 'set_calendar_consent', kind: 'notify', allowed: true, confirmed_binding: binding
  })
  const notifyExpiresAt = '2030-01-05T12:00:00Z'
  bridge.reply({ status: 'calendar_consent_ready', ...state, notifyExpiresAt, source })
  await expect(changing).resolves.toEqual({ status: 'ready', ...state, notifyExpiresAt })
})

it('reviews an HTTPS calendar by origin and exact reference without exposing it to the renderer', async () => {
  const { sender, calendarConsent, changeCalendarConsent } = setup()
  const binding = 'c'.repeat(64)
  const source = 'https://calendar.example.invalid:8443'
  const state = { configured: true, paused: false, monitorExpiresAt: null, notifyExpiresAt: null }
  spawnSync.mockReturnValue({ status: 0, stdout: JSON.stringify({
    status: 'calendar_consent_ready', ...state, binding, source, sourceKind: 'https'
  }) })
  showMessageBox.mockResolvedValue({ response: 1 })
  expect(calendarConsent(sender)).toEqual({ status: 'ready', ...state })
  const bridge = pendingWorkspaceBridge()
  const changing = changeCalendarConsent(sender, 'monitor', true, 'calendar-https')
  await bridge.written
  expect(showMessageBox.mock.lastCall![1].detail).toContain(`Configured feed server: ${source}\nFeed reference: ${binding.slice(0, 12)}`)
  expect(bridge.payload()).toEqual({
    user: session.userId, session_id: session.sessionId, data_scope: 'private',
    action: 'set_calendar_consent', kind: 'monitor', allowed: true, confirmed_binding: binding
  })
  const monitorExpiresAt = '2030-01-05T12:00:00Z'
  bridge.reply({ status: 'calendar_consent_ready', ...state, monitorExpiresAt })
  await expect(changing).resolves.toEqual({ status: 'ready', ...state, monitorExpiresAt })
})

it('creates the first workspace only from a current native owner confirmation', async () => {
  const { createWorkspace, sender, cancelDraft, window } = setup()
  const listed = { status: 'ready', definitionsAvailable: true, workspaces: [], monitorCandidates: [], memoryAgents: [] }
  const json = (record: object) => ({ status: 0, stdout: JSON.stringify(record) })
  spawnSync.mockReturnValueOnce(json({ ...listed, workspaces: [{ scope: 'existing', allowed: false }] }))
    .mockReturnValue(json(listed))
  await expect(createWorkspace({ ...sender, senderFrame: {} }, 'workspace-1')).resolves.toEqual({ status: 'unavailable' })
  await expect(createWorkspace(sender, 'workspace-1')).resolves.toEqual({ status: 'conflict' })
  expect(showMessageBox).not.toHaveBeenCalled()
  showMessageBox.mockImplementationOnce(async () => {
    window.emit('hide')
    return { response: 1 }
  })
  await expect(createWorkspace(sender, 'workspace-1')).resolves.toEqual({ status: 'cancelled' })
  expect(execFile).not.toHaveBeenCalled()

  showMessageBox.mockResolvedValue({ response: 1 })
  const retired = pendingWorkspaceBridge()
  const retiring = createWorkspace(sender, 'workspace-2')
  await retired.written
  cancelDraft(sender, 'workspace-2')
  retired.reply({})
  await expect(retiring).resolves.toEqual({ status: 'unavailable' })

  const bridge = pendingWorkspaceBridge()
  const creating = createWorkspace(sender, 'workspace-3')
  await bridge.written
  const payload = bridge.payload()
  expect(payload.workspace).toMatch(/^private_[0-9a-f]{32}$/)
  expect(payload).toEqual({
    user: session.userId, session_id: session.sessionId, data_scope: 'private',
    action: 'create_first_workspace', workspace: payload.workspace
  })
  expect(showMessageBox.mock.lastCall![1]).toMatchObject({ defaultId: 0, cancelId: 0 })
  expect(showMessageBox.mock.lastCall![1].detail).toContain(payload.workspace)
  expect(execFile.mock.lastCall![1]).toContain('--create-first-workspace')
  bridge.reply({ status: 'workspace_created', scope: payload.workspace })
  await expect(creating).resolves.toEqual({ status: 'created' })
})

it('projects a granted exact lifecycle revision and rejects invalid or repeated rows', () => {
  const { sender, list } = setup()
  const agent = { agentId: 'fixture-agent', name: 'Fixture', scope: 'project', revision: 'a'.repeat(64), lifecycle: 'approved' }
  const summary = { status: 'ready', definitionsAvailable: true, workspaces: [{ scope: 'project', allowed: true }],
    monitorCandidates: [], memoryAgents: [] }
  const listWith = (rows: unknown[]) => {
    spawnSync.mockReturnValue({ status: 0, stdout: JSON.stringify({ ...summary, agentRevisions: rows }) })
    return list(sender)
  }
  expect(listWith([{ ...agent, instructions: 'private fixture' }])).toEqual({ ...summary, agentRevisions: [agent] })
  for (const rows of [[agent, agent], [{ ...agent, lifecycle: 'invalid' }], [{ ...agent, scope: 'other' }],
    [{ ...agent, revision: 'invalid' }]]) {
    expect(listWith(rows)).toEqual({ status: 'unavailable' })
  }
  expect(list({ ...sender, senderFrame: {} })).toEqual({ status: 'unavailable' })
})

it('creates a draft only after confirmation and returns the exact private record', async () => {
  const { sender, createDraft, window, cancelDraft } = setup()
  const listed = { status: 'ready', definitionsAvailable: true, workspaces: [{ scope: 'project', allowed: true }],
    monitorCandidates: [], memoryAgents: [] }
  spawnSync.mockReturnValue({ status: 0, stdout: JSON.stringify(listed) })
  const args = ['project', 'create-1', 'Reading assistant', 'Summarize documents', 'Use short sentences.']
  await expect(createDraft({ ...sender, senderFrame: {} }, ...args)).resolves.toEqual({ status: 'unavailable' })
  await expect(createDraft(sender, 'other', ...args.slice(1))).resolves.toEqual({ status: 'unavailable' })
  await expect(createDraft(sender, ...args.slice(0, 4), 'Hidden\u2028field')).resolves.toEqual({ status: 'unavailable' })
  expect(showMessageBox).not.toHaveBeenCalled()

  showMessageBox.mockResolvedValueOnce({ response: 0 })
  await expect(createDraft(sender, ...args)).resolves.toEqual({ status: 'cancelled' })
  expect(execFile).not.toHaveBeenCalled()
  showMessageBox.mockImplementationOnce(async () => {
    window.emit('hide')
    return { response: 1 }
  })
  await expect(createDraft(sender, ...args)).resolves.toEqual({ status: 'cancelled' })
  expect(execFile).not.toHaveBeenCalled()

  showMessageBox.mockResolvedValueOnce({ response: 1 })
  const retired = pendingWorkspaceBridge()
  const pending = createDraft(sender, ...args)
  await retired.written
  cancelDraft(sender, 'create-1')
  retired.reply({})
  await expect(pending).resolves.toEqual({ status: 'unavailable' })

  showMessageBox.mockResolvedValueOnce({ response: 1 })
  const bridge = pendingWorkspaceBridge()
  const creating = createDraft(sender, ...args)
  await bridge.written
  const payload = bridge.payload()
  expect(payload.agent_id).toMatch(/^agent_[0-9a-f]{32}$/)
  expect(payload).toEqual({
    user: session.userId, session_id: session.sessionId, data_scope: 'private',
    action: 'create_agent_draft', workspace: args[0], agent_id: payload.agent_id,
    name: args[2], purpose: args[3], instructions: args[4]
  })
  expect(execFile.mock.lastCall![1]).toContain('--create-agent-draft')
  for (const text of [args[0], ...args.slice(2)]) {
    expect(showMessageBox.mock.lastCall![1].detail).toContain(text)
  }
  const draft = { agentId: payload.agent_id, scope: args[0], name: args[2], revision: 'a'.repeat(64) }
  bridge.reply({ status: 'draft_ready', draft: { ...draft, instructions: 'private fixture' } })
  await expect(creating).resolves.toEqual({ status: 'ready', draft })
})

it('binds native model confirmation to the saved draft revision and the preview digest', async () => {
  const { sender, setDraftModel } = setup()
  const draft = { agentId: 'fixture-agent', scope: 'project', name: 'Reading assistant', revision: 'a'.repeat(64) }
  const preview = { status: 'draft_model_ready', draft, provider: 'transformers', model: 'fixture/local-model',
    digest: 'b'.repeat(64) }
  const args = [draft.agentId, draft.scope, draft.revision, 'model-1']
  let read = pendingWorkspaceBridge()
  let reviewed = setDraftModel(sender, ...args)
  await read.written
  expect(read.payload()).toEqual({
    user: session.userId, session_id: session.sessionId, data_scope: 'private',
    action: 'get_agent_draft_model', workspace: draft.scope, agent_id: draft.agentId, expected_revision: draft.revision
  })
  read.reply({ status: 'draft_model_unavailable' })
  await expect(reviewed).resolves.toEqual({ status: 'model_unavailable' })
  expect(showMessageBox).not.toHaveBeenCalled()
  read = pendingWorkspaceBridge()
  reviewed = setDraftModel(sender, ...args)
  await read.written
  read.reply({ ...preview, draft: { ...draft, revision: '0'.repeat(64) } })
  await expect(reviewed).resolves.toEqual({ status: 'unavailable' })
  expect(showMessageBox).not.toHaveBeenCalled()
  read = pendingWorkspaceBridge()
  showMessageBox.mockResolvedValueOnce({ response: 0 })
  reviewed = setDraftModel(sender, ...args)
  await read.written
  read.reply(preview)
  await expect(reviewed).resolves.toEqual({ status: 'cancelled' })
  expect(execFile).toHaveBeenCalledTimes(3)
  read = pendingWorkspaceBridge()
  showMessageBox.mockResolvedValueOnce({ response: 1 })
  const bridge = pendingWorkspaceBridge()
  const pending = setDraftModel(sender, ...args)
  await read.written
  read.reply(preview)
  await bridge.written
  expect(showMessageBox.mock.lastCall![1].detail).toContain(preview.model)
  expect(execFile.mock.lastCall![1]).toContain('--set-agent-draft-model')
  expect(bridge.payload()).toEqual({
    user: session.userId, session_id: session.sessionId, data_scope: 'private',
    action: 'set_agent_draft_model', workspace: draft.scope, agent_id: draft.agentId,
    expected_revision: draft.revision, confirmed_model: preview.digest
  })
  const saved = { ...draft, revision: 'c'.repeat(64) }
  bridge.reply({ status: 'draft_model_saved', draft: saved })
  await expect(pending).resolves.toEqual({ status: 'ready', draft: saved })
})

it.each(['window blur', 'Settings exit'])('retires configured model review on %s', async (retirement) => {
  const { sender, window, setDraftModel, cancelDraft } = setup()
  const draft = { agentId: 'fixture-agent', name: 'Fixture', scope: 'project', revision: 'a'.repeat(64) }
  const target = [draft.agentId, draft.scope, draft.revision] as const
  const bridge = pendingWorkspaceBridge()
  const pending = setDraftModel(sender, ...target, 'model-1')
  expect(execFile.mock.lastCall?.[1]).toEqual(expect.arrayContaining(['--get-agent-draft-model']))
  expect(spawnSync).not.toHaveBeenCalled()
  await bridge.written
  await expect(setDraftModel(sender, ...target, 'model-2')).resolves.toEqual({ status: 'unavailable' })
  cancelDraft(sender, 'unrelated')
  expect(bridge.stdin.writableEnded).toBe(false)
  if (retirement === 'window blur') window.emit('blur')
  else cancelDraft(sender, 'model-1')
  expect(bridge.stdin.writableEnded).toBe(true)
  bridge.reply({ status: 'draft_model_ready', draft, provider: 'transformers', model: 'fixture/local-model',
    digest: 'b'.repeat(64) })
  await expect(pending).resolves.toEqual({ status: 'cancelled' })
  expect(showMessageBox).not.toHaveBeenCalled()
})

it('renames the exact private draft after a native owner confirmation', async () => {
  const { sender, renameDraft, list, window, cancelDraft } = setup()
  const draft = { agentId: 'fixture-agent', name: 'Old draft', scope: 'project', revision: 'a'.repeat(64) }
  const saved = { ...draft, name: 'New draft', revision: 'b'.repeat(64) }
  const listed = { status: 0, stdout: JSON.stringify({
    status: 'ready', definitionsAvailable: true, workspaces: [{ scope: 'project', allowed: true }],
    monitorCandidates: [], memoryAgents: [], draftAgents: [draft]
  }) }
  spawnSync.mockReturnValue(listed)
  const args = [draft.agentId, draft.scope, draft.revision, 'edit-1', saved.name]
  await expect(renameDraft({ ...sender, senderFrame: {} }, ...args))
    .resolves.toEqual({ status: 'unavailable' })
  await expect(renameDraft(sender, draft.agentId, draft.scope, saved.revision, 'edit-1', saved.name))
    .resolves.toEqual({ status: 'conflict' })
  expect(showMessageBox).not.toHaveBeenCalled()
  expect(list(sender)).not.toHaveProperty('draftAgents')

  showMessageBox.mockImplementationOnce(async () => {
    window.emit('hide')
    return { response: 1 }
  })
  await expect(renameDraft(sender, ...args))
    .resolves.toEqual({ status: 'cancelled' })
  expect(spawnSync).toHaveBeenCalledTimes(3)

  showMessageBox.mockResolvedValueOnce({ response: 1 })
  const departedSettings = renameDraft(sender, ...args)
  cancelDraft(sender, 'edit-1')
  await expect(departedSettings).resolves.toEqual({ status: 'cancelled' })
  expect(execFile).not.toHaveBeenCalled()

  showMessageBox.mockResolvedValueOnce({ response: 1 })
  const bridge = pendingWorkspaceBridge()
  const pending = renameDraft(sender, ...args)
  await bridge.written
  expect(execFile.mock.lastCall![1]).toContain('--rename-agent')
  expect(showMessageBox.mock.lastCall![1].detail).toContain('New name: New draft')
  expect(bridge.payload()).toEqual({
    user: session.userId, session_id: session.sessionId, data_scope: 'private',
    action: 'rename_agent_draft', workspace: draft.scope, agent_id: draft.agentId,
    expected_revision: draft.revision, name: saved.name
  })
  bridge.reply({ status: 'draft_ready', draft: saved })
  await expect(pending).resolves.toEqual({ status: 'ready', draft: saved })
})

it.each(['window blur', 'Settings exit'])('closes the originating draft preview on %s', async (retirement) => {
  const { sender, window, getDraftText, cancelDraft } = setup()
  const revision = 'a'.repeat(64)
  const bridge = pendingWorkspaceBridge()
  const pending = getDraftText(sender, 'agent', 'project', revision, 'preview-1')
  expect(spawnSync).not.toHaveBeenCalled()
  await bridge.written
  expect(bridge.payload()).toEqual({
    user: session.userId, session_id: session.sessionId, data_scope: 'private',
    action: 'get_agent_draft_text', workspace: 'project', agent_id: 'agent', expected_revision: revision
  })
  await expect(getDraftText(sender, 'agent', 'project', revision, 'preview-2'))
    .resolves.toEqual({ status: 'unavailable' })
  cancelDraft(sender, 'unrelated')
  expect(bridge.stdin.writableEnded).toBe(false)
  if (retirement === 'window blur') window.emit('blur')
  else cancelDraft(sender, 'preview-1')
  expect(bridge.stdin.writableEnded).toBe(true)
  bridge.reply({ status: 'draft_text_ready', draft: { agentId: 'agent', scope: 'project', revision, name: 'Fixture' },
    purpose: 'Private fixture', instructions: null, wallSeconds: 60 })
  await expect(pending).resolves.toEqual({ status: 'unavailable' })
})

function mockDraftTextReply(result: object, once = false) {
  const respond = (_command: unknown, args: string[], _options: unknown,
    done: (error: null, output: string) => void) => {
    expect(args).toContain('--get-agent-draft-text')
    const stdin = new PassThrough()
    stdin.once('data', () => queueMicrotask(() => done(null, JSON.stringify(result))))
    return { stdin, kill: vi.fn() }
  }
  if (once) execFile.mockImplementationOnce(respond)
  else execFile.mockImplementation(respond)
}

it('shows and saves bounded private draft text only for the exact confirmed revision', async () => {
  const { sender, getDraftText, setDraftText, cancelDraft } = setup()
  const draft = { agentId: 'fixture-agent', name: 'Fixture', scope: 'project', revision: 'a'.repeat(64) }
  const saved = { ...draft, revision: 'b'.repeat(64) }
  const target = [draft.agentId, draft.scope, draft.revision] as const
  const preview = { status: 'draft_text_ready', draft, purpose: 'Old purpose', instructions: null, wallSeconds: 60 }
  mockDraftTextReply(preview)
  expect(await getDraftText({ ...sender, senderFrame: {} }, ...target, 'preview')).toEqual({ status: 'unavailable' })
  expect(await getDraftText(sender, ...target, 'preview')).toEqual({
    status: 'ready', purpose: 'Old purpose', instructions: null, wallSeconds: 60, toolCalls: null,
    inputTokens: null, outputTokens: null, readRetries: null
  })
  expect(await getDraftText(sender, draft.agentId, draft.scope, saved.revision, 'stale-preview')).toEqual({ status: 'unavailable' })
  await expect(setDraftText(sender, ...target, 'edit-1', 'purpose', 'New\nlabel'))
    .resolves.toEqual({ status: 'unavailable' })
  await expect(setDraftText(sender, ...target, 'edit-1', 'purpose', 'Old purpose'))
    .resolves.toEqual({ status: 'ready', draft })
  expect(showMessageBox).not.toHaveBeenCalled()

  showMessageBox.mockResolvedValueOnce({ response: 1 })
  const retired = setDraftText(sender, ...target, 'edit-1', 'purpose', 'New purpose')
  cancelDraft(sender, 'edit-1')
  await expect(retired).resolves.toEqual({ status: 'cancelled' })
  expect(showMessageBox).not.toHaveBeenCalled()

  showMessageBox.mockResolvedValueOnce({ response: 1 })
  mockDraftTextReply(preview, true)
  const bridge = pendingWorkspaceBridge()
  const update = setDraftText(sender, ...target, 'edit-2', 'purpose', 'New purpose')
  await bridge.written
  expect(showMessageBox.mock.lastCall![1]).toMatchObject({
    defaultId: 0, detail: expect.stringContaining('Current purpose: Old purpose\nNew purpose: New purpose')
  })
  expect(execFile.mock.lastCall![1]).toContain('--set-agent-draft-text')
  expect(bridge.payload()).toEqual({
    user: session.userId, session_id: session.sessionId, data_scope: 'private',
    action: 'set_agent_draft_text', workspace: draft.scope, agent_id: draft.agentId,
    expected_revision: draft.revision, field: 'purpose', text: 'New purpose'
  })
  bridge.reply({ status: 'draft_text_saved', draft: saved, text: 'New purpose' })
  await expect(update).resolves.toEqual({ status: 'ready', draft: saved })
})

it('confirms and verifies a bounded run time limit for the reviewed draft', async () => {
  const { sender, setDraftWallLimit, cancelDraft } = setup()
  const draft = { agentId: 'fixture-agent', name: 'Fixture', scope: 'project', revision: 'a'.repeat(64) }
  const target = [draft.agentId, draft.scope, draft.revision] as const
  const saved = { ...draft, revision: 'b'.repeat(64) }
  const preview = {
    status: 'draft_text_ready', draft, purpose: 'Purpose', instructions: null, wallSeconds: 60
  }
  mockDraftTextReply(preview)
  for (const invalid of [0, 301, 25.5, '25', true]) {
    await expect(setDraftWallLimit(sender, ...target, 'limit', invalid)).resolves.toEqual({ status: 'unavailable' })
  }
  await expect(setDraftWallLimit({ ...sender, senderFrame: {} }, ...target, 'limit', 25))
    .resolves.toEqual({ status: 'unavailable' })
  expect(showMessageBox).not.toHaveBeenCalled()

  showMessageBox.mockResolvedValue({ response: 1 })
  const cancelled = setDraftWallLimit(sender, ...target, 'limit', 25)
  cancelDraft(sender, 'limit')
  await expect(cancelled).resolves.toEqual({ status: 'cancelled' })
  expect(showMessageBox).not.toHaveBeenCalled()

  for (const reported of [26, 25]) {
    mockDraftTextReply(preview, true)
    const bridge = pendingWorkspaceBridge()
    const update = setDraftWallLimit(sender, ...target, 'limit', 25)
    await bridge.written
    expect(showMessageBox.mock.lastCall![1]).toMatchObject({
      defaultId: 0, detail: expect.stringContaining('Current limit (seconds): 60\nNew limit (seconds): 25')
    })
    expect(execFile.mock.lastCall![1]).toContain('--set-agent-draft-wall-limit')
    expect(bridge.payload()).toEqual({
      user: session.userId, session_id: session.sessionId, data_scope: 'private',
      action: 'set_agent_draft_wall_limit', workspace: draft.scope, agent_id: draft.agentId,
      expected_revision: draft.revision, seconds: 25
    })
    bridge.reply({ status: 'draft_wall_limit_saved', draft: saved, wallSeconds: reported })
    await expect(update).resolves.toEqual(reported === 25 ? { status: 'ready', draft: saved } : { status: 'unavailable' })
  }
})

it.each([true, false])('reviews clock access %s and requires its exact write receipt', async allowed => {
  const { sender, window, cancelDraft } = setup()
  const update = handlers.get('rex:setAgentDraftClock')!
  const draft = { agentId: 'fixture-agent', name: 'Fixture', scope: 'project', revision: 'a'.repeat(64) }
  const target = [draft.agentId, draft.scope, draft.revision] as const
  const saved = { ...draft, revision: 'b'.repeat(64) }
  const preview = { status: 'draft_text_ready', draft, purpose: null, instructions: null, wallSeconds: 60, clockAllowed: !allowed }
  mockDraftTextReply({ ...preview, clockAllowed: null })
  await expect(update(sender, ...target, 'clock', allowed)).resolves.toEqual({ status: 'unavailable' })
  mockDraftTextReply(preview)
  const cancelled = update(sender, ...target, 'clock', allowed)
  cancelDraft(sender, 'clock')
  await expect(cancelled).resolves.toEqual({ status: 'cancelled' })
  expect(showMessageBox).not.toHaveBeenCalled()

  showMessageBox.mockResolvedValue({ response: 1 })
  for (const clockAllowed of [!allowed, allowed]) {
    mockDraftTextReply(preview, true)
    const bridge = pendingWorkspaceBridge()
    const operation = update(sender, ...target, 'clock', allowed)
    await bridge.written
    expect(showMessageBox.mock.lastCall![1]).toMatchObject({
      defaultId: 0,
      buttons: ['Cancel', allowed ? 'Allow in draft' : 'Remove from draft'],
      detail: expect.stringContaining('Read the current date and time (time_now)')
    })
    expect(execFile.mock.lastCall![1]).toContain('--set-agent-draft-clock')
    expect(bridge.payload()).toMatchObject({
      user: session.userId, session_id: session.sessionId, data_scope: 'private',
      action: 'set_agent_draft_clock', agent_id: draft.agentId, workspace: draft.scope,
      expected_revision: draft.revision, allowed
    })
    bridge.reply({ status: 'draft_clock_saved', draft: saved, clockAllowed })
    await expect(operation).resolves.toEqual(clockAllowed === allowed ? { status: 'ready', draft: saved } : { status: 'unavailable' })
  }
  window.emit('closed')
  expect(handlers.has('rex:setAgentDraftClock')).toBe(false)
  expect(handlers.has('rex:setAgentDraftPrivateMemory')).toBe(false)
})

it('confirms a zero tool call limit for the exact draft and verifies its readback', async () => {
  const { sender, setDraftToolLimit, cancelDraft, getDraftText } = setup()
  const draft = { agentId: 'fixture-agent', name: 'Fixture', scope: 'project', revision: 'a'.repeat(64) }
  const target = [draft.agentId, draft.scope, draft.revision] as const
  const saved = { ...draft, revision: 'b'.repeat(64) }
  const preview = {
    status: 'draft_text_ready', draft, purpose: 'Purpose', instructions: null, wallSeconds: 60, toolCalls: 8
  }
  mockDraftTextReply(preview)
  expect(await getDraftText(sender, ...target, 'preview')).toMatchObject({ status: 'ready', toolCalls: 8 })
  for (const invalid of [-1, 65, 0.5, '0', true]) {
    await expect(setDraftToolLimit(sender, ...target, 'limit', invalid)).resolves.toEqual({ status: 'unavailable' })
  }
  await expect(setDraftToolLimit({ ...sender, senderFrame: {} }, ...target, 'limit', 0))
    .resolves.toEqual({ status: 'unavailable' })
  expect(showMessageBox).not.toHaveBeenCalled()

  showMessageBox.mockResolvedValue({ response: 1 })
  const cancelled = setDraftToolLimit(sender, ...target, 'limit', 0)
  cancelDraft(sender, 'limit')
  await expect(cancelled).resolves.toEqual({ status: 'cancelled' })
  expect(showMessageBox).not.toHaveBeenCalled()

  for (const reported of [1, 0]) {
    mockDraftTextReply(preview, true)
    const bridge = pendingWorkspaceBridge()
    const operation = setDraftToolLimit(sender, ...target, 'limit', 0)
    await bridge.written
    expect(showMessageBox.mock.lastCall![1]).toMatchObject({
      defaultId: 0, detail: expect.stringContaining('Current limit (tool calls per run): 8\nNew limit (tool calls per run): 0')
    })
    expect(execFile.mock.lastCall![1]).toContain('--set-agent-draft-tool-limit')
    expect(bridge.payload()).toEqual({
      user: session.userId, session_id: session.sessionId, data_scope: 'private',
      action: 'set_agent_draft_tool_limit', workspace: draft.scope, agent_id: draft.agentId,
      expected_revision: draft.revision, tool_calls: 0
    })
    bridge.reply({ status: 'draft_tool_limit_saved', draft: saved, toolCalls: reported })
    await expect(operation).resolves.toEqual(reported === 0 ? { status: 'ready', draft: saved } : { status: 'unavailable' })
  }
})

it.each([
  ['rex:setAgentDraftInputTokenLimit', 'inputTokens', 'outputTokens', 32768, 2048, 'tokens per model request'],
  ['rex:setAgentDraftOutputTokenLimit', 'outputTokens', 'inputTokens', 4096, 128, 'tokens per run']
] as const)('binds %s to the confirmed draft, field and exact budget', async (channel, field, other, max, previous, unit) => {
  const { sender, getDraftText, cancelDraft } = setup()
  const update = handlers.get(channel)!
  const draft = { agentId: 'fixture-agent', name: 'Fixture', scope: 'project', revision: 'a'.repeat(64) }
  const target = [draft.agentId, draft.scope, draft.revision] as const
  const saved = { ...draft, revision: 'b'.repeat(64) }
  const preview = {
    status: 'draft_text_ready', draft, purpose: 'Purpose', instructions: null, wallSeconds: 60,
    [field]: previous, [other]: 256
  }
  mockDraftTextReply(preview)
  expect(await getDraftText(sender, ...target, 'preview')).toMatchObject({ status: 'ready', [field]: previous })
  for (const invalid of [-1, max + 1, 1.5, '0', true]) {
    await expect(update(sender, ...target, 'budget', invalid)).resolves.toEqual({ status: 'unavailable' })
  }
  await expect(update({ ...sender, senderFrame: {} }, ...target, 'budget', 0))
    .resolves.toEqual({ status: 'unavailable' })
  expect(showMessageBox).not.toHaveBeenCalled()

  showMessageBox.mockResolvedValue({ response: 1 })
  const cancelled = update(sender, ...target, 'budget', 0)
  cancelDraft(sender, 'budget')
  await expect(cancelled).resolves.toEqual({ status: 'cancelled' })
  expect(showMessageBox).not.toHaveBeenCalled()

  for (const reportedField of [other, field]) {
    mockDraftTextReply(preview, true)
    const bridge = pendingWorkspaceBridge()
    const operation = update(sender, ...target, 'budget', 0)
    await bridge.written
    expect(showMessageBox.mock.lastCall![1]).toMatchObject({
      defaultId: 0, detail: expect.stringContaining(`Current limit (${unit}): ${previous}\nNew limit (${unit}): 0`)
    })
    expect(execFile.mock.lastCall![1]).toContain('--set-agent-draft-token-limit')
    expect(bridge.payload()).toEqual({
      user: session.userId, session_id: session.sessionId, data_scope: 'private',
      action: 'set_agent_draft_token_limit', workspace: draft.scope, agent_id: draft.agentId,
      expected_revision: draft.revision, field, tokens: 0
    })
    bridge.reply({ status: 'draft_token_limit_saved', draft: saved, [reportedField]: 0 })
    await expect(operation).resolves.toEqual(reportedField === field ? { status: 'ready', draft: saved } : { status: 'unavailable' })
  }
})

it('requires native confirmation and exact readback for a read-only retry limit', async () => {
  const { sender, getDraftText, cancelDraft } = setup()
  const update = handlers.get('rex:setAgentDraftReadRetryLimit')!
  const draft = { agentId: 'fixture-agent', name: 'Fixture', scope: 'project', revision: 'a'.repeat(64) }
  const target = [draft.agentId, draft.scope, draft.revision] as const
  const saved = { ...draft, revision: 'b'.repeat(64) }
  const preview = {
    status: 'draft_text_ready', draft, purpose: 'Purpose', instructions: null, wallSeconds: 60, readRetries: 1
  }
  mockDraftTextReply(preview)
  expect(await getDraftText(sender, ...target, 'preview')).toMatchObject({ status: 'ready', readRetries: 1 })
  for (const invalid of [-1, 2, 0.5, '0', true]) {
    await expect(update(sender, ...target, 'retry-limit', invalid)).resolves.toEqual({ status: 'unavailable' })
  }
  await expect(update({ ...sender, senderFrame: {} }, ...target, 'retry-limit', 0))
    .resolves.toEqual({ status: 'unavailable' })
  expect(showMessageBox).not.toHaveBeenCalled()

  showMessageBox.mockResolvedValue({ response: 1 })
  const cancelled = update(sender, ...target, 'retry-limit', 0)
  cancelDraft(sender, 'retry-limit')
  await expect(cancelled).resolves.toEqual({ status: 'cancelled' })
  expect(showMessageBox).not.toHaveBeenCalled()

  for (const readRetries of [1, 0]) {
    mockDraftTextReply(preview, true)
    const bridge = pendingWorkspaceBridge()
    const operation = update(sender, ...target, 'retry-limit', 0)
    await bridge.written
    expect(showMessageBox.mock.lastCall![1]).toMatchObject({
      defaultId: 0,
      detail: expect.stringContaining('Current limit (retries per read-only tool call): 1\nNew limit (retries per read-only tool call): 0')
    })
    expect(execFile.mock.lastCall![1]).toContain('--set-agent-draft-read-retry-limit')
    expect(bridge.payload()).toEqual({
      user: session.userId, session_id: session.sessionId, data_scope: 'private',
      action: 'set_agent_draft_read_retry_limit', workspace: draft.scope, agent_id: draft.agentId,
      expected_revision: draft.revision, read_retries: 0
    })
    bridge.reply({ status: 'draft_read_retry_limit_saved', draft: saved, readRetries })
    await expect(operation).resolves.toEqual(readRetries === 0 ? { status: 'ready', draft: saved } : { status: 'unavailable' })
  }
})

it.each([true, false])('requires exact native confirmation for private memory access %s', async (allowed) => {
  const { sender, getDraftText, cancelDraft } = setup()
  const update = handlers.get('rex:setAgentDraftPrivateMemory')!
  const draft = { agentId: 'fixture-agent', name: 'Fixture', scope: 'project', revision: 'a'.repeat(64) }
  const target = [draft.agentId, draft.scope, draft.revision] as const
  const saved = { ...draft, revision: 'b'.repeat(64) }
  const preview = {
    status: 'draft_text_ready', draft, purpose: null, instructions: null, wallSeconds: 60, privateMemory: !allowed
  }
  mockDraftTextReply(preview)
  expect(await getDraftText(sender, ...target, 'preview')).toMatchObject({ status: 'ready', privateMemory: !allowed })
  await expect(update(sender, ...target, 'memory', 1)).resolves.toEqual({ status: 'unavailable' })
  await expect(update({ ...sender, senderFrame: {} }, ...target, 'memory', allowed))
    .resolves.toEqual({ status: 'unavailable' })
  mockDraftTextReply({ ...preview, privateMemory: null })
  await expect(update(sender, ...target, 'memory', allowed)).resolves.toEqual({ status: 'unavailable' })

  mockDraftTextReply(preview)
  const cancelled = update(sender, ...target, 'memory', allowed)
  cancelDraft(sender, 'memory')
  await expect(cancelled).resolves.toEqual({ status: 'cancelled' })
  expect(showMessageBox).not.toHaveBeenCalled()

  mockDraftTextReply(preview)
  showMessageBox.mockResolvedValueOnce({ response: 0 })
  await expect(update(sender, ...target, 'memory', allowed)).resolves.toEqual({ status: 'cancelled' })
  expect(execFile.mock.lastCall![1]).toContain('--get-agent-draft-text')

  showMessageBox.mockResolvedValue({ response: 1 })
  for (const privateMemory of [!allowed, allowed]) {
    mockDraftTextReply(preview, true)
    const bridge = pendingWorkspaceBridge()
    const operation = update(sender, ...target, 'memory', allowed)
    await bridge.written
    expect(showMessageBox.mock.lastCall![1]).toMatchObject({
      defaultId: 0, buttons: ['Cancel', allowed ? 'Allow in draft' : 'Turn off in draft'],
      detail: expect.stringContaining(`Agent: ${draft.name} (${draft.agentId})\nWorkspace: ${draft.scope}`)
    })
    expect(execFile.mock.lastCall![1]).toContain('--set-agent-draft-private-memory')
    expect(bridge.payload()).toEqual({
      user: session.userId, session_id: session.sessionId, data_scope: 'private',
      action: 'set_agent_draft_private_memory', workspace: draft.scope, agent_id: draft.agentId,
      expected_revision: draft.revision, allowed
    })
    bridge.reply({ status: 'draft_private_memory_saved', draft: saved, privateMemory })
    await expect(operation).resolves.toEqual(privateMemory === allowed ? { status: 'ready', draft: saved } : { status: 'unavailable' })
  }
})

it('archives only the exact draft confirmed from the current owner window', async () => {
  const { sender, archiveDraft, window } = setup()
  const draft = { agentId: 'fixture-agent', name: 'Old draft', scope: 'project', revision: 'a'.repeat(64) }
  const listed = { status: 0, stdout: JSON.stringify({
    status: 'ready', definitionsAvailable: true, workspaces: [{ scope: draft.scope, allowed: true }],
    monitorCandidates: [], memoryAgents: [], draftAgents: [draft]
  }) }
  const args = [draft.agentId, draft.scope, draft.revision, 'archive-1']
  spawnSync.mockReturnValue(listed)
  await expect(archiveDraft({ ...sender, senderFrame: {} }, ...args))
    .resolves.toEqual({ status: 'unavailable' })
  await expect(archiveDraft(sender, draft.agentId, draft.scope, 'b'.repeat(64), 'archive-1'))
    .resolves.toEqual({ status: 'conflict' })
  expect(showMessageBox).not.toHaveBeenCalled()

  showMessageBox.mockImplementationOnce(async () => {
    window.emit('hide')
    return { response: 1 }
  })
  await expect(archiveDraft(sender, ...args))
    .resolves.toEqual({ status: 'cancelled' })
  expect(spawnSync).toHaveBeenCalledTimes(2)

  showMessageBox.mockResolvedValueOnce({ response: 1 })
  const bridge = pendingWorkspaceBridge()
  const pending = archiveDraft(sender, ...args)
  await bridge.written
  expect(execFile.mock.lastCall![1]).toContain('--archive-agent')
  expect(showMessageBox.mock.lastCall![1]).toMatchObject({ message: 'Archive this agent draft?', defaultId: 0 })
  expect(bridge.payload()).toEqual({
    user: session.userId, session_id: session.sessionId, data_scope: 'private', action: 'archive_agent_draft',
    workspace: draft.scope, agent_id: draft.agentId, expected_revision: draft.revision
  })
  bridge.reply({ status: 'draft_archived' })
  await expect(pending).resolves.toEqual({ status: 'archived' })

  showMessageBox.mockResolvedValueOnce({ response: 1 })
  const retiredBridge = pendingWorkspaceBridge()
  const retired = archiveDraft(sender, ...args)
  await retiredBridge.written
  window.emit('blur')
  expect(retiredBridge.stdin.writableEnded).toBe(true)
  retiredBridge.reply({ status: 'draft_archived' })
  await expect(retired).resolves.toEqual({ status: 'unavailable' })
})

it('inspects the exact private draft reference status within the owner visit', async () => {
  const { sender, window, inspectDraft } = setup()
  const revision = 'a'.repeat(64)
  await expect(inspectDraft({ ...sender, senderFrame: {} }, 'agent', 'project', revision, 'inspect-1'))
    .resolves.toEqual({ status: 'unavailable' })
  await expect(inspectDraft(sender, 'agent', 'project', 'invalid', 'inspect-1'))
    .resolves.toEqual({ status: 'unavailable' })
  await expect(inspectDraft(sender, 'agent', 'project', revision, { user: 'untrusted' }))
    .resolves.toEqual({ status: 'unavailable' })
  expect(execFile).not.toHaveBeenCalled()
  const inspect = async (result: unknown) => {
    const bridge = pendingWorkspaceBridge()
    const pending = inspectDraft(sender, 'agent', 'project', revision, 'inspect-1', { user: 'untrusted' })
    await bridge.written
    expect(execFile.mock.lastCall![1]).toContain('--inspect-agent-draft-references')
    bridge.reply(result)
    return { result: await pending, payload: bridge.payload() }
  }
  const checked = await inspect({
    status: 'draft_references_checked', capabilities: 'unknown_capability', skills: 'resolved', model: 'local_policy',
    configuredModel: 'outside_allowlist', residentModel: 'not_applicable', runtimePolicy: 'blocked',
    privateReference: 'must not leave main'
  })
  expect(checked.result)
    .toEqual({ status: 'ready', capabilities: 'unknown_capability', skills: 'resolved', model: 'local_policy',
      configuredModel: 'outside_allowlist', residentModel: 'not_applicable', runtimePolicy: 'blocked' })
  expect(checked.payload).toEqual({
    user: session.userId, session_id: session.sessionId, data_scope: 'private',
    action: 'inspect_agent_draft_references', workspace: 'project', agent_id: 'agent',
    expected_revision: revision
  })
  expect((await inspect({ status: 'draft_conflict' })).result).toEqual({ status: 'conflict' })
  expect((await inspect({
    status: 'draft_references_checked', capabilities: 'resolved', skills: 'none', model: 'local_policy',
    configuredModel: 'matches_configuration', residentModel: 'busy', runtimePolicy: 'supported'
  })).result).toMatchObject({ status: 'ready', configuredModel: 'matches_configuration', residentModel: 'busy',
    runtimePolicy: 'supported' })
  for (const capabilities of ['none', 'deny_only', 'always_allowed']) {
    const { result } = await inspect({
      status: 'draft_references_checked', capabilities, skills: 'none', model: 'none',
      configuredModel: 'not_applicable', residentModel: 'not_applicable', runtimePolicy: 'supported'
    })
    if (capabilities === 'always_allowed') expect(result).toEqual({ status: 'unavailable' })
    else expect(result).toMatchObject({ status: 'ready', capabilities })
  }
  for (const runtimePolicy of [undefined, 'always_allowed', { policy: 'private' }]) {
    expect((await inspect({
      status: 'draft_references_checked', capabilities: 'resolved', skills: 'none', model: 'local_policy',
      configuredModel: 'matches_configuration', residentModel: 'busy', runtimePolicy
    })).result).toEqual({ status: 'unavailable' })
  }
  for (const [model, configuredModel, residentModel] of [
    ['verified', 'matches_configuration', 'ready'], ['local_policy', undefined, 'not_applicable'],
    ['local_policy', 'verified', 'not_applicable'], ['none', 'matches_configuration', 'ready'],
    ['local_policy', 'outside_allowlist', 'ready'], ['local_policy', 'matches_configuration', 'not_applicable'],
  ]) {
    expect((await inspect({
      status: 'draft_references_checked', capabilities: 'resolved', skills: 'resolved', model, configuredModel,
      residentModel, runtimePolicy: 'supported'
    })).result).toEqual({ status: 'unavailable' })
  }
  const bridge = pendingWorkspaceBridge()
  const retired = inspectDraft(sender, 'agent', 'project', revision, 'inspect-2')
  await bridge.written
  await expect(inspectDraft(sender, 'agent', 'project', revision, 'inspect-3'))
    .resolves.toEqual({ status: 'unavailable' })
  window.emit('blur')
  expect(bridge.stdin.writableEnded).toBe(true)
  bridge.reply({ status: 'draft_references_checked', capabilities: 'resolved', skills: 'none',
    model: 'local_policy', configuredModel: 'matches_configuration', residentModel: 'ready', runtimePolicy: 'supported' })
  await expect(retired).resolves.toEqual({ status: 'unavailable' })
  expect(spawnSync).not.toHaveBeenCalled()
  expect(showMessageBox).not.toHaveBeenCalled()
})

it('removes only a capability from the exact native-reviewed draft', async () => {
  const { sender, inspectDraft, removeDraftCapability, cancelDraft } = setup()
  const draft = { agentId: 'agent', scope: 'project', revision: 'a'.repeat(64), name: 'Fixture' }
  const saved = { ...draft, revision: 'b'.repeat(64) }
  const target = [draft.agentId, draft.scope, draft.revision, 'remove-1'] as const
  const capabilityId = 'timekeeping_read'
  const preview = { status: 'draft_references_checked', capabilities: 'resolved', skills: 'none',
    model: 'none', configuredModel: 'not_applicable', residentModel: 'not_applicable', runtimePolicy: 'supported',
    draft, removableCapabilities: [capabilityId] }

  const read = pendingWorkspaceBridge()
  const review = inspectDraft(sender, ...target)
  await read.written
  read.reply({ ...preview, privateReference: 'private' })
  await expect(review).resolves.toEqual({
    status: 'ready', capabilities: 'resolved', skills: 'none', model: 'none',
    configuredModel: 'not_applicable', residentModel: 'not_applicable', runtimePolicy: 'supported',
    removableCapabilities: [capabilityId]
  })
  await expect(removeDraftCapability(sender, ...target, 'bad\nlabel')).resolves.toEqual({ status: 'unavailable' })

  for (const rejected of [preview, { ...preview, draft: saved }, { ...preview, removableCapabilities: [capabilityId, capabilityId] }]) {
    const preflight = pendingWorkspaceBridge()
    const refused = removeDraftCapability(sender, ...target, rejected === preview ? 'time_now' : capabilityId)
    await preflight.written
    preflight.reply(rejected)
    await expect(refused).resolves.toEqual({ status: 'unavailable' })
  }
  expect(showMessageBox).not.toHaveBeenCalled()

  showMessageBox.mockResolvedValueOnce({ response: 0 })
  const preflight = pendingWorkspaceBridge()
  const declined = removeDraftCapability(sender, ...target, capabilityId)
  await preflight.written
  preflight.reply(preview)
  await expect(declined).resolves.toEqual({ status: 'cancelled' })
  expect(execFile).toHaveBeenCalledTimes(5)

  for (const replyId of ['time_now', capabilityId]) {
    showMessageBox.mockResolvedValueOnce({ response: 1 })
    const inspection = pendingWorkspaceBridge()
    const save = pendingWorkspaceBridge()
    const operation = removeDraftCapability(sender, ...target, capabilityId)
    await inspection.written
    inspection.reply(preview)
    await save.written
    expect(showMessageBox.mock.lastCall![1]).toMatchObject({
      defaultId: 0, detail: 'Agent: Fixture (agent)\nWorkspace: project\n\nRemove every allow rule for timekeeping_read.'
    })
    expect(execFile.mock.lastCall![1]).toContain('--remove-agent-draft-capability')
    expect(save.payload()).toEqual({
      user: session.userId, session_id: session.sessionId, data_scope: 'private',
      action: 'remove_agent_draft_capability', workspace: draft.scope, agent_id: draft.agentId,
      expected_revision: draft.revision, capability_id: capabilityId
    })
    save.reply({ status: 'draft_capability_removed', draft: saved, capabilityId: replyId })
    await expect(operation).resolves.toEqual(replyId === capabilityId ? { status: 'ready', draft: saved } : { status: 'unavailable' })
  }

  const retired = pendingWorkspaceBridge()
  const pending = removeDraftCapability(sender, ...target, capabilityId)
  await retired.written
  cancelDraft(sender, target[3])
  expect(retired.stdin.writableEnded).toBe(true)
  retired.reply(preview)
  await expect(pending).resolves.toEqual({ status: 'cancelled' })
  expect(showMessageBox).toHaveBeenCalledTimes(3)
})

it('retires draft reference inspection when Settings leaves the originating visit', async () => {
  const { sender, inspectDraft, cancelDraft } = setup()
  const revision = 'a'.repeat(64)
  const bridge = pendingWorkspaceBridge()
  const pending = inspectDraft(sender, 'agent', 'project', revision, 'inspect-1')
  await bridge.written
  cancelDraft(sender, 'unrelated')
  expect(bridge.stdin.writableEnded).toBe(false)
  cancelDraft(sender, 'inspect-1')
  expect(bridge.stdin.writableEnded).toBe(true)
  bridge.reply({ status: 'draft_conflict' })
  await expect(pending).resolves.toEqual({ status: 'unavailable' })
})

it('validates only the exact draft in a live desktop visit and checks its persisted summary', async () => {
  const { sender, window, validateDraft } = setup()
  const revision = 'a'.repeat(64)
  const draft = { agentId: 'agent', scope: 'project', name: 'Fixture', revision: 'b'.repeat(64) }
  const args = [draft.agentId, draft.scope, revision, 'validate-1']
  expect(await validateDraft({ ...sender, senderFrame: {} }, ...args)).toEqual({ status: 'unavailable' })
  expect(spawnSync).not.toHaveBeenCalled()
  for (const [reply, status] of [
    [{ status: 'draft_conflict' }, 'conflict'],
    [{ status: 'draft_validation_blocked' }, 'blocked'],
    [{ status: 'draft_validated', draft: { ...draft, revision } }, 'unavailable'],
    [{ status: 'draft_validated', draft }, 'validated']
  ]) {
    const bridge = pendingWorkspaceBridge()
    const pending = validateDraft(sender, ...args)
    expect(spawnSync).not.toHaveBeenCalled()
    await bridge.written
    expect(bridge.payload()).toEqual({
      user: session.userId, session_id: session.sessionId, data_scope: 'private',
      action: 'validate_agent_draft', agent_id: draft.agentId,
      workspace: draft.scope, expected_revision: revision
    })
    bridge.reply(reply)
    await expect(pending).resolves.toEqual({ status })
  }
  const bridge = pendingWorkspaceBridge()
  const retired = validateDraft(sender, ...args)
  await bridge.written
  await expect(validateDraft(sender, ...args)).resolves.toEqual({ status: 'unavailable' })
  window.emit('blur')
  expect(bridge.stdin.writableEnded).toBe(true)
  bridge.reply({ status: 'draft_validated', draft })
  await expect(retired).resolves.toEqual({ status: 'unavailable' })
  expect(showMessageBox).not.toHaveBeenCalled()
})

it('retires draft validation when Settings leaves the originating visit', async () => {
  const { sender, validateDraft, cancelDraft } = setup()
  const draft = { agentId: 'agent', scope: 'project', name: 'Fixture', revision: 'b'.repeat(64) }
  const bridge = pendingWorkspaceBridge()
  const pending = validateDraft(sender, draft.agentId, draft.scope, 'a'.repeat(64), 'validate-1')
  await bridge.written
  cancelDraft(sender, 'unrelated')
  expect(bridge.stdin.writableEnded).toBe(false)
  cancelDraft(sender, 'validate-1')
  expect(bridge.stdin.writableEnded).toBe(true)
  bridge.reply({ status: 'draft_validated', draft })
  await expect(pending).resolves.toEqual({ status: 'unavailable' })
})

it('approves only the exact validated revision from a current owner confirmation', async () => {
  const { sender, window, approveDraft } = setup()
  const draft = { agentId: 'agent', name: 'Fixture', scope: 'project', revision: 'a'.repeat(64) }
  const saved = { ...draft, revision: 'b'.repeat(64) }
  const args = [draft.agentId, draft.scope, draft.revision, 'request-1']
  spawnSync.mockReturnValue({ status: 0, stdout: JSON.stringify({ status: 'draft_approval_ready', draft }) })
  await expect(approveDraft({ ...sender, senderFrame: {} }, ...args)).resolves.toEqual({ status: 'unavailable' })
  await expect(approveDraft(sender, draft.agentId, draft.scope, saved.revision, 'request-1'))
    .resolves.toEqual({ status: 'unavailable' })
  expect(showMessageBox).not.toHaveBeenCalled()
  showMessageBox.mockResolvedValueOnce({ response: 0 })
  await expect(approveDraft(sender, ...args)).resolves.toEqual({ status: 'cancelled' })
  expect(execFile).not.toHaveBeenCalled()

  showMessageBox.mockResolvedValue({ response: 1 })
  const bridge = pendingWorkspaceBridge()
  const pending = approveDraft(sender, ...args, { user: 'ignored' })
  await bridge.written
  expect(bridge.payload()).toEqual({
    user: session.userId, session_id: session.sessionId, data_scope: 'private',
    action: 'approve_agent_draft', agent_id: draft.agentId, workspace: draft.scope,
    expected_revision: draft.revision
  })
  expect(execFile.mock.lastCall![1]).toContain('--approve-agent')
  expect(showMessageBox.mock.lastCall![1]).toMatchObject({
    defaultId: 0, message: 'Approve this validated agent draft?'
  })
  bridge.reply({ status: 'draft_approved', draft: { ...saved, privateValue: 'withheld' } })
  await expect(pending).resolves.toEqual({ status: 'approved', draft: saved })

  const retiredBridge = pendingWorkspaceBridge()
  const retired = approveDraft(sender, ...args)
  await retiredBridge.written
  window.emit('blur')
  expect(retiredBridge.stdin.writableEnded).toBe(true)
  retiredBridge.reply({ status: 'draft_approved', draft: saved })
  await expect(retired).resolves.toEqual({ status: 'unavailable' })
})

it('requires separate native confirmation before submitting approved activation to Core', async () => {
  const { sender, activateDraft, cancelDraft, contents } = setup()
  const draft = { agentId: 'agent', name: 'Fixture', scope: 'project', revision: 'a'.repeat(64) }
  const args = [draft.agentId, draft.scope, draft.revision, 'request-1']
  spawnSync.mockReturnValueOnce({ status: 0, stdout: JSON.stringify({ status: 'draft_approval_ready', draft }) })
  await expect(activateDraft(sender, ...args)).resolves.toEqual({ status: 'unavailable' })
  expect(showMessageBox).not.toHaveBeenCalled()
  spawnSync.mockReturnValue({ status: 0, stdout: JSON.stringify({ status: 'draft_activation_ready', draft }) })
  showMessageBox.mockResolvedValueOnce({ response: 1 })
  const stale = activateDraft(sender, ...args)
  contents.emit('did-start-navigation', { isMainFrame: true })
  await expect(stale).resolves.toEqual({ status: 'cancelled' })
  expect(execFile).not.toHaveBeenCalled()
  showMessageBox.mockResolvedValueOnce({ response: 1 })
  const departedSettings = activateDraft(sender, ...args)
  cancelDraft(sender, 'request-1')
  await expect(departedSettings).resolves.toEqual({ status: 'cancelled' })
  expect(execFile).not.toHaveBeenCalled()
  const bridge = pendingWorkspaceBridge()
  showMessageBox.mockResolvedValueOnce({ response: 1 })
  const pending = activateDraft(sender, ...args)
  await bridge.written
  cancelDraft(sender, 'different-request')
  cancelDraft({ ...sender, senderFrame: {} }, 'request-1')
  expect(bridge.stdin.writableEnded).toBe(false)
  expect(showMessageBox.mock.lastCall![1]).toMatchObject({
    message: 'Activate this approved agent?', defaultId: 0
  })
  expect(execFile.mock.lastCall![1]).toContain('--activate-agent')
  expect(bridge.payload()).toMatchObject({
    action: 'activate_agent_draft', user: session.userId, agent_id: draft.agentId,
    workspace: draft.scope, expected_revision: draft.revision
  })
  bridge.reply({ status: 'activated', details: 'private' })
  await expect(pending).resolves.toEqual({ status: 'activated' })
})

it.each([
  ['resumeAgent', 'paused', 'revoked', 'Resume this paused agent?', '--resume-agent', 'resume_agent'],
  ['reapproveAgent', 'revoked', 'paused', 'Approve this revoked agent again?', '--reapprove-agent', 'reapprove_agent']
] as const)('requires a new native decision for %s', async (channel, lifecycle, otherState, message, flag, action) => {
  const server = setup()
  const { sender, cancelDraft } = server
  const change = server[channel]
  const agent = { agentId: 'agent', name: 'Fixture', scope: 'project', revision: 'a'.repeat(64) }
  const listed = (lifecycle: string) => ({ status: 0, stdout: JSON.stringify({
    status: 'ready', definitionsAvailable: true, workspaces: [{ scope: 'project', allowed: true }],
    monitorCandidates: [], memoryAgents: [], agentRevisions: [{ ...agent, lifecycle }]
  }) })
  const args = [agent.agentId, agent.scope, agent.revision, 'recover-1']
  spawnSync.mockReturnValue(listed(otherState))
  await expect(change(sender, ...args)).resolves.toEqual({ status: 'conflict' })
  expect(showMessageBox).not.toHaveBeenCalled()

  spawnSync.mockReturnValue(listed(lifecycle))
  showMessageBox.mockResolvedValueOnce({ response: 1 })
  const retired = change(sender, ...args)
  cancelDraft(sender, 'recover-1')
  await expect(retired).resolves.toEqual({ status: 'cancelled' })
  expect(execFile).not.toHaveBeenCalled()

  showMessageBox.mockResolvedValueOnce({ response: 1 })
  const bridge = pendingWorkspaceBridge()
  const pending = change(sender, ...args)
  await bridge.written
  expect(showMessageBox.mock.lastCall![1]).toMatchObject({ message, defaultId: 0 })
  expect(execFile.mock.lastCall![1]).toContain(flag)
  expect(bridge.payload()).toMatchObject({
    action, user: session.userId, agent_id: agent.agentId,
    workspace: agent.scope, expected_revision: agent.revision
  })
  if (lifecycle === 'paused') {
    bridge.reply({ status: 'activated' })
    await expect(pending).resolves.toEqual({ status: 'resumed' })
  } else {
    const draft = { ...agent, revision: 'b'.repeat(64) }
    bridge.reply({ status: 'draft_approved', draft })
    await expect(pending).resolves.toEqual({ status: 'approved', draft })
  }
})

it('binds paused or revoked authority to the current owner and exact reviewed state', async () => {
  const { sender, cancelDraft, restrictAgent } = setup()
  const agent = { agentId: 'agent', name: 'Fixture', scope: 'project', revision: 'a'.repeat(64), lifecycle: 'active' }
  const args = [agent.agentId, agent.scope, agent.revision, 'restriction-1']
  spawnSync.mockReturnValue({ status: 0, stdout: JSON.stringify({
    status: 'ready', definitionsAvailable: true, workspaces: [{ scope: agent.scope, allowed: true }],
    monitorCandidates: [], memoryAgents: [], agentRevisions: [agent]
  }) })
  expect(restrictAgent(sender, ...args, 'resume')).toEqual({ status: 'unavailable' })
  await expect(restrictAgent({ ...sender, senderFrame: {} }, ...args, 'pause'))
    .resolves.toEqual({ status: 'unavailable' })
  await expect(restrictAgent(sender, agent.agentId, agent.scope, 'b'.repeat(64), 'restriction-1', 'pause'))
    .resolves.toEqual({ status: 'conflict' })
  expect(showMessageBox).not.toHaveBeenCalled()
  showMessageBox.mockResolvedValue({ response: 1 })
  const revoked = pendingWorkspaceBridge()
  const pending = restrictAgent(sender, ...args, 'revoke')
  await revoked.written
  expect(showMessageBox.mock.lastCall![1]).toMatchObject({ message: 'Revoke approval for this agent?', defaultId: 0 })
  expect(execFile.mock.lastCall![1]).toContain('--restrict-agent')
  expect(revoked.payload()).toMatchObject({
    user: session.userId, action: 'restrict_agent', workspace: agent.scope,
    agent_id: agent.agentId, expected_revision: agent.revision, restriction: 'revoke'
  })
  revoked.reply({ status: 'revoked' })
  await expect(pending).resolves.toEqual({ status: 'revoked' })
  const paused = pendingWorkspaceBridge()
  const retired = restrictAgent(sender, ...args, 'pause')
  await paused.written
  cancelDraft(sender, 'restriction-1')
  expect(paused.stdin.writableEnded).toBe(true)
  paused.reply({ status: 'paused' })
  await expect(retired).resolves.toEqual({ status: 'unavailable' })
})

it('lists only sanitized disabled MCP drafts for the current main-frame workspace visit', async () => {
  const { sender, window, listMcpDrafts } = setup()
  await expect(listMcpDrafts({ ...sender, senderFrame: {} }, 'project')).resolves.toEqual({ status: 'unavailable' })
  await expect(listMcpDrafts(sender, '../project')).resolves.toEqual({ status: 'unavailable' })
  expect(spawnSync).not.toHaveBeenCalled()
  expect(execFile).not.toHaveBeenCalled()
  stubMcpDraftList([{ ...httpDraft, endpoint: 'synthetic-private' }])
  await expect(listMcpDrafts(sender, 'project', { user: 'ignored' })).resolves.toEqual({
    status: 'ready', visit: 1, drafts: [{ serverId: 'saved-draft', transport: 'http' }]
  })
  expect(execFile.mock.lastCall![1]).toContain('--list-mcp-drafts')
  const bridge = pendingWorkspaceBridge()
  const pending = listMcpDrafts(sender, 'project')
  await bridge.written
  expect(bridge.payload()).toEqual({
    user: session.userId, session_id: session.sessionId, data_scope: 'private',
    action: 'list_mcp_drafts', workspace: 'project'
  })
  window.emit('hide')
  expect(execFile.mock.lastCall![2].signal.aborted).toBe(true)
  bridge.reply({ status: 'mcp_drafts_ready', drafts: [httpDraft] })
  await expect(pending).resolves.toEqual({ status: 'unavailable' })
  expect(showMessageBox).not.toHaveBeenCalled()
})

function stubMcpDraftList(drafts: unknown[]) {
  execFile.mockImplementation((_command, args, _options, done) => {
    expect(args).toContain('--list-mcp-drafts')
    const stdin = new PassThrough()
    stdin.once('data', () => queueMicrotask(() => {
      done(null, JSON.stringify({ status: 'mcp_drafts_ready', drafts }))
    }))
    return { stdin, kill: vi.fn() }
  })
}

function pendingWorkspaceBridge() {
  const stdin = new PassThrough()
  const kill = vi.fn()
  let sent = ''
  let reply: (error: Error | null, output: string) => void
  stdin.on('data', chunk => { sent += chunk.toString() })
  const written = new Promise<void>(resolve => stdin.once('data', () => resolve()))
  execFile.mockImplementationOnce((_command, _args, _options, done) => {
    reply = done
    return { stdin, kill }
  })
  return {
    stdin, written, kill,
    payload: () => JSON.parse(sent),
    reply: (result: unknown) => reply(null, JSON.stringify(result))
  }
}

it('retires a superseded MCP inventory without clearing the next visit', async () => {
  const { sender, window, listMcpDrafts } = setup()
  const retired = pendingWorkspaceBridge()
  const previous = listMcpDrafts(sender, 'project')
  const oldSignal = execFile.mock.lastCall![2].signal
  const current = pendingWorkspaceBridge()
  const next = listMcpDrafts(sender, 'other-project')
  const nextSignal = execFile.mock.lastCall![2].signal
  expect(oldSignal.aborted).toBe(true)
  expect(nextSignal.aborted).toBe(false)
  retired.reply({ status: 'mcp_drafts_ready', drafts: [httpDraft] })
  await expect(previous).resolves.toEqual({ status: 'unavailable' })
  window.emit('blur')
  expect(nextSignal.aborted).toBe(true)
  current.reply({ status: 'mcp_drafts_ready', drafts: [] })
  await expect(next).resolves.toEqual({ status: 'unavailable' })
})

it('reads only projected run summaries for the focused authenticated owner', async () => {
  const { sender, listAgentRuns } = setup()
  const id = '1606c915-2480-493f-9e16-8f53f528b161'
  const unavailable = { status: 'unavailable' }
  await expect(listAgentRuns({ ...sender, senderFrame: {} }, id, 'agent', 'project'))
    .resolves.toEqual(unavailable)
  await expect(listAgentRuns(sender, id, 'agent', '../project')).resolves.toEqual(unavailable)
  expect(execFile).not.toHaveBeenCalled()
  const read = async (runs: unknown) => {
    const bridge = pendingWorkspaceBridge()
    const pending = listAgentRuns(sender, id, 'agent', 'project', { user: 'untrusted' })
    await bridge.written
    expect(bridge.payload()).toEqual({
      user: session.userId, session_id: session.sessionId, data_scope: 'private',
      action: 'list_agent_runs', workspace: 'project', agent_id: 'agent'
    })
    expect(execFile.mock.lastCall![1]).toContain('--list-agent-runs')
    bridge.reply({ status: 'agent_runs_ready', runs })
    return pending
  }
  const previousSummary = { runId: 'a'.repeat(32), status: 'interrupted', durationMs: null, agentVersion: 3 }
  const summary = { ...previousSummary, linkedActionCount: 2, actionOutcomes: ['verified', null] }
  await expect(read([{ ...summary, transcript: 'private synthetic input', actionIds: ['private-action'] }]))
    .resolves.toEqual({ status: 'ready', runs: [summary] })
  const legacy = { ...summary, linkedActionCount: null, actionOutcomes: null }
  await expect(read([legacy])).resolves.toEqual({ status: 'ready', runs: [legacy] })
  await expect(read([previousSummary])).resolves.toEqual({ status: 'ready', runs: [legacy] })
  await expect(read([{ ...previousSummary, linkedActionCount: 2 }]))
    .resolves.toEqual({ status: 'ready', runs: [{ ...summary, actionOutcomes: null }] })
  await expect(read([])).resolves.toEqual({ status: 'ready', runs: [] })
  for (const invalid of [
    null, [null], [summary, summary], [{ ...summary, durationMs: 10 }],
    [{ ...summary, status: 'verified' }], [{ ...summary, agentVersion: 0 }], Array(11).fill(summary),
    [{ ...summary, linkedActionCount: -1 }], [{ ...summary, linkedActionCount: 1.5 }],
    [{ ...summary, linkedActionCount: '2' }], [{ ...summary, actionOutcomes: ['verified'] }],
    [{ ...summary, actionOutcomes: ['verified', 'private synthetic input'] }],
    [{ ...summary, linkedActionCount: 65, actionOutcomes: Array(65).fill(null) }]
  ]) {
    await expect(read(invalid)).resolves.toEqual(unavailable)
  }
})

it.each(['blur', 'hide', 'navigation', 'cancel'] as const)('withholds run history after %s', async (retirement) => {
  const { sender, window, contents, listAgentRuns, cancelAgentRunHistory } = setup()
  const id = '1606c915-2480-493f-9e16-8f53f528b161'
  const bridge = pendingWorkspaceBridge()
  const pending = listAgentRuns(sender, id, 'agent', 'project')
  await bridge.written
  const { signal } = execFile.mock.lastCall![2] as { signal: AbortSignal }
  cancelAgentRunHistory(sender, 'wrong-id')
  expect(signal.aborted).toBe(false)
  if (retirement === 'cancel') cancelAgentRunHistory(sender, id)
  else if (retirement === 'navigation') contents.emit('did-start-navigation', { isMainFrame: true })
  else window.emit(retirement)
  expect(signal.aborted).toBe(true)
  bridge.reply({ status: 'agent_runs_ready', runs: [] })
  await expect(pending).resolves.toEqual({ status: 'unavailable' })
})

it('inspects only a selected saved HTTP draft with the private main-process revision', async () => {
  const { sender, listMcpDrafts, reviewMcpCatalog } = setup()
  const unavailable = { status: 'unavailable' }
  await expect(reviewMcpCatalog(sender, 'project', 'saved-draft', 0, 1)).resolves.toEqual(unavailable)
  stubMcpDraftList([httpDraft, { serverId: 'local-command', transport: 'stdio' }])
  await listMcpDrafts(sender, 'project')
  await listMcpDrafts(sender, 'project')
  execFile.mockClear()
  await expect(reviewMcpCatalog(sender, 'project', 'saved-draft', 1, 1)).resolves.toEqual(unavailable)
  await expect(reviewMcpCatalog(sender, 'project', 'local-command', 2, 1)).resolves.toEqual(unavailable)
  await expect(reviewMcpCatalog(sender, 'other', 'saved-draft', 2, 1)).resolves.toEqual(unavailable)
  await expect(reviewMcpCatalog({ ...sender, senderFrame: {} }, 'project', 'saved-draft', 2, 1)).resolves.toEqual(unavailable)
  expect(execFile).not.toHaveBeenCalled()
  const bridge = pendingWorkspaceBridge()
  const pending = reviewMcpCatalog(sender, 'project', 'saved-draft', 2, 1, { user: 'ignored' })
  expect(bridge.payload()).toEqual({
    user: session.userId, session_id: session.sessionId, data_scope: 'private',
    action: 'review_mcp_catalog', workspace: 'project', server_id: 'saved-draft', draft_revision: httpDraft.revision
  })
  await expect(reviewMcpCatalog(sender, 'project', 'saved-draft', 2, 2)).resolves.toEqual(unavailable)
  bridge.reply({ status: 'mcp_catalog_ready', tools: ['sample.tool'], rejected: 1, schema: 'private' })
  await expect(pending).resolves.toEqual({ status: 'ready', tools: ['sample.tool'], rejected: 1 })
})

it('confirms and saves only the exact listed disabled HTTP draft', async () => {
  const { sender, listMcpDrafts, replaceMcpEndpoint, reviewMcpCatalog } = setup()
  const unavailable = { status: 'unavailable' }
  const endpoint = 'https://[::1]:19082/catalog'
  stubMcpDraftList([httpDraft, { serverId: 'local-command', transport: 'stdio' }])
  const previous = await listMcpDrafts(sender, 'project') as { visit: number }
  const current = await listMcpDrafts(sender, 'project') as { visit: number }
  execFile.mockClear()
  const edit = (...args: unknown[]) => replaceMcpEndpoint(sender, 'project', httpDraft.serverId, ...args)
  await expect(edit(previous.visit, 1, endpoint)).resolves.toEqual(unavailable)
  await expect(replaceMcpEndpoint(sender, 'project', 'local-command', current.visit, 1, endpoint))
    .resolves.toEqual(unavailable)
  await expect(replaceMcpEndpoint({ ...sender, senderFrame: {} }, 'project', httpDraft.serverId, current.visit, 1, endpoint))
    .resolves.toEqual(unavailable)
  for (const invalid of ['http://localhost/mcp', 'https://[::1]/mcp?private=data', 'http://127.0.0.1/../mcp']) {
    await expect(edit(current.visit, 1, invalid)).resolves.toEqual({ status: 'invalid' })
  }
  expect(showMessageBox).not.toHaveBeenCalled()
  showMessageBox.mockResolvedValueOnce({ response: 0 })
  await expect(edit(current.visit, 1, endpoint)).resolves.toEqual({ status: 'cancelled' })
  expect(execFile).not.toHaveBeenCalled()

  showMessageBox.mockResolvedValueOnce({ response: 1 })
  const bridge = pendingWorkspaceBridge()
  const pending = edit(current.visit, 2, endpoint)
  await bridge.written
  expect(showMessageBox.mock.lastCall![1]).toMatchObject({
    defaultId: 0, cancelId: 0, detail: expect.stringContaining(endpoint)
  })
  expect(execFile.mock.lastCall![1]).toContain('--replace-mcp-endpoint')
  expect(bridge.payload()).toEqual({
    user: session.userId, session_id: session.sessionId, data_scope: 'private',
    action: 'replace_mcp_endpoint', workspace: 'project', server_id: httpDraft.serverId,
    draft_revision: httpDraft.revision, endpoint
  })
  await expect(reviewMcpCatalog(sender, 'project', httpDraft.serverId, current.visit, 3)).resolves.toEqual(unavailable)
  bridge.reply({ status: 'mcp_draft_saved', endpoint: 'private fixture' })
  await expect(pending).resolves.toEqual({ status: 'saved' })
  await expect(edit(current.visit, 3, endpoint)).resolves.toEqual(unavailable)
})

it('retires a disabled MCP edit before and after native dispatch', async () => {
  const { sender, window, listMcpDrafts, replaceMcpEndpoint, cancelMcpDraftOperation } = setup()
  stubMcpDraftList([httpDraft])
  const first = await listMcpDrafts(sender, 'project') as { visit: number }
  execFile.mockClear()
  const edit = (visit: number, requestId: number) =>
    replaceMcpEndpoint(sender, 'project', httpDraft.serverId, visit, requestId, 'http://127.0.0.1/mcp')

  showMessageBox.mockResolvedValueOnce({ response: 1 })
  const cancelled = edit(first.visit, 1)
  cancelMcpDraftOperation(sender, 1)
  await expect(cancelled).resolves.toEqual({ status: 'cancelled' })
  expect(execFile).not.toHaveBeenCalled()

  const current = await listMcpDrafts(sender, 'project') as { visit: number }
  showMessageBox.mockResolvedValueOnce({ response: 1 })
  const bridge = pendingWorkspaceBridge()
  const inFlight = edit(current.visit, 2)
  await bridge.written
  cancelMcpDraftOperation(sender, 1)
  expect(bridge.stdin.writableEnded).toBe(false)
  window.emit('blur')
  expect(bridge.stdin.writableEnded).toBe(true)
  bridge.reply({ status: 'mcp_draft_saved' })
  await expect(inFlight).resolves.toEqual({ status: 'unavailable' })
})

it('confirms a new disabled MCP draft only from the current workspace inventory', async () => {
  const { sender, listMcpDrafts, createMcpDraft } = setup()
  const endpoint = 'http://127.0.0.1:19082/catalog'
  const stdio = { serverId: 'old-command', transport: 'stdio' }
  stubMcpDraftList([stdio])
  const old = await listMcpDrafts(sender, 'project') as { visit: number }
  const { visit } = await listMcpDrafts(sender, 'project') as { visit: number }
  execFile.mockClear()
  const create = (id: string, address = endpoint) => createMcpDraft(sender, 'project', id, visit, 1, address)
  await expect(createMcpDraft(sender, 'project', 'fresh-draft', old.visit, 1, endpoint))
    .resolves.toEqual({ status: 'unavailable' })
  await expect(createMcpDraft(sender, 'other', 'fresh-draft', visit, 1, endpoint))
    .resolves.toEqual({ status: 'unavailable' })
  await expect(create(stdio.serverId)).resolves.toEqual({ status: 'conflict' })
  await expect(create('fresh-draft\n')).resolves.toEqual({ status: 'invalid' })
  await expect(create('fresh-draft', 'http://localhost/catalog')).resolves.toEqual({ status: 'invalid' })
  expect(showMessageBox).not.toHaveBeenCalled()
  showMessageBox.mockResolvedValueOnce({ response: 0 })
  await expect(create('fresh-draft')).resolves.toEqual({ status: 'cancelled' })
  expect(execFile).not.toHaveBeenCalled()

  showMessageBox.mockResolvedValueOnce({ response: 1 })
  const bridge = pendingWorkspaceBridge()
  const saving = create('fresh-draft')
  await bridge.written
  expect(showMessageBox.mock.lastCall![1]).toMatchObject({
    defaultId: 0, cancelId: 0, buttons: ['Cancel', 'Create draft'],
    detail: expect.stringContaining(`Server: fresh-draft\nWorkspace: project\n\nNew address: ${endpoint}`)
  })
  expect(execFile.mock.lastCall![1]).toContain('--create-mcp-draft')
  expect(bridge.payload()).toEqual({
    user: session.userId, session_id: session.sessionId, data_scope: 'private',
    action: 'create_mcp_draft', workspace: 'project', server_id: 'fresh-draft', endpoint
  })
  await expect(create('second-draft')).resolves.toEqual({ status: 'unavailable' })
  bridge.reply({ status: 'mcp_draft_saved' })
  await expect(saving).resolves.toEqual({ status: 'saved' })
  await expect(create('second-draft')).resolves.toEqual({ status: 'unavailable' })
})

it.each(['blur', 'hide', 'cancel'] as const)('retires catalog reads on %s and withholds late replies', async (retirement) => {
  const { sender, window, listMcpDrafts, reviewMcpCatalog, cancelMcpDraftOperation } = setup()
  stubMcpDraftList([httpDraft])
  await listMcpDrafts(sender, 'project')
  const bridge = pendingWorkspaceBridge()
  const pending = reviewMcpCatalog(sender, 'project', 'saved-draft', 1, 2)
  cancelMcpDraftOperation(sender, 1)
  expect(bridge.stdin.writableEnded).toBe(false)
  if (retirement === 'cancel') cancelMcpDraftOperation(sender, 2)
  else window.emit(retirement)
  expect(bridge.stdin.writableEnded).toBe(true)
  bridge.reply({ status: 'mcp_catalog_ready', tools: ['late_tool'], rejected: 0 })
  await expect(pending).resolves.toEqual({ status: 'unavailable' })
})

it('rejects ambiguous tool names and invalid projected counts', async () => {
  const { sender, listMcpDrafts, reviewMcpCatalog } = setup()
  stubMcpDraftList([httpDraft])
  await listMcpDrafts(sender, 'project')
  for (const result of [
    { tools: ['duplicate', 'duplicate'], rejected: 0 },
    { tools: ['tool\n'], rejected: 0 },
    { tools: ['tool'], rejected: 512 }
  ]) {
    const bridge = pendingWorkspaceBridge()
    const pending = reviewMcpCatalog(sender, 'project', 'saved-draft', 1, 1)
    bridge.reply({ status: 'mcp_catalog_ready', ...result })
    await expect(pending).resolves.toEqual({ status: 'unavailable' })
  }
})

it('withholds an ambiguous MCP draft list', async () => {
  const { sender, listMcpDrafts } = setup()
  const row = { serverId: 'saved-draft', transport: 'stdio' }
  stubMcpDraftList([row, row])
  await expect(listMcpDrafts(sender, 'project')).resolves.toEqual({ status: 'unavailable' })
})

it('rejects workspace and monitoring actions from an unfocused owner window', async () => {
  const { window, sender, change, register, changeMonitoring } = setup()
  window.isFocused = () => false
  const workspace = await change(sender, 'fixture', true)
  const monitor = await register(sender, 'fixture-agent', false)
  const permission = await changeMonitoring(sender, true)

  expect({ workspace, monitor, permission }).toEqual({
    workspace: { status: 'unavailable' },
    monitor: 'unavailable',
    permission: { status: 'unavailable' }
  })
  expect(showMessageBox).not.toHaveBeenCalled()
  expect(spawnSync).not.toHaveBeenCalled()
})

it('changes the exact workspace after native confirmation for the authenticated owner', async () => {
  const { sender, change } = setup()
  showMessageBox.mockResolvedValue({ response: 1 })
  const workspaces = [{ scope: 'fixture-workspace', allowed: true }]
  const reply = { status: 'ready', definitionsAvailable: true, workspaces, monitorCandidates: [], memoryAgents: [] }
  spawnSync.mockReturnValue({ status: 0, stdout: JSON.stringify(reply) })
  await expect(change(sender, 'fixture-workspace', true, { user: 'fixture-other' }))
    .resolves.toEqual(reply)
  expect(showMessageBox.mock.calls[0][1]).toMatchObject({ message: 'Allow for workspace fixture-workspace?', defaultId: 0 })
  expect(JSON.parse(spawnSync.mock.calls[0][2].input)).toEqual({
    user: session.userId, session_id: session.sessionId, data_scope: 'private',
    action: 'set', workspace: 'fixture-workspace', allowed: true
  })
})

it('rejects untrusted frames, another window and invalid inputs before confirmation', async () => {
  const { sender, frame, list, change } = setup()
  expect(list({ ...sender, sender: {} })).toEqual({ status: 'unavailable' })
  await expect(change({ ...sender, senderFrame: { ...frame } }, 'fixture', true)).resolves.toEqual({ status: 'unavailable' })
  await expect(change(sender, 'fixture\n', true)).resolves.toEqual({ status: 'unavailable' })
  await expect(change(sender, 'fixture', 'true')).resolves.toEqual({ status: 'unavailable' })
  frame.url = 'https://example.invalid/index.html'
  expect(list(sender)).toEqual({ status: 'unavailable' })
  expect(showMessageBox).not.toHaveBeenCalled()
  expect(spawnSync).not.toHaveBeenCalled()
})

it('never changes access after cancellation or main-frame navigation', async () => {
  const { sender, contents, change } = setup()
  showMessageBox.mockResolvedValueOnce({ response: 0 })
  await expect(change(sender, 'fixture', false)).resolves.toEqual({ status: 'cancelled' })
  showMessageBox.mockResolvedValueOnce({ response: 1 })
  const approved = change(sender, 'fixture', true)
  contents.emit('did-start-navigation', { isMainFrame: true })
  await expect(approved).resolves.toEqual({ status: 'cancelled' })
  expect(spawnSync).not.toHaveBeenCalled()
})

const monitorCandidate = {
  agentId: 'fixture-agent', name: 'Fixture', scope: 'fixture-workspace', digest: 'a'.repeat(64), intervalSeconds: 3600
}
const preview = {
  status: 'ready', definitionsAvailable: true,
  workspaces: [{ scope: monitorCandidate.scope, allowed: true }], monitorCandidates: [monitorCandidate],
  memoryAgents: []
}

it('confirms a fresh owner monitor preview and submits only the exact reviewed definition', async () => {
  const { sender, register, list } = setup()
  spawnSync.mockReturnValueOnce({ status: 0, stdout: JSON.stringify(preview) })
  const listed = list(sender)
  expect(listed).toMatchObject({ monitorCandidates: [{ agentId: monitorCandidate.agentId }] })
  expect(JSON.stringify(listed)).not.toContain(monitorCandidate.digest)
  spawnSync.mockReturnValueOnce({ status: 0, stdout: JSON.stringify(preview) })
    .mockReturnValueOnce({ status: 0, stdout: JSON.stringify({ status: 'scheduled' }) })
  showMessageBox.mockResolvedValue({ response: 1 })
  await expect(register(sender, 'fixture-agent', false, { interval_seconds: 60 })).resolves.toBe('scheduled')
  expect(showMessageBox.mock.calls[0][1]).toMatchObject({ message: 'Schedule Fixture to run hourly?', defaultId: 0 })
  expect(JSON.parse(spawnSync.mock.lastCall![2].input)).toEqual({
    user: session.userId, session_id: session.sessionId, data_scope: 'private',
    action: 'register_monitor', agent_id: 'fixture-agent', confirmed_digest: monitorCandidate.digest, interval_seconds: 3600
  })
})

it('drops a monitor confirmation from a visit that ended while its dialog was open', async () => {
  const { sender, register, window } = setup()
  spawnSync.mockReturnValueOnce({ status: 0, stdout: JSON.stringify(preview) })
  showMessageBox.mockResolvedValue({ response: 1 })
  const pending = register(sender, 'fixture-agent', false)
  window.emit('hide')
  await expect(pending).resolves.toBe('cancelled')
  expect(spawnSync).toHaveBeenCalledTimes(1)
})

it('matches the requested monitor operation and keeps the paused revision in main', async () => {
  const { sender, register, list } = setup()
  const resume = '8993fab2-df86-4ab3-9552-1984b125c89a:' + 'b'.repeat(64)
  const paused = { ...preview, monitorCandidates: [{ ...monitorCandidate, resume }] }
  const reply = { status: 0, stdout: JSON.stringify(paused) }
  spawnSync.mockReturnValue(reply)
  const listed = list(sender)
  expect(listed).toMatchObject({ monitorCandidates: [{ agentId: monitorCandidate.agentId, paused: true }] })
  expect(JSON.stringify(listed)).not.toContain(resume)
  await expect(register(sender, monitorCandidate.agentId, false)).resolves.toBe('unavailable')
  expect(showMessageBox).not.toHaveBeenCalled()
  spawnSync.mockReturnValueOnce(reply)
    .mockReturnValueOnce({ status: 0, stdout: '{"status":"resumed"}' })
  showMessageBox.mockResolvedValue({ response: 1 })
  await expect(register(sender, monitorCandidate.agentId, true)).resolves.toBe('resumed')
  expect(showMessageBox.mock.lastCall![1]).toMatchObject({
    message: 'Resume hourly monitoring for Fixture?', defaultId: 0
  })
  expect(JSON.parse(spawnSync.mock.lastCall![2].input)).toMatchObject({
    action: 'resume_monitor', confirmed_schedule: resume
  })
})

it('refuses private note access while the desktop is unfocused', async () => {
  const { sender, getNote, setNote, window } = setup()
  const note = 'Synthetic project note'
  const revision = 'a'.repeat(64)
  const reply = { status: 'note_ready', note, revision }

  window.isFocused = () => false
  expect(getNote(sender, 'fixture-agent', 'fixture', 'note-read')).toEqual({ status: 'unavailable' })
  await expect(setNote(sender, 'fixture-agent', 'fixture', '', revision, 'note-edit'))
    .resolves.toEqual({ status: 'unavailable' })
  expect(spawnSync).not.toHaveBeenCalled()
  expect(execFile).not.toHaveBeenCalled()
  expect(showMessageBox).not.toHaveBeenCalled()

  window.isFocused = () => true
  const bridge = pendingWorkspaceBridge()
  const pending = getNote(sender, 'fixture-agent', 'fixture', 'note-read')
  await bridge.written
  expect(execFile.mock.lastCall![1]).toContain('--get-agent-note')
  window.emit('blur')
  expect(bridge.stdin.writableEnded).toBe(true)

  const current = pendingWorkspaceBridge()
  const fresh = getNote(sender, 'fixture-agent', 'fixture', 'fresh-note-read')
  bridge.reply(reply)
  await expect(pending).resolves.toEqual({ status: 'unavailable' })
  current.reply(reply)
  await expect(fresh).resolves.toEqual({ status: 'ready', note, revision })
})

it('binds a private memory change to the current owner, scope, note and revision', async () => {
  const { sender, getNote, setNote, window } = setup()
  const note = 'Synthetic project note'
  const revision = 'a'.repeat(64)
  const initial = { status: 'note_ready', note: '', revision: null }
  const updated = { status: 'note_ready', note, revision }
  expect(getNote({ ...sender, sender: {} }, 'fixture-agent', 'fixture', 'note-read')).toEqual({ status: 'unavailable' })
  expect(getNote(sender, 'fixture-agent', 'fixture')).toEqual({ status: 'unavailable' })
  const staleRevision = pendingWorkspaceBridge()
  const stale = setNote(sender, 'fixture-agent', 'fixture', note, revision, 'note-edit-1')
  staleRevision.reply(initial)
  await expect(stale).resolves.toEqual({ status: 'unavailable' })
  expect(showMessageBox).not.toHaveBeenCalled()
  showMessageBox.mockImplementationOnce(async () => {
    window.emit('hide')
    return { response: 1 }
  })
  const retiredRead = pendingWorkspaceBridge()
  const cancelled = setNote(sender, 'fixture-agent', 'fixture', note, null, 'note-edit-2')
  retiredRead.reply(initial)
  await expect(cancelled).resolves.toEqual({ status: 'cancelled' })
  expect(execFile).toHaveBeenCalledTimes(2)

  showMessageBox.mockImplementation(async () => {
    window.emit('blur')
    return { response: 1 }
  })
  const source = pendingWorkspaceBridge()
  const saved = pendingWorkspaceBridge()
  const change = setNote(sender, 'fixture-agent', 'fixture', note, null, 'note-edit-3', { user: 'fixture-other' })
  source.reply(initial)
  await saved.written
  expect(showMessageBox.mock.lastCall![1]).toMatchObject({
    detail: `Workspace: fixture\n\n${note}`, defaultId: 0
  })
  expect(execFile.mock.lastCall![1]).toContain('--set-agent-note')
  expect(saved.payload()).toEqual({
    user: session.userId, session_id: session.sessionId, data_scope: 'private',
    action: 'set_agent_note', agent_id: 'fixture-agent', workspace: 'fixture', note, expected_revision: null
  })
  saved.reply(updated)
  await expect(change).resolves.toEqual({ status: 'ready', note, revision })

  const current = pendingWorkspaceBridge()
  const abandonedWrite = pendingWorkspaceBridge()
  const abandoned = setNote(sender, 'fixture-agent', 'fixture', '', revision, 'note-edit-4')
  current.reply(updated)
  await abandonedWrite.written
  window.emit('blur')
  expect(abandonedWrite.stdin.writableEnded).toBe(true)
  abandonedWrite.reply(initial)
  await expect(abandoned).resolves.toEqual({ status: 'unavailable' })
})

it('retires the private note worker and confirmation when Settings leaves their visit', async () => {
  const { sender, getNote, setNote, cancelDraft } = setup()
  const initial = { status: 'note_ready', note: '', revision: null }
  const oldRead = pendingWorkspaceBridge()
  const reading = getNote(sender, 'fixture-agent', 'fixture', 'note-read')
  await oldRead.written
  cancelDraft(sender, 'unrelated')
  expect(oldRead.stdin.writableEnded).toBe(false)
  cancelDraft(sender, 'note-read')
  expect(oldRead.stdin.writableEnded).toBe(true)
  oldRead.reply(initial)
  await expect(reading).resolves.toEqual({ status: 'unavailable' })

  showMessageBox.mockImplementationOnce(async () => {
    cancelDraft(sender, 'note-edit')
    return { response: 1 }
  })
  const preflight = pendingWorkspaceBridge()
  const edited = setNote(sender, 'fixture-agent', 'fixture', 'Synthetic note', null, 'note-edit')
  preflight.reply(initial)
  await expect(edited).resolves.toEqual({ status: 'cancelled' })
  expect(execFile).toHaveBeenCalledTimes(2)
})

it('withholds a private note write receipt that does not match the confirmed note', async () => {
  const { sender, setNote } = setup()
  showMessageBox.mockResolvedValue({ response: 1 })
  const preflight = pendingWorkspaceBridge()
  const write = pendingWorkspaceBridge()
  const pending = setNote(sender, 'fixture-agent', 'fixture', 'Confirmed note', null, 'note-edit')
  preflight.reply({ status: 'note_ready', note: '', revision: null })
  await write.written
  write.reply({ status: 'note_ready', note: 'Different note', revision: 'a'.repeat(64) })
  await expect(pending).resolves.toEqual({ status: 'unavailable' })
})

function monitoringReply(expiresAt: string | null, paused = false) {
  return { status: 0, stdout: JSON.stringify({ status: 'monitoring_ready', monitoring: { expiresAt, paused } }) }
}

it('saves scheduled monitoring only after native owner confirmation and returns the expiry', async () => {
  const { sender, monitoring, changeMonitoring } = setup()
  expect(monitoring({ ...sender, sender: {} })).toEqual({ status: 'unavailable' })
  const expiry = '2026-11-26T04:00:00+00:00'
  spawnSync.mockReturnValueOnce(monitoringReply(null)).mockReturnValueOnce(monitoringReply(expiry))
  showMessageBox.mockResolvedValue({ response: 1 })
  await expect(changeMonitoring(sender, true, { owner: 'other', hours: 72 }))
    .resolves.toEqual({ status: 'ready', expiresAt: expiry, paused: false })
  expect(showMessageBox.mock.calls[0][1]).toMatchObject({
    message: 'Allow scheduled monitoring for 24 hours?', defaultId: 0
  })
  expect(JSON.parse(spawnSync.mock.lastCall![2].input)).toEqual({
    user: session.userId, session_id: session.sessionId, data_scope: 'private',
    action: 'set_scheduled_monitoring', allowed: true
  })
})

it('allows revocation while paused and discards approval after navigation', async () => {
  const { sender, contents, changeMonitoring } = setup()
  spawnSync.mockReturnValue(monitoringReply('2026-11-26T04:00:00+00:00', true))
  showMessageBox.mockResolvedValue({ response: 1 })
  await expect(changeMonitoring(sender, true)).resolves.toEqual({ status: 'unavailable' })
  expect(showMessageBox).not.toHaveBeenCalled()
  const cancelled = changeMonitoring(sender, false)
  contents.emit('did-start-navigation', { isMainFrame: true })
  await expect(cancelled).resolves.toEqual({ status: 'cancelled' })
  expect(showMessageBox.mock.calls[0][1]).toMatchObject({ message: 'Revoke scheduled monitoring?' })
  expect(spawnSync).toHaveBeenCalledTimes(2)
})
