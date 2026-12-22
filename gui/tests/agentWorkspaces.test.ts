import { randomUUID } from 'node:crypto'
import { EventEmitter } from 'node:events'
import { PassThrough } from 'node:stream'
import type { BrowserWindow } from 'electron'
import { beforeEach, expect, it, vi } from 'vitest'

const { handlers, showMessageBox, showOpenDialog, spawnSync, execFile } = vi.hoisted(() => ({
  handlers: new Map<string, (...args: unknown[]) => unknown>(),
  showMessageBox: vi.fn(),
  showOpenDialog: vi.fn(),
  spawnSync: vi.fn(),
  execFile: vi.fn()
}))
vi.mock('electron', () => ({
  ipcMain: { handle: handlers.set.bind(handlers), removeHandler: handlers.delete.bind(handlers) },
  dialog: { showMessageBox, showOpenDialog }
}))
vi.mock('node:os', async importOriginal => ({ ...await importOriginal<typeof import('node:os')>(), platform: () => 'win32' }))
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
const workspaceGrantRevision = 'd'.repeat(32)

function setup() {
  const frame = { url: 'file:///AskRex/index.html' }
  const contents = Object.assign(new EventEmitter(), { mainFrame: frame, isDestroyed: () => false })
  const window = Object.assign(new EventEmitter(), {
    webContents: contents, isDestroyed: () => false, isVisible: () => true, isFocused: (): boolean => true
  })
  registerAgentWorkspaceHandlers(window as unknown as BrowserWindow, session)
  let nextListRequest = 1_000
  return {
    window, contents, frame,
    sender: { sender: contents, senderFrame: frame },
    list: handlers.get('rex:listAgentWorkspaces')!,
    cancelList: handlers.get('rex:cancelAgentWorkspaceList')!,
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
    addProcedure: handlers.get('rex:addAgentDraftProcedure')!,
    removeProcedure: handlers.get('rex:removeAgentDraftProcedure')!,
    removeDraftCapability: handlers.get('rex:removeAgentDraftCapability')!,
    removeObsoleteProcedures: handlers.get('rex:removeObsoleteAgentDraftProcedures')!,
    clearDraftAutomation: handlers.get('rex:clearAgentDraftAutomation')!,
    clearDraftPolicy: handlers.get('rex:clearAgentDraftPolicy')!,
    setDraftAutomation: handlers.get('rex:setAgentDraftAutomation')!,
    listMcpDrafts: (event: unknown, scope: unknown, requestId: unknown = ++nextListRequest, ...extra: unknown[]) =>
      handlers.get('rex:listMcpDrafts')!(event, scope, requestId, ...extra),
    reviewMcpCatalog: handlers.get('rex:reviewMcpCatalog')!,
    replaceMcpEndpoint: handlers.get('rex:replaceMcpEndpoint')!,
    createMcpDraft: handlers.get('rex:createMcpDraft')!,
    cancelMcpDraftOperation: handlers.get('rex:cancelMcpDraftOperation')!,
    change: handlers.get('rex:setAgentWorkspaceAccess')!,
    register: handlers.get('rex:registerAgentMonitor')!,
    setMonitorInboxConsent: handlers.get('rex:setMonitorInboxConsent')!,
    getNote: handlers.get('rex:getAgentNote')!,
    setNote: handlers.get('rex:setAgentNote')!,
    monitoring: handlers.get('rex:getScheduledMonitoring')!,
    changeMonitoring: handlers.get('rex:setScheduledMonitoring')!,
    calendarConsent: handlers.get('rex:getCalendarConsent')!,
    calendarAgentConsent: handlers.get('rex:getCalendarAgentConsent')!,
    changeCalendarConsent: handlers.get('rex:setCalendarConsent')!,
    changeCalendarAgentConsent: handlers.get('rex:setCalendarAgentConsent')!,
    changeInboxAgentConsent: handlers.get('rex:setInboxAgentConsent')!,
    inboxAgentConsent: handlers.get('rex:getInboxAgentConsent')!,
    changeHomeLightAgentConsent: handlers.get('rex:setHomeLightAgentConsent')!,
    homeLightAgentConsent: handlers.get('rex:getHomeLightAgentConsent')!,
    listTimers: handlers.get('rex:listTimerAgentCandidates')!,
    reviewFileAgent: handlers.get('rex:setFileAgentConsent')!,
    getFileConsent: handlers.get('rex:getFileAgentConsent')!,
    changeTimerConsent: handlers.get('rex:setTimerAgentConsent')!,
    changeRepositoryAgentConsent: handlers.get('rex:setRepositoryAgentConsent')!,
    repositoryAgentConsent: handlers.get('rex:getRepositoryAgentConsent')!
  }
}

beforeEach(() => {
  vi.resetAllMocks()
  handlers.clear()
})

const httpDraft = { serverId: 'saved-draft', transport: 'http', revision: 'd'.repeat(64) }
const inventoryRequest = 'f1e3ca01-e703-4272-b4cd-15361765d8b9'
const nextInventoryRequest = 'dd07befd-25af-473b-aa65-479ae4d35957'

it('reads calendar grants through the live Settings visit and retires superseded replies', async () => {
  const { sender, window, calendarConsent, cancelDraft } = setup()
  const unavailable = { status: 'unavailable' }
  spawnSync.mockReturnValue({ status: 0, stdout: '{"status":"unavailable"}' })
  await expect(calendarConsent({ ...sender, senderFrame: {} }, inventoryRequest)).resolves.toEqual(unavailable)
  await expect(calendarConsent(sender, 'invalid')).resolves.toEqual(unavailable)
  expect(spawnSync).not.toHaveBeenCalled()
  expect(execFile).not.toHaveBeenCalled()

  const state = { configured: true, paused: false, monitorExpiresAt: null, notifyExpiresAt: null }
  const result = { status: 'calendar_consent_ready', ...state, binding: 'a'.repeat(64), source: 'private fixture' }
  const older = pendingWorkspaceBridge()
  const olderRead = calendarConsent(sender, inventoryRequest)
  await older.written
  expect(execFile.mock.lastCall?.[1]).toContain('--get-calendar-consent')
  expect(older.payload()).toEqual({
    user: session.userId, session_id: session.sessionId, data_scope: 'private', action: 'get_calendar_consent'
  })
  const newer = pendingWorkspaceBridge()
  const newerRead = calendarConsent(sender, nextInventoryRequest)
  await newer.written
  expect(older.stdin.writableEnded).toBe(true)
  cancelDraft(sender, inventoryRequest)
  expect(newer.stdin.writableEnded).toBe(false)
  newer.reply(result)
  await expect(newerRead).resolves.toEqual({ status: 'ready', ...state })
  older.reply(result)
  await expect(olderRead).resolves.toEqual(unavailable)

  for (const retire of [() => cancelDraft(sender, inventoryRequest), () => window.emit('blur')]) {
    const bridge = pendingWorkspaceBridge()
    const read = calendarConsent(sender, inventoryRequest)
    await bridge.written
    retire()
    expect(bridge.stdin.writableEnded).toBe(true)
    bridge.reply(result)
    await expect(read).resolves.toEqual(unavailable)
  }
})

it('projects only the current calendar agent approval for a focused Settings visit', async () => {
  const { sender, window, calendarAgentConsent, cancelDraft } = setup()
  const unavailable = { status: 'unavailable' }
  await expect(calendarAgentConsent({ ...sender, senderFrame: {} }, inventoryRequest)).resolves.toEqual(unavailable)
  await expect(calendarAgentConsent(sender, 'invalid')).resolves.toEqual(unavailable)
  expect(execFile).not.toHaveBeenCalled()
  const approval = { name: 'Calendar checker', scope: 'workspace', expiresAt: '2026-12-06T07:00:00Z' }
  const published = { status: 'calendar_agent_consent_ready',
    approval: { ...approval, feed: 'private fixture', grantId: 'private-grant' } }
  const read = async (result: unknown, retire?: 'blur' | 'cancel') => {
    const bridge = pendingWorkspaceBridge()
    const pending = calendarAgentConsent(sender, inventoryRequest, { user: 'untrusted' })
    await bridge.written
    expect(bridge.payload()).toEqual({
      user: session.userId, session_id: session.sessionId, data_scope: 'private',
      action: 'get_calendar_agent_consent'
    })
    expect(execFile.mock.lastCall![1]).toContain('--get-calendar-agent-consent')
    if (retire === 'blur') window.emit('blur')
    if (retire === 'cancel') cancelDraft(sender, inventoryRequest)
    if (retire) expect(bridge.stdin.writableEnded).toBe(true)
    bridge.reply(result)
    return pending
  }
  await expect(read(published)).resolves.toEqual({ status: 'ready', approval })
  await expect(read({ ...published, approval: null })).resolves.toEqual({ status: 'ready', approval: null })
  await expect(read({ ...published, approval: { ...approval, scope: '../other' } })).resolves.toEqual(unavailable)
  await expect(read(published, 'blur')).resolves.toEqual(unavailable)
  await expect(read(published, 'cancel')).resolves.toEqual(unavailable)
})

it.each(['blur', 'cancel'] as const)('retires the calendar consent preview on %s', async retirement => {
  const { sender, changeCalendarConsent, window, cancelDraft } = setup()
  const listing = { status: 'calendar_consent_ready', configured: true, paused: false,
    monitorExpiresAt: null, notifyExpiresAt: null, binding: 'a'.repeat(64),
    source: 'https://calendar.example.invalid', sourceKind: 'https' }
  spawnSync.mockReturnValue({ status: 0, stdout: JSON.stringify(listing) })
  showMessageBox.mockResolvedValue({ response: 0 })
  const preview = pendingWorkspaceBridge()
  const pending = changeCalendarConsent(sender, 'monitor', true, inventoryRequest)
  expect(showMessageBox).not.toHaveBeenCalled()
  expect(execFile.mock.lastCall?.[1]).toContain('--review-calendar-consent')
  await preview.written
  expect(preview.payload()).toEqual({
    user: session.userId, session_id: session.sessionId, data_scope: 'private', action: 'review_calendar_consent'
  })
  cancelDraft(sender, nextInventoryRequest)
  expect(preview.stdin.writableEnded).toBe(false)
  if (retirement === 'blur') window.emit('blur')
  else cancelDraft(sender, inventoryRequest)
  expect(preview.stdin.writableEnded).toBe(true)
  preview.reply(listing)
  await expect(pending).resolves.toEqual({ status: 'cancelled' })
  expect(showMessageBox).not.toHaveBeenCalled()
})

it('binds calendar permissions to the native confirmation and keeps the feed path out of the renderer', async () => {
  const { sender, changeCalendarConsent, window, cancelDraft } = setup()
  const binding = 'a'.repeat(64)
  const source = 'C:\\synthetic\\calendar.ics'
  const state = { configured: true, paused: false, monitorExpiresAt: null, notifyExpiresAt: null }
  const listing = { status: 'calendar_consent_ready', ...state, binding, source, sourceKind: 'local' }
  await expect(changeCalendarConsent({ ...sender, senderFrame: {} }, 'monitor', true, 'calendar-1'))
    .resolves.toEqual({ status: 'unavailable' })
  await expect(changeCalendarConsent(sender, 'act', true, 'calendar-1')).resolves.toEqual({ status: 'unavailable' })
  expect(showMessageBox).not.toHaveBeenCalled()
  showMessageBox.mockImplementationOnce(async () => {
    window.emit('hide')
    return { response: 1 }
  })
  const hiddenPreview = pendingWorkspaceBridge()
  const hiding = changeCalendarConsent(sender, 'monitor', true, 'calendar-1')
  await hiddenPreview.written
  hiddenPreview.reply(listing)
  await expect(hiding).resolves.toEqual({ status: 'cancelled' })
  expect(execFile).toHaveBeenCalledTimes(1)

  showMessageBox.mockResolvedValue({ response: 1 })
  const retiringPreview = pendingWorkspaceBridge()
  const retired = pendingWorkspaceBridge()
  const retiring = changeCalendarConsent(sender, 'notify', true, 'calendar-2')
  await retiringPreview.written
  retiringPreview.reply(listing)
  await retired.written
  cancelDraft(sender, 'calendar-2')
  retired.reply({ status: 'calendar_consent_ready', ...state })
  await expect(retiring).resolves.toEqual({ status: 'unavailable' })

  const preview = pendingWorkspaceBridge()
  const bridge = pendingWorkspaceBridge()
  const changing = changeCalendarConsent(sender, 'notify', true, 'calendar-3')
  await preview.written
  preview.reply(listing)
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
  const { sender, changeCalendarConsent } = setup()
  const binding = 'c'.repeat(64)
  const source = 'https://calendar.example.invalid:8443'
  const state = { configured: true, paused: false, monitorExpiresAt: null, notifyExpiresAt: null }
  const listing = { status: 'calendar_consent_ready', ...state, binding, source, sourceKind: 'https' }
  showMessageBox.mockResolvedValue({ response: 1 })
  const preview = pendingWorkspaceBridge()
  const bridge = pendingWorkspaceBridge()
  const changing = changeCalendarConsent(sender, 'monitor', true, 'calendar-https')
  await preview.written
  preview.reply(listing)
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

it('saves calendar agent permission only after native review of an exact feed and workspace', async () => {
  const { sender, changeCalendarAgentConsent, cancelDraft } = setup()
  const record = {
    status: 'calendar_agent_review_ready', calendarAgentMode: 'event_start', digest: 'b'.repeat(64), name: 'Fixture',
    feedId: 'fixture-feed', feedReference: 'c'.repeat(64), sourceKind: 'https', source: 'https://example.invalid'
  }
  await expect(changeCalendarAgentConsent({ ...sender, senderFrame: {} }, 'agent', 'project', 'calendar-agent'))
    .resolves.toEqual({ status: 'unavailable' })
  expect(execFile).not.toHaveBeenCalled()

  const retiring = pendingWorkspaceBridge()
  const retired = changeCalendarAgentConsent(sender, 'agent', 'project', 'calendar-retired')
  await retiring.written
  cancelDraft(sender, 'calendar-retired')
  retiring.reply(record)
  await expect(retired).resolves.toEqual({ status: 'cancelled' })
  expect(showMessageBox).not.toHaveBeenCalled()

  const legacy = pendingWorkspaceBridge()
  const legacyReview = changeCalendarAgentConsent(sender, 'agent', 'project', 'calendar-legacy')
  await legacy.written
  legacy.reply({ ...record, calendarAgentMode: undefined })
  await expect(legacyReview).resolves.toEqual({ status: 'unavailable' })
  expect(showMessageBox).not.toHaveBeenCalled()

  const preview = pendingWorkspaceBridge()
  const save = pendingWorkspaceBridge()
  showMessageBox.mockResolvedValue({ response: 1 })
  const changing = changeCalendarAgentConsent(sender, 'agent', 'project', 'calendar-agent')
  await preview.written
  preview.reply(record)
  await save.written
  expect(showMessageBox.mock.lastCall![1]).toMatchObject({ defaultId: 0, cancelId: 0 })
  expect(showMessageBox.mock.lastCall![1].detail).toContain('Agent: Fixture (agent)\nWorkspace: project\nCalendar feed: fixture-feed')
  expect(showMessageBox.mock.lastCall![1].detail).toContain('read-only run')
  expect(save.payload()).toEqual({
    user: session.userId, session_id: session.sessionId, data_scope: 'private', action: 'save_calendar_agent_consent',
    agent_id: 'agent', workspace: 'project', calendar_agent_mode: 'event_start', confirmed_digest: record.digest
  })
  const expiresAt = '2030-01-05T12:00:00Z'
  save.reply({ status: 'calendar_agent_consent_saved', expiresAt, ...{ source: record.source } })
  await expect(changing).resolves.toEqual({ status: 'saved', expiresAt })
})

it('requires a current native review of the exact light and configured connection', async () => {
  const { sender, changeHomeLightAgentConsent, homeLightAgentConsent, cancelDraft } = setup()
  const review = {
    status: 'home_light_agent_review_ready', digest: 'b'.repeat(64), name: 'Fixture',
    entityId: 'light.fixture', server: 'http://home.example.invalid:8123', connectionReference: 'c'.repeat(12)
  }
  await expect(changeHomeLightAgentConsent(sender, 'agent', 'project', 'switch.fixture', randomUUID()))
    .resolves.toEqual({ status: 'unavailable' })
  expect(execFile).not.toHaveBeenCalled()

  const retired = pendingWorkspaceBridge()
  const retiredId = randomUUID()
  const retiring = changeHomeLightAgentConsent(sender, 'agent', 'project', review.entityId, retiredId)
  await retired.written
  cancelDraft(sender, retiredId)
  retired.reply(review)
  await expect(retiring).resolves.toEqual({ status: 'cancelled' })
  expect(showMessageBox).not.toHaveBeenCalled()

  const wrongLight = pendingWorkspaceBridge()
  const mismatch = changeHomeLightAgentConsent(sender, 'agent', 'project', review.entityId, randomUUID())
  await wrongLight.written
  wrongLight.reply({ ...review, entityId: 'light.other' })
  await expect(mismatch).resolves.toEqual({ status: 'unavailable' })
  expect(showMessageBox).not.toHaveBeenCalled()

  showMessageBox.mockResolvedValueOnce({ response: 0 })
  const cancelled = pendingWorkspaceBridge()
  const declining = changeHomeLightAgentConsent(sender, 'agent', 'project', review.entityId, randomUUID())
  await cancelled.written
  cancelled.reply(review)
  await expect(declining).resolves.toEqual({ status: 'cancelled' })
  expect(execFile).toHaveBeenCalledTimes(3)

  showMessageBox.mockResolvedValueOnce({ response: 1 })
  const preview = pendingWorkspaceBridge()
  const save = pendingWorkspaceBridge()
  const changing = changeHomeLightAgentConsent(sender, 'agent', 'project', review.entityId, randomUUID())
  await preview.written
  preview.reply(review)
  await save.written
  expect(showMessageBox.mock.lastCall![1]).toMatchObject({ defaultId: 0, cancelId: 0 })
  expect(showMessageBox.mock.lastCall![1].detail).toContain(
    'Agent: Fixture (agent)\nWorkspace: project\nLight: light.fixture\nConfigured server: http://home.example.invalid:8123'
  )
  expect(save.payload()).toEqual({
    user: session.userId, session_id: session.sessionId, data_scope: 'private',
    action: 'save_home_light_agent_consent', agent_id: 'agent', workspace: 'project',
    entity_id: review.entityId, confirmed_digest: review.digest
  })
  const expiresAt = '2030-01-05T12:00:00Z'
  save.reply({ status: 'home_light_agent_consent_saved', expiresAt })
  await expect(changing).resolves.toEqual({ status: 'saved', expiresAt })

  const status = pendingWorkspaceBridge()
  const reading = homeLightAgentConsent(sender, randomUUID())
  await status.written
  status.reply({
    status: 'home_light_agent_consent_ready',
    approval: { name: review.name, scope: 'project', entityId: review.entityId, expiresAt, server: review.server }
  })
  await expect(reading).resolves.toEqual({
    status: 'ready', approval: { name: review.name, scope: 'project', entityId: review.entityId, expiresAt }
  })
})

it('binds timer permission to the exact timer in a current native review', async () => {
  const { sender, contents, listTimers, changeTimerConsent } = setup()
  const timer = {
    timerId: 'tmr_abc012345678', name: 'Fixture tea',
    deadlineAt: new Date(Date.now() + 120_000).toISOString()
  }
  const review = {
    status: 'timer_agent_review_ready', digest: 'a'.repeat(64), name: 'Fixture agent',
    timerId: timer.timerId, timerName: timer.name, deadlineAt: timer.deadlineAt
  }
  const candidates = pendingWorkspaceBridge()
  const listing = listTimers(sender, randomUUID())
  await candidates.written
  candidates.reply({ status: 'timer_agent_candidates_ready', timers: [{ ...timer, outputTarget: 'private' }] })
  await expect(listing).resolves.toEqual({ status: 'ready', timers: [timer] })

  const mismatch = pendingWorkspaceBridge()
  const wrongTimer = changeTimerConsent(sender, 'agent', 'project', timer.timerId, randomUUID())
  await mismatch.written
  mismatch.reply({ ...review, timerId: 'tmr_123456789abc' })
  await expect(wrongTimer).resolves.toEqual({ status: 'unavailable' })
  expect(showMessageBox).not.toHaveBeenCalled()

  showMessageBox.mockResolvedValueOnce({ response: 0 })
  const declined = pendingWorkspaceBridge()
  const declining = changeTimerConsent(sender, 'agent', 'project', timer.timerId, randomUUID())
  await declined.written
  declined.reply(review)
  await expect(declining).resolves.toEqual({ status: 'cancelled' })

  showMessageBox.mockResolvedValueOnce({ response: 1 })
  const preview = pendingWorkspaceBridge()
  const save = pendingWorkspaceBridge()
  const changing = changeTimerConsent(sender, 'agent', 'project', timer.timerId, randomUUID())
  await preview.written
  preview.reply(review)
  await save.written
  expect(showMessageBox.mock.lastCall![1]).toMatchObject({ defaultId: 0, cancelId: 0 })
  expect(showMessageBox.mock.lastCall![1].detail).toContain(`Timer: ${timer.name} (${timer.timerId})`)
  expect(save.payload()).toEqual({
    user: session.userId, session_id: session.sessionId, data_scope: 'private',
    action: 'save_timer_agent_consent', agent_id: 'agent', workspace: 'project',
    timer_id: timer.timerId, confirmed_digest: review.digest, review_expires_at: expect.stringMatching(/^\d{13}$/)
  })
  const expiresAt = new Date(Date.parse(timer.deadlineAt) + 600_000).toISOString()
  save.reply({ status: 'timer_agent_consent_saved', expiresAt })
  await expect(changing).resolves.toEqual({ status: 'saved', expiresAt })

  const stale = pendingWorkspaceBridge()
  const reading = listTimers(sender, randomUUID())
  await stale.written
  contents.emit('did-start-navigation', { isMainFrame: true })
  stale.reply({ status: 'timer_agent_candidates_ready', timers: [timer] })
  await expect(reading).resolves.toEqual({ status: 'unavailable' })
})

it.each(['same', 'replaced', 'retired'])('saves only the exact confirmed file review (%s)', async mode => {
  const { sender, window, reviewFileAgent, cancelDraft } = setup()
  const folder = 'C:\\Private folder'
  const file = folder + '\\Fixture.txt'
  const revision = 'a'.repeat(64)
  const requestId = randomUUID()
  await expect(reviewFileAgent({ ...sender, senderFrame: {} }, 'agent', 'project', revision, requestId))
    .resolves.toEqual({ status: 'unavailable' })
  await expect(reviewFileAgent(sender, 'agent', 'project', folder, requestId)).resolves.toEqual({ status: 'unavailable' })
  expect(showOpenDialog).not.toHaveBeenCalled()
  showOpenDialog.mockResolvedValueOnce({ canceled: false, filePaths: [folder] })
    .mockResolvedValueOnce({ canceled: false, filePaths: [file] })
  showMessageBox.mockResolvedValue({ response: 1 })
  const folderCheck = pendingWorkspaceBridge()
  const fileCheck = pendingWorkspaceBridge()
  const readback = pendingWorkspaceBridge()
  const pending = reviewFileAgent(sender, 'agent', 'project', revision, requestId)
  await folderCheck.written
  const { visit_id: visitId } = folderCheck.payload()
  expect(visitId).toMatch(/^[0-9a-f-]{36}$/)
  expect(visitId).not.toBe(requestId)
  const owner = { user: session.userId, session_id: session.sessionId, data_scope: 'private' }
  const target = { ...owner, agent_id: 'agent', workspace: 'project', expected_revision: revision, visit_id: visitId }
  expect(folderCheck.payload()).toEqual({ ...target, action: 'review_file_agent_folder', folder })
  expect(execFile.mock.lastCall![1]).toEqual(['rex_agent_workspaces_bridge.py', '--review-file-agent-folder'])
  expect(showOpenDialog).toHaveBeenCalledTimes(1)
  await expect(reviewFileAgent(sender, 'agent', 'project', revision, randomUUID())).resolves.toEqual({ status: 'unavailable' })
  const expiresAt = Date.now() + 30_000
  const folderDigest = 'b'.repeat(64)
  folderCheck.reply({ status: 'file_agent_folder_review_ready', digest: folderDigest, expiresAt })
  await fileCheck.written
  const fileRequest = { ...target, action: 'review_file_agent', folder, file, folder_digest: folderDigest, expires_at: expiresAt }
  expect(fileCheck.payload()).toEqual(fileRequest)
  expect(showOpenDialog.mock.calls[0]).toEqual([window, expect.objectContaining({ properties: ['openDirectory', 'dontAddToRecent'] })])
  expect(showOpenDialog.mock.calls[1]).toEqual([window, expect.objectContaining({ defaultPath: folder, properties: ['openFile', 'dontAddToRecent'] })])
  expect(showMessageBox.mock.lastCall![1]).toMatchObject({ detail: expect.stringContaining(folder), cancelId: 0, defaultId: 0 })
  const fileResult = { status: 'file_agent_review_ready', digest: 'c'.repeat(64), expiresAt }
  fileCheck.reply(fileResult)
  await readback.written
  expect(showMessageBox.mock.lastCall![1]).toMatchObject({ detail: expect.stringContaining(file), cancelId: 0, defaultId: 0 })
  expect(readback.payload()).toEqual({ ...fileRequest, action: 'save_file_agent_consent', confirmed_digest: fileResult.digest })
  cancelDraft(sender, randomUUID())
  expect(readback.stdin.writableEnded).toBe(false)
  if (mode === 'retired') window.emit('blur')
  expect(readback.stdin.writableEnded).toBe(mode === 'retired')
  const savedExpiry = new Date(Date.now() + 3_599_000).toISOString()
  readback.reply(mode === 'replaced' ? {} : { status: 'file_agent_consent_saved', expiresAt: savedExpiry, file })
  await expect(pending).resolves.toEqual(mode === 'same' ? { status: 'saved', expiresAt: savedExpiry }
    : { status: mode === 'retired' ? 'cancelled' : 'unavailable' })
  expect(execFile.mock.calls.map(call => call[1][1])).toEqual([
    '--review-file-agent-folder', '--review-file-agent', '--save-file-agent-consent'
  ])
})

it.each(['declined', 'expired', 'retired'])('stops before opening the file picker when the folder review is %s', async mode => {
  const { sender, reviewFileAgent, cancelDraft } = setup()
  const requestId = randomUUID()
  showOpenDialog.mockResolvedValue({ canceled: false, filePaths: ['C:\\Private folder'] })
  showMessageBox.mockResolvedValue({ response: 0 })
  const folderCheck = pendingWorkspaceBridge()
  const pending = reviewFileAgent(sender, 'agent', 'project', 'a'.repeat(64), requestId)
  await folderCheck.written
  if (mode === 'retired') cancelDraft(sender, requestId)
  expect(folderCheck.stdin.writableEnded).toBe(mode === 'retired')
  folderCheck.reply({ status: 'file_agent_folder_review_ready', digest: 'b'.repeat(64),
    expiresAt: Date.now() + (mode === 'expired' ? -1000 : 30_000) })
  await expect(pending).resolves.toEqual({ status: mode === 'expired' ? 'unavailable' : 'cancelled' })
  expect(showOpenDialog).toHaveBeenCalledTimes(1)
  expect(showMessageBox).toHaveBeenCalledTimes(mode === 'declined' ? 1 : 0)
  expect(execFile).toHaveBeenCalledTimes(1)
})

it('reads only the saved file expiry and clears permission after live native confirmation', async () => {
  const { sender, window, reviewFileAgent, getFileConsent } = setup()
  const expiresAt = new Date(Date.now() + 1_000).toISOString()
  const read = pendingWorkspaceBridge()
  const reading = getFileConsent(sender, randomUUID())
  await read.written
  expect(read.payload()).toMatchObject({ action: 'get_file_agent_consent', user: session.userId })
  read.reply({ status: 'file_agent_consent_ready', expiresAt, file: 'hidden fixture' })
  await expect(reading).resolves.toEqual({ status: 'ready', expiresAt })

  showMessageBox.mockResolvedValueOnce({ response: 0 })
  await expect(reviewFileAgent(sender, null, null, null, randomUUID())).resolves.toEqual({ status: 'cancelled' })
  expect(execFile).toHaveBeenCalledTimes(1)
  showMessageBox.mockResolvedValue({ response: 1 })
  const retired = pendingWorkspaceBridge()
  const first = reviewFileAgent(sender, null, null, null, randomUUID())
  await retired.written
  window.emit('blur')
  expect(retired.stdin.writableEnded).toBe(true)
  retired.reply({ status: 'file_agent_consent_cleared' })
  await expect(first).resolves.toEqual({ status: 'cancelled' })

  const removal = pendingWorkspaceBridge()
  const clearing = reviewFileAgent(sender, null, null, null, randomUUID())
  await removal.written
  expect(removal.payload()).toEqual({ action: 'clear_file_agent_consent',
    user: session.userId, session_id: session.sessionId, data_scope: 'private' })
  removal.reply({ status: 'file_agent_consent_cleared' })
  await expect(clearing).resolves.toEqual({ status: 'cleared' })
  expect(showOpenDialog).not.toHaveBeenCalled()
})

it('binds archive enrollment to one current native review of the exact selection', async () => {
  const { sender, changeRepositoryAgentConsent, repositoryAgentConsent, cancelDraft } = setup()
  const selection = {
    agentId: 'agent', scope: 'project', repository: 'Example/Source', repositoryId: '42', appId: '12', installationId: '37'
  }
  const review = { status: 'repository_agent_review_ready', digest: 'b'.repeat(64), name: 'Fixture', repository: 'example/source' }
  await expect(changeRepositoryAgentConsent(sender, { ...selection, appId: 12 }, randomUUID()))
    .resolves.toEqual({ status: 'unavailable' })
  await expect(changeRepositoryAgentConsent({ ...sender, senderFrame: {} }, selection, randomUUID()))
    .resolves.toEqual({ status: 'unavailable' })
  expect(execFile).not.toHaveBeenCalled()

  const requestId = randomUUID()
  showMessageBox.mockImplementationOnce(async () => {
    cancelDraft(sender, requestId)
    return { response: 1 }
  })
  const retired = pendingWorkspaceBridge()
  const cancelling = changeRepositoryAgentConsent(sender, selection, requestId)
  await retired.written
  retired.reply(review)
  await expect(cancelling).resolves.toEqual({ status: 'cancelled' })
  expect(execFile).toHaveBeenCalledTimes(1)

  showMessageBox.mockResolvedValueOnce({ response: 1 })
  const preview = pendingWorkspaceBridge()
  const save = pendingWorkspaceBridge()
  const saving = changeRepositoryAgentConsent(sender, selection, randomUUID())
  await preview.written
  preview.reply(review)
  await save.written
  const shown = showMessageBox.mock.lastCall![1]
  expect(shown).toMatchObject({ defaultId: 0, cancelId: 0 })
  expect(shown.detail).toContain('Repository: example/source (42)\nGitHub App: 12, installation: 37')
  expect(save.payload()).toEqual({
    ...preview.payload(), action: 'save_repository_agent_consent',
    confirmed_digest: review.digest, review_expires_at: expect.stringMatching(/^\d{13}$/)
  })
  const expiresAt = '2030-01-05T12:00:00Z'
  save.reply({ status: 'repository_agent_consent_saved', expiresAt })
  await expect(saving).resolves.toEqual({ status: 'saved', expiresAt })

  const status = pendingWorkspaceBridge()
  const reading = repositoryAgentConsent(sender, randomUUID())
  await status.written
  status.reply({ status: 'repository_agent_consent_ready', approval: {
    name: review.name, scope: 'project', repository: review.repository, expiresAt, credentialRef: 'private'
  } })
  await expect(reading).resolves.toEqual({ status: 'ready', approval: {
    name: review.name, scope: 'project', repository: review.repository, expiresAt
  } })
})

it('does not dispatch archive enrollment after a native dialog outlives its review', async () => {
  const { sender, changeRepositoryAgentConsent } = setup()
  const selection = {
    agentId: 'agent', scope: 'project', repository: 'Example/Source', repositoryId: '42', appId: '12', installationId: '37'
  }
  const clock = vi.spyOn(performance, 'now').mockReturnValue(0)
  try {
    showMessageBox.mockImplementationOnce(async () => {
      clock.mockReturnValue(60_000)
      return { response: 1 }
    })
    const preview = pendingWorkspaceBridge()
    const saving = changeRepositoryAgentConsent(sender, selection, randomUUID())
    await preview.written
    preview.reply({ status: 'repository_agent_review_ready', repository: 'example/source', name: 'Fixture', digest: 'b'.repeat(64) })
    await expect(saving).resolves.toEqual({ status: 'cancelled' })
    expect(execFile).toHaveBeenCalledTimes(1)
  } finally {
    clock.mockRestore()
  }
})

it('keeps the Inbox review bound to native confirmation in the current desktop visit', async () => {
  const { sender, changeInboxAgentConsent, cancelDraft, inboxAgentConsent } = setup()
  const preview = {
    status: 'inbox_agent_review_ready', digest: 'b'.repeat(64), name: 'Fixture', accountId: 'assigned-inbox'
  }
  const retire = pendingWorkspaceBridge()
  const retired = changeInboxAgentConsent(sender, 'agent', 'project', 'inbox-retired')
  await retire.written
  cancelDraft(sender, 'inbox-retired')
  retire.reply(preview)
  await expect(retired).resolves.toEqual({ status: 'cancelled' })
  expect(showMessageBox).not.toHaveBeenCalled()

  const declined = pendingWorkspaceBridge()
  showMessageBox.mockResolvedValueOnce({ response: 0 })
  const declining = changeInboxAgentConsent(sender, 'agent', 'project', 'inbox-declined')
  await declined.written
  declined.reply(preview)
  await expect(declining).resolves.toEqual({ status: 'cancelled' })
  expect(execFile).toHaveBeenCalledTimes(2)

  const review = pendingWorkspaceBridge()
  const save = pendingWorkspaceBridge()
  showMessageBox.mockResolvedValueOnce({ response: 1 })
  const approved = changeInboxAgentConsent(sender, 'agent', 'project', 'inbox-approved')
  await review.written
  review.reply(preview)
  await save.written
  expect(showMessageBox.mock.lastCall![1]).toMatchObject({ defaultId: 0, cancelId: 0 })
  expect(showMessageBox.mock.lastCall![1].detail)
    .toContain('Agent: Fixture (agent)\nWorkspace: project\nEmail account: assigned-inbox')
  expect(save.payload()).toEqual({
    user: session.userId, session_id: session.sessionId, data_scope: 'private', action: 'save_inbox_agent_consent',
    agent_id: 'agent', workspace: 'project', confirmed_digest: preview.digest
  })
  const expiresAt = '2030-01-05T12:00:00Z'
  save.reply({ status: 'inbox_agent_consent_saved', expiresAt, accountId: preview.accountId })
  await expect(approved).resolves.toEqual({ status: 'saved', expiresAt })

  const status = pendingWorkspaceBridge()
  const reading = inboxAgentConsent(sender, inventoryRequest)
  await status.written
  status.reply({
    status: 'inbox_agent_consent_ready',
    approval: { name: 'Fixture', scope: 'project', expiresAt, accountId: preview.accountId }
  })
  await expect(reading).resolves.toEqual({ status: 'ready', approval: { name: 'Fixture', scope: 'project', expiresAt } })
})

const creationInventory = { status: 'ready', definitionsAvailable: true, workspaces: [],
  monitorCandidates: [], memoryAgents: [] }
const draftCreationArgs = ['project', 'create-1', 'Reading assistant', 'Summarize documents', 'Use short sentences.']
const draftCreationInventory = { ...creationInventory, workspaces: [{ scope: 'project', allowed: true }],
  workspaceGrantRevision }

async function finishCreationPreview(bridge: ReturnType<typeof pendingWorkspaceBridge>, inventory: unknown,
  workspace?: string) {
  await bridge.written
  expect(execFile.mock.lastCall![1]).toContain('--list-settings-workspaces')
  expect(bridge.payload()).toEqual({
    user: session.userId, session_id: session.sessionId, data_scope: 'private', action: 'list_settings_workspaces',
    ...(workspace === undefined ? {} : { workspace })
  })
  bridge.reply(inventory)
}

it.each(['workspace', 'draft'] as const)('retires a pending %s creation preview before native confirmation', async kind => {
  const { sender, window, createWorkspace, createDraft, cancelDraft } = setup()
  const create = () => kind === 'workspace' ? createWorkspace(sender, 'create-1')
    : createDraft(sender, ...draftCreationArgs)
  const listed = kind === 'workspace' ? creationInventory : draftCreationInventory
  spawnSync.mockReturnValue({ status: 0, stdout: JSON.stringify(listed) })
  for (const retirement of ['blur', 'cancel'] as const) {
    const bridge = pendingWorkspaceBridge()
    const pending = create()
    expect(execFile.mock.lastCall?.[1]).toContain('--list-settings-workspaces')
    await bridge.written
    expect(showMessageBox).not.toHaveBeenCalled()
    await expect(create()).resolves.toEqual({ status: 'unavailable' })
    cancelDraft(sender, 'different-request')
    expect(bridge.stdin.writableEnded).toBe(false)
    if (retirement === 'blur') window.emit('blur')
    else cancelDraft(sender, 'create-1')
    expect(bridge.stdin.writableEnded).toBe(true)
    await finishCreationPreview(bridge, listed, kind === 'draft' ? 'project' : undefined)
    await expect(pending).resolves.toEqual({ status: 'cancelled' })
  }
  expect(showMessageBox).not.toHaveBeenCalled()
  expect(spawnSync).not.toHaveBeenCalled()
})

it('creates the first workspace only from a current native owner confirmation', async () => {
  const { createWorkspace, sender, cancelDraft, window } = setup()
  await expect(createWorkspace({ ...sender, senderFrame: {} }, 'workspace-1')).resolves.toEqual({ status: 'unavailable' })
  let preview = pendingWorkspaceBridge()
  const conflicting = createWorkspace(sender, 'workspace-1')
  await finishCreationPreview(preview, { ...creationInventory, workspaces: [{ scope: 'existing', allowed: false }] })
  await expect(conflicting).resolves.toEqual({ status: 'conflict' })
  expect(showMessageBox).not.toHaveBeenCalled()
  showMessageBox.mockImplementationOnce(async () => {
    window.emit('hide')
    return { response: 1 }
  })
  preview = pendingWorkspaceBridge()
  const cancelled = createWorkspace(sender, 'workspace-1')
  await finishCreationPreview(preview, creationInventory)
  await expect(cancelled).resolves.toEqual({ status: 'cancelled' })
  expect(execFile).toHaveBeenCalledTimes(2)

  showMessageBox.mockResolvedValue({ response: 1 })
  preview = pendingWorkspaceBridge()
  const retired = pendingWorkspaceBridge()
  const retiring = createWorkspace(sender, 'workspace-2')
  await finishCreationPreview(preview, creationInventory)
  await retired.written
  cancelDraft(sender, 'workspace-2')
  retired.reply({})
  await expect(retiring).resolves.toEqual({ status: 'unavailable' })

  preview = pendingWorkspaceBridge()
  const bridge = pendingWorkspaceBridge()
  const creating = createWorkspace(sender, 'workspace-3')
  await finishCreationPreview(preview, creationInventory)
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

it('projects a granted exact lifecycle revision and rejects invalid or repeated rows', async () => {
  const { sender, list } = setup()
  const agent = { agentId: 'fixture-agent', name: 'Fixture', scope: 'project', revision: 'a'.repeat(64), lifecycle: 'approved' }
  const summary = { status: 'ready', definitionsAvailable: true, workspaces: [{ scope: 'project', allowed: true }],
    monitorCandidates: [], memoryAgents: [] }
  const listWith = async (rows: unknown[]) => {
    const bridge = pendingWorkspaceBridge()
    const pending = list(sender, inventoryRequest)
    expect(execFile.mock.lastCall?.[1]).toContain('--list-settings-workspaces')
    await bridge.written
    bridge.reply({ ...summary, agentRevisions: rows })
    return pending
  }
  await expect(listWith([{ ...agent, instructions: 'private fixture' }])).resolves.toEqual({ ...summary, agentRevisions: [agent] })
  for (const rows of [[agent, agent], [{ ...agent, lifecycle: 'invalid' }], [{ ...agent, scope: 'other' }],
    [{ ...agent, revision: 'invalid' }]]) {
    await expect(listWith(rows)).resolves.toEqual({ status: 'unavailable' })
  }
  await expect(list({ ...sender, senderFrame: {} }, inventoryRequest)).resolves.toEqual({ status: 'unavailable' })
})

it.each(['blur', 'hide', 'navigation', 'cancel', 'replacement'] as const)(
  'closes the private Settings inventory pipe on %s and discards its late result',
  async retirement => {
    const { sender, window, contents, list, cancelList } = setup()
    const bridge = pendingWorkspaceBridge()
    const pending = list(sender, inventoryRequest)
    expect(execFile.mock.lastCall?.[1]).toContain('--list-settings-workspaces')
    await bridge.written
    expect(bridge.payload()).toEqual({
      user: session.userId, session_id: session.sessionId, data_scope: 'private', action: 'list_settings_workspaces'
    })
    cancelList({ ...sender, senderFrame: {} }, inventoryRequest)
    cancelList(sender, nextInventoryRequest)
    expect(bridge.stdin.writableEnded).toBe(false)

    if (retirement === 'blur' || retirement === 'hide') window.emit(retirement)
    if (retirement === 'navigation') contents.emit('did-start-navigation', { isMainFrame: true })
    if (retirement === 'cancel') cancelList(sender, inventoryRequest)
    const nextBridge = pendingWorkspaceBridge()
    const next = list(sender, nextInventoryRequest)
    expect(bridge.stdin.writableEnded).toBe(true)
    expect(execFile).toHaveBeenCalledTimes(1)
    bridge.reply(preview)
    await expect(pending).resolves.toEqual({ status: 'unavailable' })
    await nextBridge.written
    expect(nextBridge.stdin.writableEnded).toBe(false)
    cancelList(sender, nextInventoryRequest)
    expect(nextBridge.stdin.writableEnded).toBe(true)
    nextBridge.reply(preview)
    await expect(next).resolves.toEqual({ status: 'unavailable' })
    expect(spawnSync).not.toHaveBeenCalled()
  }
)

it('creates a draft only after confirmation and returns the exact private record', async () => {
  const { sender, createDraft, window, cancelDraft } = setup()
  const args = draftCreationArgs
  await expect(createDraft({ ...sender, senderFrame: {} }, ...args)).resolves.toEqual({ status: 'unavailable' })
  await expect(createDraft(sender, ...args.slice(0, 4), 'Hidden\u2028field')).resolves.toEqual({ status: 'unavailable' })
  expect(execFile).not.toHaveBeenCalled()
  let preview = pendingWorkspaceBridge()
  const denied = createDraft(sender, 'other', ...args.slice(1))
  await finishCreationPreview(preview, draftCreationInventory, 'other')
  await expect(denied).resolves.toEqual({ status: 'unavailable' })
  expect(showMessageBox).not.toHaveBeenCalled()

  showMessageBox.mockResolvedValueOnce({ response: 0 })
  preview = pendingWorkspaceBridge()
  const cancelled = createDraft(sender, ...args)
  await finishCreationPreview(preview, draftCreationInventory, args[0])
  await expect(cancelled).resolves.toEqual({ status: 'cancelled' })
  showMessageBox.mockImplementationOnce(async () => {
    window.emit('hide')
    return { response: 1 }
  })
  preview = pendingWorkspaceBridge()
  const hidden = createDraft(sender, ...args)
  await finishCreationPreview(preview, draftCreationInventory, args[0])
  await expect(hidden).resolves.toEqual({ status: 'cancelled' })
  expect(execFile).toHaveBeenCalledTimes(3)

  showMessageBox.mockResolvedValueOnce({ response: 1 })
  preview = pendingWorkspaceBridge()
  const retired = pendingWorkspaceBridge()
  const pending = createDraft(sender, ...args)
  await finishCreationPreview(preview, draftCreationInventory, args[0])
  await retired.written
  cancelDraft(sender, 'create-1')
  retired.reply({})
  await expect(pending).resolves.toEqual({ status: 'unavailable' })

  showMessageBox.mockResolvedValueOnce({ response: 1 })
  preview = pendingWorkspaceBridge()
  const bridge = pendingWorkspaceBridge()
  const creating = createDraft(sender, ...args)
  await finishCreationPreview(preview, draftCreationInventory, args[0])
  await bridge.written
  const payload = bridge.payload()
  expect(payload.agent_id).toMatch(/^agent_[0-9a-f]{32}$/)
  expect(payload).toEqual({
    user: session.userId, session_id: session.sessionId, data_scope: 'private',
    action: 'create_agent_draft', workspace: args[0], agent_id: payload.agent_id,
    workspace_grant_revision: workspaceGrantRevision,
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

it('withholds native draft creation and approval when Core omits the reviewed workspace grant', async () => {
  const { sender, createDraft, approveDraft } = setup()
  const creation = pendingWorkspaceBridge()
  const creating = createDraft(sender, ...draftCreationArgs)
  await finishCreationPreview(creation, { ...draftCreationInventory, workspaceGrantRevision: undefined }, 'project')
  await expect(creating).resolves.toEqual({ status: 'unavailable' })

  const draft = { agentId: 'agent', name: 'Fixture', scope: 'project', revision: 'a'.repeat(64) }
  const approval = pendingWorkspaceBridge()
  const approving = approveDraft(sender, draft.agentId, draft.scope, draft.revision, 'review-1')
  await approval.written
  approval.reply({ status: 'draft_approval_ready', draft, approvalDigest: 'c'.repeat(64) })
  await expect(approving).resolves.toEqual({ status: 'unavailable' })
  expect(showMessageBox).not.toHaveBeenCalled()
  expect(execFile).toHaveBeenCalledTimes(2)
})

it('binds native model confirmation to the saved draft revision and the preview digest', async () => {
  const { sender, setDraftModel } = setup()
  const draft = { agentId: 'fixture-agent', scope: 'project', name: 'Reading assistant', revision: 'a'.repeat(64) }
  const preview = { status: 'draft_model_ready', draft, provider: 'transformers', model: 'fixture/local-model',
    digest: 'b'.repeat(64), workspaceGrantRevision }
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
    expected_revision: draft.revision, confirmed_model: preview.digest, workspace_grant_revision: workspaceGrantRevision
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

it.each(['renameDraft', 'archiveDraft', 'cloneDraft'] as const)(
  'retires the pending draft summary for %s when Settings closes',
  async operation => {
    const server = setup()
    const draft = { agentId: 'fixture-agent', name: 'Old draft', scope: 'project', revision: 'a'.repeat(64) }
    const preview = pendingWorkspaceBridge()
    const change = operation === 'cloneDraft' ? handlers.get('rex:cloneAgentDraft')! : server[operation]
    const pending = change(server.sender, draft.agentId, draft.scope, draft.revision, 'edit-1', 'New draft')
    expect(execFile.mock.lastCall?.[1]).toContain('--get-agent-revision')
    await preview.written
    server.cancelDraft(server.sender, 'edit-1')
    expect(preview.stdin.writableEnded).toBe(true)
    preview.reply({ status: 'agent_revision_ready', draft, lifecycle: 'draft', privateMemory: false })
    await expect(pending).resolves.toEqual({ status: 'cancelled' })
    expect(showMessageBox).not.toHaveBeenCalled()
    expect(execFile).toHaveBeenCalledOnce()
  }
)

it('duplicates only the reviewed draft revision after a native owner confirmation', async () => {
  const { sender, window } = setup()
  const cloneDraft = handlers.get('rex:cloneAgentDraft')!
  const draft = { agentId: 'fixture-agent', name: 'Old draft', scope: 'project', revision: 'a'.repeat(64) }
  const args = [draft.agentId, draft.scope, draft.revision, 'clone-1', 'Old draft copy']
  await expect(cloneDraft({ ...sender, senderFrame: {} }, ...args)).resolves.toEqual({ status: 'unavailable' })
  await expect(cloneDraft(sender, ...args.slice(0, 4), 'Hidden\u2028name')).resolves.toEqual({ status: 'unavailable' })
  stubAgentRevision(draft, 'draft', false, 'draft_conflict')
  await expect(cloneDraft(sender, draft.agentId, draft.scope, 'b'.repeat(64), 'clone-1', 'Old draft copy'))
    .resolves.toEqual({ status: 'conflict' })
  stubAgentRevision(draft, 'draft', false, 'draft_conflict')
  await expect(cloneDraft(sender, 'other-agent', ...args.slice(1))).resolves.toEqual({ status: 'conflict' })
  stubAgentRevision(draft, 'validated')
  await expect(cloneDraft(sender, ...args)).resolves.toEqual({ status: 'conflict' })
  expect(showMessageBox).not.toHaveBeenCalled()

  stubAgentRevision(draft, 'draft')
  showMessageBox.mockImplementationOnce(async () => {
    window.emit('hide')
    return { response: 1 }
  })
  await expect(cloneDraft(sender, ...args)).resolves.toEqual({ status: 'cancelled' })
  expect(execFile.mock.calls.every(call => call[1].includes('--get-agent-revision'))).toBe(true)

  showMessageBox.mockResolvedValueOnce({ response: 1 })
  stubAgentRevision(draft, 'draft')
  const bridge = pendingWorkspaceBridge()
  const cloning = cloneDraft(sender, ...args)
  await bridge.written
  const payload = bridge.payload()
  expect(payload.new_agent_id).toMatch(/^agent_[0-9a-f]{32}$/)
  expect(payload).toEqual({
    user: session.userId, session_id: session.sessionId, data_scope: 'private',
    action: 'clone_agent_draft', workspace: draft.scope, agent_id: draft.agentId,
    expected_revision: draft.revision, new_agent_id: payload.new_agent_id, name: 'Old draft copy',
    workspace_grant_revision: 'd'.repeat(32)
  })
  expect(execFile.mock.lastCall![1]).toContain('--clone-agent-draft')
  expect(showMessageBox.mock.lastCall![1].detail).toContain('are not copied')
  const copy = { agentId: payload.new_agent_id, scope: draft.scope, name: 'Old draft copy', revision: 'c'.repeat(64) }
  bridge.reply({ status: 'draft_ready', draft: copy })
  await expect(cloning).resolves.toEqual({ status: 'ready', draft: copy })

  showMessageBox.mockResolvedValueOnce({ response: 1 })
  stubAgentRevision(draft, 'draft')
  const mismatched = pendingWorkspaceBridge()
  const wrongCopy = cloneDraft(sender, ...args)
  await mismatched.written
  mismatched.reply({ status: 'draft_ready', draft: { ...copy, agentId: draft.agentId } })
  await expect(wrongCopy).resolves.toEqual({ status: 'unavailable' })
})

it('renames the exact private draft after a native owner confirmation', async () => {
  const { sender, renameDraft, list, window, cancelDraft } = setup()
  const draft = { agentId: 'fixture-agent', name: 'Old draft', scope: 'project', revision: 'a'.repeat(64) }
  const saved = { ...draft, name: 'New draft', revision: 'b'.repeat(64) }
  const listed = { status: 0, stdout: JSON.stringify({
    status: 'ready', definitionsAvailable: true, workspaces: [{ scope: 'project', allowed: true }],
    monitorCandidates: [], memoryAgents: [], draftAgents: [draft]
  }) }
  const args = [draft.agentId, draft.scope, draft.revision, 'edit-1', saved.name]
  await expect(renameDraft({ ...sender, senderFrame: {} }, ...args))
    .resolves.toEqual({ status: 'unavailable' })
  stubAgentRevision(draft, 'draft', false, 'draft_conflict')
  await expect(renameDraft(sender, draft.agentId, draft.scope, saved.revision, 'edit-1', saved.name))
    .resolves.toEqual({ status: 'conflict' })
  expect(showMessageBox).not.toHaveBeenCalled()
  const inventory = pendingWorkspaceBridge()
  const reading = list(sender, inventoryRequest)
  await inventory.written
  inventory.reply(JSON.parse(listed.stdout))
  const inventoryResult = await reading
  expect(inventoryResult).toMatchObject({ status: 'ready' })
  expect(inventoryResult).not.toHaveProperty('draftAgents')

  const invalidReview = pendingWorkspaceBridge()
  const rejected = renameDraft(sender, ...args)
  await invalidReview.written
  invalidReview.reply({ status: 'agent_revision_ready', draft, lifecycle: 'draft' })
  await expect(rejected).resolves.toEqual({ status: 'unavailable' })
  expect(showMessageBox).not.toHaveBeenCalled()

  stubAgentRevision(draft, 'draft')
  showMessageBox.mockImplementationOnce(async () => {
    window.emit('hide')
    return { response: 1 }
  })
  await expect(renameDraft(sender, ...args))
    .resolves.toEqual({ status: 'cancelled' })
  expect(spawnSync).not.toHaveBeenCalled()

  const preview = pendingWorkspaceBridge()
  const departedSettings = renameDraft(sender, ...args)
  await preview.written
  cancelDraft(sender, 'edit-1')
  preview.reply({ status: 'agent_revision_ready', draft, lifecycle: 'draft', privateMemory: false })
  await expect(departedSettings).resolves.toEqual({ status: 'cancelled' })
  expect(execFile.mock.calls.some(call => call[1].includes('--rename-agent'))).toBe(false)

  showMessageBox.mockResolvedValueOnce({ response: 1 })
  stubAgentRevision(draft, 'draft')
  const bridge = pendingWorkspaceBridge()
  const pending = renameDraft(sender, ...args)
  await bridge.written
  expect(execFile.mock.lastCall![1]).toContain('--rename-agent')
  expect(showMessageBox.mock.lastCall![1].detail).toContain('New name: New draft')
  expect(bridge.payload()).toEqual({
    user: session.userId, session_id: session.sessionId, data_scope: 'private',
    action: 'rename_agent_draft', workspace: draft.scope, agent_id: draft.agentId,
    expected_revision: draft.revision, name: saved.name, workspace_grant_revision: 'd'.repeat(32)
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
    stdin.once('data', () => queueMicrotask(() => done(null, JSON.stringify({ workspaceGrantRevision, ...result }))))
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
    expected_revision: draft.revision, workspace_grant_revision: workspaceGrantRevision,
    field: 'purpose', text: 'New purpose'
  })
  bridge.reply({ status: 'draft_text_saved', draft: saved, text: 'New purpose' })
  await expect(update).resolves.toEqual({ status: 'ready', draft: saved })
})

it.each([undefined, 'invalid'])('refuses to open a draft review without a valid grant (%s)', async revision => {
  const { sender, setDraftText } = setup()
  const draft = { agentId: 'fixture-agent', name: 'Fixture', scope: 'project', revision: 'a'.repeat(64) }
  mockDraftTextReply({ status: 'draft_text_ready', draft, purpose: 'Old purpose', instructions: null,
    wallSeconds: 60, workspaceGrantRevision: revision })

  await expect(setDraftText(sender, draft.agentId, draft.scope, draft.revision, 'edit-1', 'purpose', 'New purpose'))
    .resolves.toEqual({ status: 'unavailable' })
  expect(showMessageBox).not.toHaveBeenCalled()
  expect(execFile).toHaveBeenCalledOnce()
})

it('discards a native draft review answer after the matching Settings request retires', async () => {
  const { sender, setDraftText, cancelDraft } = setup()
  const draft = { agentId: 'fixture-agent', name: 'Fixture', scope: 'project', revision: 'a'.repeat(64) }
  mockDraftTextReply({ status: 'draft_text_ready', draft, purpose: 'Old purpose', instructions: null, wallSeconds: 60 }, true)
  let answerReview!: (value: { response: number }) => void
  showMessageBox.mockImplementationOnce(() => new Promise(resolve => { answerReview = resolve }))

  const saving = setDraftText(sender, draft.agentId, draft.scope, draft.revision, 'edit-1', 'purpose', 'New purpose')
  await vi.waitFor(() => expect(showMessageBox).toHaveBeenCalledOnce())
  cancelDraft(sender, 'edit-1')
  answerReview({ response: 1 })

  await expect(saving).resolves.toEqual({ status: 'cancelled' })
  expect(execFile).toHaveBeenCalledOnce()
  expect(execFile.mock.lastCall![1]).toContain('--get-agent-draft-text')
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
      expected_revision: draft.revision, workspace_grant_revision: workspaceGrantRevision, seconds: 25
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
      expected_revision: draft.revision, workspace_grant_revision: workspaceGrantRevision, allowed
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
      expected_revision: draft.revision, workspace_grant_revision: workspaceGrantRevision, tool_calls: 0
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
      expected_revision: draft.revision, workspace_grant_revision: workspaceGrantRevision, field, tokens: 0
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
      expected_revision: draft.revision, workspace_grant_revision: workspaceGrantRevision, read_retries: 0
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
      expected_revision: draft.revision, workspace_grant_revision: workspaceGrantRevision, allowed
    })
    bridge.reply({ status: 'draft_private_memory_saved', draft: saved, privateMemory })
    await expect(operation).resolves.toEqual(privateMemory === allowed ? { status: 'ready', draft: saved } : { status: 'unavailable' })
  }
})

it('archives only the exact draft confirmed from the current owner window', async () => {
  const { sender, archiveDraft, window } = setup()
  const draft = { agentId: 'fixture-agent', name: 'Old draft', scope: 'project', revision: 'a'.repeat(64) }
  const args = [draft.agentId, draft.scope, draft.revision, 'archive-1']
  await expect(archiveDraft({ ...sender, senderFrame: {} }, ...args))
    .resolves.toEqual({ status: 'unavailable' })
  stubAgentRevision(draft, 'draft', false, 'draft_conflict')
  await expect(archiveDraft(sender, draft.agentId, draft.scope, 'b'.repeat(64), 'archive-1'))
    .resolves.toEqual({ status: 'conflict' })
  expect(showMessageBox).not.toHaveBeenCalled()

  stubAgentRevision(draft, 'draft')
  showMessageBox.mockImplementationOnce(async () => {
    window.emit('hide')
    return { response: 1 }
  })
  await expect(archiveDraft(sender, ...args))
    .resolves.toEqual({ status: 'cancelled' })
  expect(spawnSync).not.toHaveBeenCalled()

  showMessageBox.mockResolvedValueOnce({ response: 1 })
  stubAgentRevision(draft, 'draft')
  const bridge = pendingWorkspaceBridge()
  const pending = archiveDraft(sender, ...args)
  await bridge.written
  expect(execFile.mock.lastCall![1]).toContain('--archive-agent')
  expect(showMessageBox.mock.lastCall![1]).toMatchObject({ message: 'Archive this agent draft?', defaultId: 0 })
  expect(bridge.payload()).toEqual({
    user: session.userId, session_id: session.sessionId, data_scope: 'private', action: 'archive_agent_draft',
    workspace: draft.scope, agent_id: draft.agentId, expected_revision: draft.revision,
    workspace_grant_revision: 'd'.repeat(32)
  })
  bridge.reply({ status: 'draft_archived' })
  await expect(pending).resolves.toEqual({ status: 'archived' })

  showMessageBox.mockResolvedValueOnce({ response: 1 })
  stubAgentRevision(draft, 'draft')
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
    storedAutomation: 'both', privateReference: 'must not leave main'
  })
  expect(checked.result)
    .toEqual({ status: 'ready', capabilities: 'unknown_capability', skills: 'resolved', model: 'local_policy',
      configuredModel: 'outside_allowlist', residentModel: 'not_applicable', runtimePolicy: 'blocked', storedAutomation: 'both' })
  expect(checked.payload).toEqual({
    user: session.userId, session_id: session.sessionId, data_scope: 'private',
    action: 'inspect_agent_draft_references', workspace: 'project', agent_id: 'agent',
    expected_revision: revision
  })
  expect((await inspect({ status: 'draft_conflict' })).result).toEqual({ status: 'conflict' })
  expect((await inspect({
    status: 'draft_references_checked', capabilities: 'resolved', skills: 'none', model: 'local_policy',
    configuredModel: 'matches_configuration', residentModel: 'busy', runtimePolicy: 'supported',
    storedAutomation: { route: 'private' }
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

it.each(['resolved', 'unknown_capability'])('removes only a capability from the exact native-reviewed %s draft', async (capabilities) => {
  const { sender, inspectDraft, removeDraftCapability, cancelDraft } = setup()
  const draft = { agentId: 'agent', scope: 'project', revision: 'a'.repeat(64), name: 'Fixture' }
  const saved = { ...draft, revision: 'b'.repeat(64) }
  const target = [draft.agentId, draft.scope, draft.revision, 'remove-1'] as const
  const capabilityId = 'timekeeping_read'
  const preview = { status: 'draft_references_checked', capabilities, skills: 'none',
    model: 'none', configuredModel: 'not_applicable', residentModel: 'not_applicable', runtimePolicy: 'supported',
    draft, removableCapabilities: [capabilityId], workspaceGrantRevision }

  const read = pendingWorkspaceBridge()
  const review = inspectDraft(sender, ...target)
  await read.written
  read.reply({ ...preview, privateReference: 'private' })
  await expect(review).resolves.toEqual({
    status: 'ready', capabilities, skills: 'none', model: 'none',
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
      expected_revision: draft.revision, workspace_grant_revision: workspaceGrantRevision, capability_id: capabilityId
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

it('keeps the unknown-allowance review binding in main and checks the exact removal receipt', async () => {
  const { sender, inspectDraft, removeDraftCapability } = setup()
  const draft = { agentId: 'agent', scope: 'project', revision: 'a'.repeat(64), name: 'Fixture' }
  const saved = { ...draft, revision: 'b'.repeat(64) }
  const target = [draft.agentId, draft.scope, draft.revision, 'remove-unknown'] as const
  const digest = 'c'.repeat(64)
  const preview = { status: 'draft_references_checked', capabilities: 'unknown_capability',
    skills: 'none', model: 'none', configuredModel: 'not_applicable', residentModel: 'not_applicable',
    runtimePolicy: 'supported', draft, workspaceGrantRevision,
    unknownAllowances: { count: 2, digest, hiddenId: 'private-retired-rule' } }
  const inspection = pendingWorkspaceBridge()
  const read = inspectDraft(sender, ...target)
  await inspection.written
  inspection.reply(preview)
  await expect(read).resolves.toEqual({
    status: 'ready', capabilities: 'unknown_capability', skills: 'none', model: 'none',
    configuredModel: 'not_applicable', residentModel: 'not_applicable', runtimePolicy: 'supported',
    unknownAllowanceCount: 2
  })

  for (const group of [{ count: 0, digest }, { count: 1.5, digest }, { count: 2, digest: 'invalid' }]) {
    const preflight = pendingWorkspaceBridge()
    const result = removeDraftCapability(sender, ...target, null)
    await preflight.written
    preflight.reply({ ...preview, unknownAllowances: group })
    await expect(result).resolves.toEqual({ status: 'unavailable' })
  }
  expect(showMessageBox).not.toHaveBeenCalled()

  showMessageBox.mockResolvedValueOnce({ response: 0 })
  const cancelledPreflight = pendingWorkspaceBridge()
  const declined = removeDraftCapability(sender, ...target, null)
  await cancelledPreflight.written
  cancelledPreflight.reply(preview)
  await expect(declined).resolves.toEqual({ status: 'cancelled' })
  expect(execFile).toHaveBeenCalledTimes(5)

  for (const removedCount of [1, 2]) {
    showMessageBox.mockResolvedValueOnce({ response: 1 })
    const preflight = pendingWorkspaceBridge()
    const write = pendingWorkspaceBridge()
    const result = removeDraftCapability(sender, ...target, null)
    await preflight.written
    preflight.reply(preview)
    await write.written
    expect(showMessageBox.mock.lastCall![1]).toMatchObject({
      defaultId: 0, detail: 'Agent: Fixture (agent)\nWorkspace: project\n\nRemove all unrecognized allow rules (2). Existing denies will be kept.'
    })
    expect(execFile.mock.lastCall![1]).toContain('--remove-unknown-agent-draft-allowances')
    expect(write.payload()).toMatchObject({
      action: 'remove_unknown_agent_draft_allowances', agent_id: draft.agentId, workspace: draft.scope,
      expected_revision: draft.revision, workspace_grant_revision: workspaceGrantRevision, reviewed_allowances: digest
    })
    write.reply({ status: 'draft_unknown_allowances_removed', draft: saved, removedCount })
    await expect(result).resolves.toEqual(removedCount === 2 ? { status: 'ready', draft: saved } : { status: 'unavailable' })
  }
})

it('keeps the procedure removal binding in main and requires an exact confirmed receipt', async () => {
  const { sender, inspectDraft, removeObsoleteProcedures, cancelDraft } = setup()
  const draft = { agentId: 'agent', scope: 'project', revision: 'a'.repeat(64), name: 'Fixture' }
  const saved = { ...draft, revision: 'b'.repeat(64) }
  const target = [draft.agentId, draft.scope, draft.revision, 'remove-obsolete'] as const
  const digest = 'c'.repeat(64)
  const preview = { status: 'draft_references_checked', capabilities: 'deny_only', skills: 'unavailable',
    model: 'none', configuredModel: 'not_applicable', residentModel: 'not_applicable', runtimePolicy: 'supported',
    draft, workspaceGrantRevision, obsoleteProcedures: { count: 2, digest, privateReference: 'private-fixture-procedure' } }

  const inspection = pendingWorkspaceBridge()
  const inspected = inspectDraft(sender, ...target)
  await inspection.written
  inspection.reply(preview)
  await expect(inspected).resolves.toEqual({
    status: 'ready', capabilities: 'deny_only', skills: 'unavailable', model: 'none',
    configuredModel: 'not_applicable', residentModel: 'not_applicable', runtimePolicy: 'supported', obsoleteProcedureCount: 2
  })

  const retired = pendingWorkspaceBridge()
  const retiredRead = removeObsoleteProcedures(sender, ...target)
  await retired.written
  cancelDraft(sender, target[3])
  retired.reply(preview)
  await expect(retiredRead).resolves.toEqual({ status: 'cancelled' })

  const invalid = pendingWorkspaceBridge()
  const invalidRead = removeObsoleteProcedures(sender, ...target)
  await invalid.written
  invalid.reply({ ...preview, skills: 'resolved' })
  await expect(invalidRead).resolves.toEqual({ status: 'unavailable' })
  expect(showMessageBox).not.toHaveBeenCalled()

  for (const removedCount of [1, 2]) {
    showMessageBox.mockResolvedValueOnce({ response: 1 })
    const preflight = pendingWorkspaceBridge()
    const write = pendingWorkspaceBridge()
    const result = removeObsoleteProcedures(sender, ...target)
    await preflight.written
    preflight.reply(preview)
    await write.written
    expect(showMessageBox.mock.lastCall![1]).toMatchObject({
      defaultId: 0, detail: 'Agent: Fixture (agent)\nWorkspace: project\n\nRemove the reviewed invalid or missing procedure references (2).'
    })
    expect(execFile.mock.lastCall![1]).toContain('--remove-obsolete-agent-draft-procedures')
    expect(write.payload()).toMatchObject({ action: 'remove_obsolete_agent_draft_procedures',
      agent_id: draft.agentId, workspace: draft.scope, expected_revision: draft.revision,
      workspace_grant_revision: workspaceGrantRevision, reviewed_procedures: digest })
    write.reply({ status: 'draft_obsolete_procedures_removed', draft: saved, removedCount })
    await expect(result).resolves.toEqual(removedCount === 2 ? { status: 'ready', draft: saved } : { status: 'unavailable' })
  }
})

it.each(['approval', 'delegation'])('exposes only the fixed %s policy blocker and rejects inconsistent responses', async policy => {
  const { sender, inspectDraft } = setup()
  const target = ['agent', 'project', 'a'.repeat(64), `${policy}-policy`] as const
  const blocker = `${policy}PolicyBlocked`
  const projection = { capabilities: 'none', skills: 'none', model: 'none',
    configuredModel: 'not_applicable', residentModel: 'not_applicable', runtimePolicy: 'blocked',
    [blocker]: true }
  const preview = { ...projection, status: 'draft_references_checked', [`${policy}Policy`]: 'synthetic-rule' }

  const read = pendingWorkspaceBridge()
  const inspected = inspectDraft(sender, ...target)
  await read.written
  read.reply(preview)
  await expect(inspected).resolves.toEqual({ ...projection, status: 'ready' })

  for (const invalidPreview of [
    { ...preview, [blocker]: 'synthetic-rule' },
    { ...preview, [blocker]: false },
    { ...preview, runtimePolicy: 'supported' }
  ]) {
    const invalid = pendingWorkspaceBridge()
    const result = inspectDraft(sender, ...target)
    await invalid.written
    invalid.reply(invalidPreview)
    await expect(result).resolves.toEqual({ status: 'unavailable' })
  }
  expect(showMessageBox).not.toHaveBeenCalled()
})

it.each([
  ['verification', 'verification policy'],
  ['resourceLimits', 'unsupported resource limits'],
  ['readRetries', 'unsupported retry settings'],
  ['privateMemory', 'unsupported private memory settings'],
  ['delegation', 'unsupported delegation settings']
] as const)('confirms the current unsupported %s category and verifies the removal receipt', async (policy, label) => {
  const { sender, inspectDraft, clearDraftPolicy, cancelDraft } = setup()
  const draft = { agentId: 'agent', scope: 'project', revision: 'a'.repeat(64), name: 'Fixture' }
  const saved = { ...draft, revision: 'b'.repeat(64) }
  const target = [draft.agentId, draft.scope, draft.revision, 'clear-policy'] as const
  const projection = { capabilities: 'none', skills: 'none', model: 'none',
    configuredModel: 'not_applicable', residentModel: 'not_applicable', runtimePolicy: 'blocked',
    ...(policy === 'delegation' && { delegationPolicyBlocked: true }),
    unsupportedPolicies: [policy, 'audit'] }
  const preview = { ...projection, status: 'draft_references_checked', draft, workspaceGrantRevision,
    privatePolicy: 'synthetic-rule' }

  const inspection = pendingWorkspaceBridge()
  const inspected = inspectDraft(sender, ...target)
  await inspection.written
  inspection.reply(preview)
  await expect(inspected).resolves.toEqual({ ...projection, status: 'ready' })

  await expect(clearDraftPolicy(sender, ...target, 'approval')).resolves.toEqual({ status: 'unavailable' })
  for (const invalidPreview of [
    { ...preview, unsupportedPolicies: [policy, policy] },
    { ...preview, unsupportedPolicies: [policy, 'synthetic-rule'] },
    { ...preview, unsupportedPolicies: ['audit'] },
    { ...preview, runtimePolicy: 'supported' },
    { ...preview, draft: saved },
    ...(policy === 'delegation' ? [{ ...preview, delegationPolicyBlocked: undefined }] : [])
  ]) {
    const preflight = pendingWorkspaceBridge()
    const result = clearDraftPolicy(sender, ...target, policy)
    await preflight.written
    preflight.reply(invalidPreview)
    await expect(result).resolves.toEqual({ status: 'unavailable' })
  }
  expect(showMessageBox).not.toHaveBeenCalled()

  const retiredRead = pendingWorkspaceBridge()
  const retired = clearDraftPolicy(sender, ...target, policy)
  await retiredRead.written
  cancelDraft(sender, target[3])
  retiredRead.reply(preview)
  await expect(retired).resolves.toEqual({ status: 'cancelled' })
  expect(showMessageBox).not.toHaveBeenCalled()

  showMessageBox.mockResolvedValueOnce({ response: 0 })
  const declinedRead = pendingWorkspaceBridge()
  const declined = clearDraftPolicy(sender, ...target, policy)
  await declinedRead.written
  declinedRead.reply(preview)
  await expect(declined).resolves.toEqual({ status: 'cancelled' })
  expect(execFile.mock.lastCall![1]).toContain('--inspect-agent-draft-references')

  for (const [receipt, expected] of [
    [{ status: 'draft_policy_cleared', draft: saved, policy: 'audit' }, { status: 'unavailable' }],
    [{ status: 'draft_conflict' }, { status: 'conflict' }],
    [{ status: 'draft_policy_cleared', draft: saved, policy }, { status: 'ready', draft: saved }]
  ] as const) {
    showMessageBox.mockResolvedValueOnce({ response: 1 })
    const preflight = pendingWorkspaceBridge()
    const write = pendingWorkspaceBridge()
    const result = clearDraftPolicy(sender, ...target, policy)
    await preflight.written
    preflight.reply(preview)
    await write.written
    expect(showMessageBox.mock.lastCall![1]).toMatchObject({
      defaultId: 0, message: `Remove ${label} from this agent draft?`,
      detail: expect.stringContaining('Agent: Fixture (agent)\nWorkspace: project')
    })
    if (policy === 'privateMemory') {
      expect(showMessageBox.mock.lastCall![1]).toMatchObject({
        detail: expect.stringContaining('Private memory access will be off. Saved notes will be kept.')
      })
    }
    if (policy === 'delegation') {
      expect(showMessageBox.mock.lastCall![1]).toMatchObject({
        detail: expect.stringContaining('This draft will have no delegation targets.')
      })
    }
    expect(execFile.mock.lastCall![1]).toContain('--clear-agent-draft-policy')
    expect(write.payload()).toMatchObject({ action: 'clear_agent_draft_policy', agent_id: draft.agentId,
      workspace: draft.scope, expected_revision: draft.revision, workspace_grant_revision: workspaceGrantRevision, policy })
    write.reply(receipt)
    await expect(result).resolves.toEqual(expected)
  }
})

it.each(['link', 'unlink'] as const)('reviews a procedure %s in native confirmation and verifies the exact receipt', async (edit) => {
  const { sender, addProcedure, removeProcedure, cancelDraft } = setup()
  const update = edit === 'link' ? addProcedure : removeProcedure
  const previewFlag = edit === 'link' ? '--get-agent-draft-procedure' : '--get-agent-draft-procedure-removal'
  const writeAction = edit === 'link' ? 'add_agent_draft_procedure' : 'remove_agent_draft_procedure'
  const draft = { agentId: 'agent', scope: 'project', revision: 'a'.repeat(64), name: 'Fixture' }
  const saved = { ...draft, revision: 'b'.repeat(64) }
  const target = [draft.agentId, draft.scope, draft.revision, 'link-procedure', 'Private procedure'] as const
  const digest = 'c'.repeat(64)
  const preview = { status: edit === 'link' ? 'draft_procedure_ready' : 'draft_procedure_removal_ready',
    draft, procedureVersion: 'v1', reviewDigest: digest, workspaceGrantRevision }

  const retired = pendingWorkspaceBridge()
  const retiredRead = update(sender, ...target)
  await retired.written
  cancelDraft(sender, target[3])
  retired.reply(preview)
  await expect(retiredRead).resolves.toEqual({ status: 'cancelled' })
  expect(showMessageBox).not.toHaveBeenCalled()

  const declined = pendingWorkspaceBridge()
  showMessageBox.mockResolvedValueOnce({ response: 0 })
  const declinedReview = update(sender, ...target)
  await declined.written
  declined.reply(preview)
  await expect(declinedReview).resolves.toEqual({ status: 'cancelled' })
  expect(execFile.mock.lastCall![1]).toContain(previewFlag)

  for (const receiptDigest of ['d'.repeat(64), digest]) {
    showMessageBox.mockResolvedValueOnce({ response: 1 })
    const preflight = pendingWorkspaceBridge()
    const write = pendingWorkspaceBridge()
    const result = update(sender, ...target)
    await preflight.written
    preflight.reply(preview)
    await write.written
    expect(showMessageBox.mock.lastCall![1]).toMatchObject({
      defaultId: 0,
      buttons: ['Cancel', edit === 'link' ? 'Link to draft' : 'Remove link'],
      detail: expect.stringContaining('Procedure: Private procedure\nVersion: v1')
    })
    if (edit === 'unlink') expect(showMessageBox.mock.lastCall![1].detail).toContain('The stored procedure is kept.')
    expect(execFile.mock.lastCall![1]).toContain('--' + writeAction.replaceAll('_', '-'))
    expect(write.payload()).toMatchObject({ action: writeAction,
      agent_id: draft.agentId, workspace: draft.scope, expected_revision: draft.revision,
      procedure_name: target[4], reviewed_procedure: digest, workspace_grant_revision: workspaceGrantRevision })
    write.reply({ status: edit === 'link' ? 'draft_procedure_added' : 'draft_procedure_removed',
      draft: saved, reviewDigest: receiptDigest })
    await expect(result).resolves.toEqual(receiptDigest === digest
      ? { status: 'ready', draft: saved } : { status: 'unavailable' })
  }
})

it('releases all draft reference edit channels when the window closes', () => {
  const { window } = setup()
  const channels = [
    'rex:addAgentDraftProcedure',
    'rex:removeAgentDraftProcedure',
    'rex:removeObsoleteAgentDraftProcedures',
    'rex:removeAgentDraftCapability'
  ]
  expect(channels.filter(channel => handlers.has(channel))).toEqual(channels)
  window.emit('closed')
  expect(channels.filter(channel => handlers.has(channel))).toEqual([])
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
    [{ status: 'draft_validated', draft, storedAutomation: 'notifications', privateRoute: 'private' }, 'validated']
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
    await expect(pending).resolves.toEqual({ status, ...(status === 'validated' && { storedAutomation: 'notifications' }) })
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

it.each(['cancel', 'blur', 'confirmed'])('clears exact draft automation only after review: %s', async scenario => {
  const { sender, clearDraftAutomation, window } = setup()
  const draft = { agentId: 'reader', scope: 'project', name: 'Reader', revision: 'a'.repeat(64) }
  const target = { agent_id: draft.agentId, workspace: draft.scope, expected_revision: draft.revision }
  const owner = { user: session.userId, session_id: session.sessionId, data_scope: 'private' }
  const preview = pendingWorkspaceBridge()
  const write = scenario === 'confirmed' ? pendingWorkspaceBridge() : undefined
  showMessageBox.mockResolvedValue({ response: scenario === 'cancel' ? 0 : 1 })
  const pending = clearDraftAutomation(sender, draft.agentId, draft.scope, draft.revision, 'request-1')
  await preview.written
  expect(execFile.mock.lastCall![1]).toContain('--review-agent-draft-automation')
  expect(preview.payload()).toEqual({ ...owner, ...target, action: 'review_agent_draft_automation' })
  if (scenario === 'blur') {
    window.emit('blur')
    expect(preview.stdin.writableEnded).toBe(true)
  }
  preview.reply({ status: 'draft_automation_ready', draft, storedAutomation: 'both', privateData: 'withheld',
    workspaceGrantRevision })
  if (scenario === 'blur') {
    await expect(pending).resolves.toEqual({ status: 'cancelled' })
    expect(showMessageBox).not.toHaveBeenCalled()
  } else {
    await vi.waitFor(() => expect(showMessageBox).toHaveBeenCalledOnce())
    expect(showMessageBox.mock.lastCall![1]).toMatchObject({
      defaultId: 0, detail: expect.stringContaining('Saved triggers and notification settings will be removed')
    })
    expect(showMessageBox.mock.lastCall![1].detail).not.toContain('withheld')
  }
  if (write) {
    await write.written
    expect(execFile.mock.lastCall![1]).toContain('--clear-agent-draft-automation')
    expect(write.payload()).toEqual({ ...owner, ...target, action: 'clear_agent_draft_automation',
      workspace_grant_revision: workspaceGrantRevision })
    const saved = { ...draft, revision: 'b'.repeat(64) }
    write.reply({ status: 'draft_automation_cleared', draft: saved })
    await expect(pending).resolves.toEqual({ status: 'ready', draft: saved })
  } else {
    await expect(pending).resolves.toEqual({ status: 'cancelled' })
    expect(execFile).toHaveBeenCalledOnce()
  }
})

it.each(['cancel', 'blur', 'confirmed', 'unverified', 'unsupported'])('reviews an inactive draft setting: %s', async scenario => {
  const { sender, setDraftAutomation, window } = setup()
  const draft = { agentId: 'reader', scope: 'project', name: 'Reader', revision: 'a'.repeat(64) }
  const adding = scenario === 'unsupported'
  const preview = pendingWorkspaceBridge()
  const write = scenario === 'confirmed' || scenario === 'unverified' ? pendingWorkspaceBridge() : undefined
  showMessageBox.mockResolvedValue({ response: scenario === 'cancel' ? 0 : 1 })
  const pending = setDraftAutomation(sender, draft.agentId, draft.scope, draft.revision, 'request-1', 'inboxNotice', adding)
  await preview.written
  if (scenario === 'blur') window.emit('blur')
  preview.reply({ status: 'draft_text_ready', draft, purpose: null, instructions: null,
    wallSeconds: 60, manualTrigger: true, inboxNotice: null, privateRoute: 'withheld', workspaceGrantRevision })
  if (scenario === 'blur' || scenario === 'unsupported') {
    await expect(pending).resolves.toEqual({ status: scenario === 'blur' ? 'cancelled' : 'unavailable' })
    expect(showMessageBox).not.toHaveBeenCalled()
    expect(execFile).toHaveBeenCalledOnce()
    return
  }
  await vi.waitFor(() => expect(showMessageBox).toHaveBeenCalledOnce())
  expect(showMessageBox.mock.lastCall![1]).toMatchObject({
    defaultId: 0, message: 'Remove the existing notification settings from this agent draft?',
    detail: expect.stringContaining('Reader (reader)')
  })
  if (!write) {
    await expect(pending).resolves.toEqual({ status: 'cancelled' })
    expect(execFile).toHaveBeenCalledOnce()
    return
  }
  await write.written
  expect(execFile.mock.lastCall![1]).toContain('--set-agent-draft-automation')
  expect(write.payload()).toEqual({ user: session.userId, session_id: session.sessionId, data_scope: 'private',
    action: 'set_agent_draft_automation', agent_id: draft.agentId, workspace: draft.scope,
    expected_revision: draft.revision, workspace_grant_revision: workspaceGrantRevision, field: 'inboxNotice', selected: false })
  const saved = { ...draft, revision: 'b'.repeat(64) }
  write.reply({ status: 'draft_automation_saved', draft: saved, inboxNotice: scenario === 'unverified' })
  await expect(pending).resolves.toEqual(scenario === 'confirmed' ? { status: 'ready', draft: saved } : { status: 'unavailable' })
})

it('skips the native draft approval when current references fail review', async () => {
  const { sender, approveDraft } = setup()
  const preview = pendingWorkspaceBridge()
  const approval = approveDraft(sender, 'agent', 'project', 'a'.repeat(64), 'request-1')
  await preview.written
  preview.reply({ status: 'draft_validation_blocked' })
  await expect(approval).resolves.toEqual({ status: 'blocked' })
  expect(showMessageBox).not.toHaveBeenCalled()
  expect(execFile).toHaveBeenCalledOnce()
})

it('approves only the exact validated revision from a current owner confirmation', async () => {
  const { sender, window, approveDraft } = setup()
  const draft = { agentId: 'agent', name: 'Fixture', scope: 'project', revision: 'a'.repeat(64) }
  const saved = { ...draft, revision: 'b'.repeat(64) }
  const approvalDigest = 'c'.repeat(64)
  const args = [draft.agentId, draft.scope, draft.revision, 'request-1']
  async function finishPreview(preview: ReturnType<typeof pendingWorkspaceBridge>, revision = draft.revision) {
    await preview.written
    expect(execFile.mock.lastCall![1]).toContain('--get-validated-agent-draft')
    expect(preview.payload()).toEqual({
      action: 'get_validated_agent_draft', user: session.userId, session_id: session.sessionId,
      data_scope: 'private', agent_id: draft.agentId, workspace: draft.scope, expected_revision: revision
    })
    preview.reply({ status: 'draft_approval_ready', draft: { ...draft, privateValue: 'withheld' },
      workspaceGrantRevision, approvalDigest })
  }
  await expect(approveDraft({ ...sender, senderFrame: {} }, ...args)).resolves.toEqual({ status: 'unavailable' })
  expect(execFile).not.toHaveBeenCalled()
  const stalePreview = pendingWorkspaceBridge()
  const stale = approveDraft(sender, draft.agentId, draft.scope, saved.revision, 'request-1')
  await finishPreview(stalePreview, saved.revision)
  await expect(stale).resolves.toEqual({ status: 'unavailable' })
  expect(showMessageBox).not.toHaveBeenCalled()
  showMessageBox.mockResolvedValueOnce({ response: 0 })
  const cancelledPreview = pendingWorkspaceBridge()
  const cancelled = approveDraft(sender, ...args)
  await finishPreview(cancelledPreview)
  await expect(cancelled).resolves.toEqual({ status: 'cancelled' })
  expect(execFile).toHaveBeenCalledTimes(2)

  showMessageBox.mockResolvedValue({ response: 1 })
  const preview = pendingWorkspaceBridge()
  const bridge = pendingWorkspaceBridge()
  const pending = approveDraft(sender, ...args, { user: 'ignored' })
  await finishPreview(preview)
  await bridge.written
  expect(bridge.payload()).toEqual({
    user: session.userId, session_id: session.sessionId, data_scope: 'private',
    action: 'approve_agent_draft', agent_id: draft.agentId, workspace: draft.scope,
    expected_revision: draft.revision, workspace_grant_revision: workspaceGrantRevision, confirmed_approval: approvalDigest
  })
  expect(execFile.mock.lastCall![1]).toContain('--approve-agent')
  expect(showMessageBox.mock.lastCall![1]).toMatchObject({
    defaultId: 0, message: 'Approve this validated agent draft?'
  })
  expect(showMessageBox.mock.lastCall![1].detail).not.toContain('withheld')
  bridge.reply({ status: 'draft_approved', draft: { ...saved, privateValue: 'withheld' } })
  await expect(pending).resolves.toEqual({ status: 'approved', draft: saved })

  const retiredPreview = pendingWorkspaceBridge()
  const retiredBridge = pendingWorkspaceBridge()
  const retired = approveDraft(sender, ...args)
  await finishPreview(retiredPreview)
  await retiredBridge.written
  window.emit('blur')
  expect(retiredBridge.stdin.writableEnded).toBe(true)
  retiredBridge.reply({ status: 'draft_approved', draft: saved })
  await expect(retired).resolves.toEqual({ status: 'unavailable' })
  expect(spawnSync).not.toHaveBeenCalled()
})

it('requires separate native confirmation before submitting approved activation to Core', async () => {
  const { sender, activateDraft, cancelDraft, contents } = setup()
  const draft = { agentId: 'agent', name: 'Fixture', scope: 'project', revision: 'a'.repeat(64) }
  const activationDigest = 'c'.repeat(64)
  const args = [draft.agentId, draft.scope, draft.revision, 'request-1']
  function startActivation(status = 'draft_activation_ready') {
    const preview = pendingWorkspaceBridge()
    const pending = activateDraft(sender, ...args)
    return {
      pending,
      ready: preview.written.then(() => {
        expect(execFile.mock.lastCall![1]).toContain('--get-approved-agent-draft')
        expect(preview.payload()).toEqual({
          action: 'get_approved_agent_draft', user: session.userId, session_id: session.sessionId,
          data_scope: 'private', agent_id: draft.agentId, workspace: draft.scope,
          expected_revision: draft.revision
        })
        preview.reply({ status, draft, activationDigest, storedAutomation: 'both', privateRoute: 'must stay private' })
      })
    }
  }
  const wrongPreview = startActivation('draft_approval_ready')
  await wrongPreview.ready
  await expect(wrongPreview.pending).resolves.toEqual({ status: 'unavailable' })
  expect(showMessageBox).not.toHaveBeenCalled()
  showMessageBox.mockResolvedValueOnce({ response: 1 })
  const stale = startActivation()
  await stale.ready
  expect(showMessageBox).toHaveBeenCalledTimes(1)
  contents.emit('did-start-navigation', { isMainFrame: true })
  await expect(stale.pending).resolves.toEqual({ status: 'cancelled' })
  expect(execFile).toHaveBeenCalledTimes(2)
  showMessageBox.mockResolvedValueOnce({ response: 1 })
  const departedSettings = startActivation()
  await departedSettings.ready
  expect(showMessageBox).toHaveBeenCalledTimes(2)
  cancelDraft(sender, 'request-1')
  await expect(departedSettings.pending).resolves.toEqual({ status: 'cancelled' })
  expect(execFile).toHaveBeenCalledTimes(3)
  showMessageBox.mockResolvedValueOnce({ response: 1 })
  const activation = startActivation()
  const bridge = pendingWorkspaceBridge()
  await activation.ready
  await bridge.written
  cancelDraft(sender, 'different-request')
  cancelDraft({ ...sender, senderFrame: {} }, 'request-1')
  expect(bridge.stdin.writableEnded).toBe(false)
  expect(showMessageBox.mock.lastCall![1]).toMatchObject({
    message: 'Activate this approved agent?', defaultId: 0,
    detail: expect.stringContaining('Saved triggers and notification settings stay inactive.')
  })
  expect(showMessageBox.mock.lastCall![1].detail).toContain('each require separate approval in Context & Privacy.')
  expect(showMessageBox.mock.lastCall![1].detail).not.toContain('must stay private')
  expect(execFile.mock.lastCall![1]).toContain('--activate-agent')
  expect(bridge.payload()).toMatchObject({
    action: 'activate_agent_draft', user: session.userId, agent_id: draft.agentId,
    workspace: draft.scope, expected_revision: draft.revision, confirmed_activation: activationDigest
  })
  bridge.reply({ status: 'activated', details: 'private' })
  await expect(activation.pending).resolves.toEqual({ status: 'activated' })
  expect(spawnSync).not.toHaveBeenCalled()
})

it.each((['approveDraft', 'activateDraft', 'resumeAgent', 'reapproveAgent', 'pause', 'revoke', 'private_memory'] as const).flatMap(operation =>
  ['blur', 'navigation', 'settings exit'].map(reason => ({ operation, reason }))
))('discards $operation preview retired by $reason', async ({ operation, reason }) => {
  const server = setup()
  const { sender, cancelDraft, contents, window } = server
  const draft = { agentId: 'agent', name: 'Fixture', scope: 'project', revision: 'a'.repeat(64) }
  const preview = pendingWorkspaceBridge()
  const args = [sender, draft.agentId, draft.scope, draft.revision, 'request-1']
  const pending = operation === 'pause' || operation === 'revoke' || operation === 'private_memory'
    ? server.restrictAgent(...args, operation) : server[operation](...args)
  expect(execFile).toHaveBeenCalledOnce()
  await preview.written
  cancelDraft(sender, 'different-request')
  expect(preview.stdin.writableEnded).toBe(false)
  if (reason === 'blur') window.emit('blur')
  else if (reason === 'navigation') contents.emit('did-start-navigation', { isMainFrame: true })
  else cancelDraft(sender, 'request-1')
  expect(preview.stdin.writableEnded).toBe(true)
  const status = operation === 'approveDraft' ? 'draft_approval_ready'
    : operation === 'activateDraft' ? 'draft_activation_ready'
      : operation === 'resumeAgent' ? 'draft_resume_ready' : 'agent_revision_ready'
  preview.reply({ status, draft, lifecycle: 'active', privateMemory: true })
  await expect(pending).resolves.toEqual({ status: 'cancelled' })
  expect(showMessageBox).not.toHaveBeenCalled()
  expect(execFile).toHaveBeenCalledTimes(1)
})

it('does not open a native reapproval dialog when current references are blocked', async () => {
  const { sender, reapproveAgent } = setup()
  const agent = { agentId: 'agent', name: 'Fixture', scope: 'project', revision: 'a'.repeat(64) }
  const preview = pendingWorkspaceBridge()
  const pending = reapproveAgent(sender, agent.agentId, agent.scope, agent.revision, 'recover-1')
  await preview.written
  preview.reply({ status: 'draft_validation_blocked' })
  await expect(pending).resolves.toEqual({ status: 'blocked' })
  expect(preview.payload()).toEqual({
    user: session.userId, session_id: session.sessionId, data_scope: 'private', action: 'get_revoked_agent_draft',
    agent_id: agent.agentId, workspace: agent.scope, expected_revision: agent.revision
  })
  expect(showMessageBox).not.toHaveBeenCalled()
  expect(execFile).toHaveBeenCalledTimes(1)
})

it.each([
  ['resumeAgent', 'get_paused_agent_draft'],
  ['activateDraft', 'get_approved_agent_draft']
] as const)('keeps a blocked agent out of native confirmation for %s', async (method, action) => {
  const server = setup()
  const preview = pendingWorkspaceBridge()
  const pending = server[method](server.sender, 'agent', 'project', 'a'.repeat(64), 'lifecycle-1')
  await preview.written
  preview.reply({ status: 'activation_blocked' })
  await expect(pending).resolves.toEqual({ status: 'blocked' })
  expect(preview.payload()).toMatchObject({ action })
  expect(showMessageBox).not.toHaveBeenCalled()
  expect(execFile).toHaveBeenCalledTimes(1)
})

it.each([
  ['resumeAgent', 'draft_resume_ready', undefined],
  ['activateDraft', 'draft_activation_ready', 'invalid']
] as const)('rejects an unbound lifecycle preview for %s', async (method, status, activationDigest) => {
  const server = setup()
  const draft = { agentId: 'agent', name: 'Fixture', scope: 'project', revision: 'a'.repeat(64) }
  const preview = pendingWorkspaceBridge()
  const pending = server[method](server.sender, draft.agentId, draft.scope, draft.revision, 'request-1')
  await preview.written
  preview.reply({ status, draft, activationDigest })
  await expect(pending).resolves.toEqual({ status: 'unavailable' })
  expect(showMessageBox).not.toHaveBeenCalled()
  expect(execFile).toHaveBeenCalledTimes(1)
})

it.each([
  ['resumeAgent', 'get_paused_agent_draft', 'draft_resume_ready', 'Resume this paused agent?', '--resume-agent', 'resume_agent'],
  ['reapproveAgent', 'get_revoked_agent_draft', 'draft_approval_ready', 'Approve this revoked agent again?', '--reapprove-agent', 'reapprove_agent']
] as const)('requires a new native decision for %s', async (channel, previewAction, readyStatus, message, flag, action) => {
  const server = setup()
  const { sender, cancelDraft } = server
  const change = server[channel]
  const agent = { agentId: 'agent', name: 'Fixture', scope: 'project', revision: 'a'.repeat(64) }
  const args = [agent.agentId, agent.scope, agent.revision, 'recover-1']
  const activationDigest = 'c'.repeat(64)
  const approvalDigest = 'e'.repeat(64)
  const ready = { status: readyStatus, draft: agent,
    ...(channel === 'resumeAgent' ? { activationDigest } : { workspaceGrantRevision, approvalDigest }) }
  const wrong = pendingWorkspaceBridge()
  const conflict = change(sender, ...args)
  await wrong.written
  wrong.reply({ status: 'draft_conflict' })
  await expect(conflict).resolves.toEqual({ status: 'conflict' })
  expect(showMessageBox).not.toHaveBeenCalled()

  const preview = pendingWorkspaceBridge()
  const retired = change(sender, ...args)
  await preview.written
  expect(preview.payload()).toEqual({
    user: session.userId, session_id: session.sessionId, data_scope: 'private', action: previewAction,
    agent_id: agent.agentId, workspace: agent.scope, expected_revision: agent.revision
  })
  expect(execFile.mock.lastCall![1]).toContain('--' + previewAction.replaceAll('_', '-'))
  cancelDraft(sender, 'recover-1')
  preview.reply(ready)
  await expect(retired).resolves.toEqual({ status: 'cancelled' })
  expect(showMessageBox).not.toHaveBeenCalled()
  expect(spawnSync).not.toHaveBeenCalled()

  showMessageBox.mockResolvedValueOnce({ response: 1 })
  const currentPreview = pendingWorkspaceBridge()
  const bridge = pendingWorkspaceBridge()
  const pending = change(sender, ...args)
  await currentPreview.written
  currentPreview.reply(ready)
  await bridge.written
  expect(showMessageBox.mock.lastCall![1]).toMatchObject({ message, defaultId: 0 })
  expect(execFile.mock.lastCall![1]).toContain(flag)
  expect(bridge.payload()).toMatchObject({
    action, user: session.userId, agent_id: agent.agentId,
    workspace: agent.scope, expected_revision: agent.revision
  })
  if (channel === 'resumeAgent') {
    expect(bridge.payload()).toMatchObject({ confirmed_activation: activationDigest })
    bridge.reply({ status: 'activated' })
    await expect(pending).resolves.toEqual({ status: 'resumed' })
  } else {
    expect(bridge.payload()).toMatchObject({
      workspace_grant_revision: workspaceGrantRevision, confirmed_approval: approvalDigest
    })
    const draft = { ...agent, revision: 'b'.repeat(64) }
    bridge.reply({ status: 'draft_approved', draft })
    await expect(pending).resolves.toEqual({ status: 'approved', draft })
  }
})

it('binds paused or revoked authority to the current owner and exact reviewed state', async () => {
  const { sender, cancelDraft, restrictAgent } = setup()
  const agent = { agentId: 'agent', name: 'Fixture', scope: 'project', revision: 'a'.repeat(64), lifecycle: 'active' }
  const args = [agent.agentId, agent.scope, agent.revision, 'restriction-1']
  expect(restrictAgent(sender, ...args, 'resume')).toEqual({ status: 'unavailable' })
  await expect(restrictAgent({ ...sender, senderFrame: {} }, ...args, 'pause'))
    .resolves.toEqual({ status: 'unavailable' })
  stubAgentRevision(agent, 'active', false, 'draft_conflict')
  await expect(restrictAgent(sender, agent.agentId, agent.scope, 'b'.repeat(64), 'restriction-1', 'pause'))
    .resolves.toEqual({ status: 'conflict' })
  expect(showMessageBox).not.toHaveBeenCalled()
  const unboundPreview = pendingWorkspaceBridge()
  const unbound = restrictAgent(sender, ...args, 'revoke')
  await unboundPreview.written
  unboundPreview.reply({ status: 'agent_revision_ready', draft: agent, lifecycle: 'active', privateMemory: false })
  await expect(unbound).resolves.toEqual({ status: 'unavailable' })
  expect(showMessageBox).not.toHaveBeenCalled()
  showMessageBox.mockResolvedValue({ response: 1 })
  stubAgentRevision(agent, 'active')
  const revoked = pendingWorkspaceBridge()
  const pending = restrictAgent(sender, ...args, 'revoke')
  await revoked.written
  expect(showMessageBox.mock.lastCall![1]).toMatchObject({ message: 'Revoke approval for this agent?', defaultId: 0 })
  expect(execFile.mock.lastCall![1]).toContain('--restrict-agent')
  expect(revoked.payload()).toMatchObject({
    user: session.userId, action: 'restrict_agent', workspace: agent.scope,
    agent_id: agent.agentId, expected_revision: agent.revision, restriction: 'revoke',
    workspace_grant_revision: 'd'.repeat(32)
  })
  revoked.reply({ status: 'revoked' })
  await expect(pending).resolves.toEqual({ status: 'revoked' })
  stubAgentRevision(agent, 'active')
  const paused = pendingWorkspaceBridge()
  const retired = restrictAgent(sender, ...args, 'pause')
  await paused.written
  cancelDraft(sender, 'restriction-1')
  expect(paused.stdin.writableEnded).toBe(true)
  paused.reply({ status: 'paused' })
  await expect(retired).resolves.toEqual({ status: 'unavailable' })
})

it.each(['approved', 'active', 'paused', 'revoked'])(
  'withdraws private memory from a %s agent only after native confirmation of the exact revision',
  async (lifecycle) => {
    const { sender, cancelDraft, restrictAgent } = setup()
    const agent = { agentId: 'agent', name: 'Fixture', scope: 'project', revision: 'a'.repeat(64), lifecycle }
    const args = [agent.agentId, agent.scope, agent.revision, 'memory-1']
    stubAgentRevision(agent, lifecycle)
    await expect(restrictAgent(sender, ...args, 'private_memory')).resolves.toEqual({ status: 'conflict' })
    stubAgentRevision({ ...agent, agentId: 'other-agent' }, lifecycle, true)
    await expect(restrictAgent(sender, ...args, 'private_memory')).resolves.toEqual({ status: 'unavailable' })
    stubAgentRevision({ ...agent, scope: 'other' }, lifecycle, true)
    await expect(restrictAgent(sender, ...args, 'private_memory')).resolves.toEqual({ status: 'unavailable' })
    stubAgentRevision(agent, 'validated', true)
    await expect(restrictAgent(sender, ...args, 'private_memory')).resolves.toEqual({ status: 'conflict' })
    await expect(restrictAgent({ ...sender, senderFrame: {} }, ...args, 'private_memory'))
      .resolves.toEqual({ status: 'unavailable' })
    expect(showMessageBox).not.toHaveBeenCalled()

    showMessageBox.mockResolvedValueOnce({ response: 0 })
    stubAgentRevision(agent, lifecycle, true)
    await expect(restrictAgent(sender, ...args, 'private_memory')).resolves.toEqual({ status: 'cancelled' })
    expect(execFile.mock.calls.every(call => call[1].includes('--get-agent-revision'))).toBe(true)

    showMessageBox.mockResolvedValue({ response: 1 })
    stubAgentRevision(agent, lifecycle, true)
    const withdrawn = pendingWorkspaceBridge()
    const pending = restrictAgent(sender, ...args, 'private_memory')
    await withdrawn.written
    expect(showMessageBox.mock.lastCall![1]).toMatchObject({
      message: 'Stop this agent using its private memory?', defaultId: 0, cancelId: 0
    })
    expect(execFile.mock.lastCall![1]).toContain('--restrict-agent')
    expect(withdrawn.payload()).toMatchObject({
      user: session.userId, action: 'restrict_agent', workspace: agent.scope,
      agent_id: agent.agentId, expected_revision: agent.revision, restriction: 'private_memory',
      workspace_grant_revision: 'd'.repeat(32)
    })
    withdrawn.reply({ status: 'private_memory_withdrawn', lifecycle })
    await expect(pending).resolves.toEqual({ status: 'private_memory_withdrawn' })

    // A receipt that reports a different lifecycle or another status is not confirmation.
    stubAgentRevision(agent, lifecycle, true)
    const changed = pendingWorkspaceBridge()
    const mismatched = restrictAgent(sender, ...args, 'private_memory')
    await changed.written
    changed.reply({ status: 'private_memory_withdrawn', lifecycle: lifecycle === 'active' ? 'paused' : 'active' })
    await expect(mismatched).resolves.toEqual({ status: 'unavailable' })
    stubAgentRevision(agent, lifecycle, true)
    const other = pendingWorkspaceBridge()
    const wrongStatus = restrictAgent(sender, ...args, 'private_memory')
    await other.written
    other.reply({ status: 'revoked' })
    await expect(wrongStatus).resolves.toEqual({ status: 'unavailable' })

    stubAgentRevision(agent, lifecycle, true)
    const retiredBridge = pendingWorkspaceBridge()
    const retired = restrictAgent(sender, ...args, 'private_memory')
    await retiredBridge.written
    cancelDraft(sender, 'memory-1')
    expect(retiredBridge.stdin.writableEnded).toBe(true)
    retiredBridge.reply({ status: 'private_memory_withdrawn', lifecycle })
    await expect(retired).resolves.toEqual({ status: 'unavailable' })
  }
)

function stubAgentRevision(draft: unknown, lifecycle: string, privateMemory = false, status = 'agent_revision_ready') {
  execFile.mockImplementationOnce((_command, args, _options, done) => {
    expect(args).toContain('--get-agent-revision')
    const stdin = new PassThrough()
    stdin.once('data', () => queueMicrotask(() => {
      done(null, JSON.stringify({ status, draft, lifecycle, privateMemory, workspaceGrantRevision: 'd'.repeat(32) }))
    }))
    return { stdin, kill: vi.fn() }
  })
}

it('lists only sanitized disabled MCP drafts for the current main-frame workspace visit', async () => {
  const { sender, window, listMcpDrafts } = setup()
  await expect(listMcpDrafts({ ...sender, senderFrame: {} }, 'project')).resolves.toEqual({ status: 'unavailable' })
  await expect(listMcpDrafts(sender, '../project')).resolves.toEqual({ status: 'unavailable' })
  await expect(listMcpDrafts(sender, 'project', null)).resolves.toEqual({ status: 'unavailable' })
  expect(spawnSync).not.toHaveBeenCalled()
  expect(execFile).not.toHaveBeenCalled()
  stubMcpDraftList([{ ...httpDraft, endpoint: 'synthetic-private' }])
  await expect(listMcpDrafts(sender, 'project', 101, { user: 'ignored' })).resolves.toEqual({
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

const mcpWorkspaceRevision = 'a'.repeat(64)

function stubMcpDraftList(drafts: unknown[], workspaceRevision: unknown = mcpWorkspaceRevision) {
  execFile.mockImplementation((_command, args, _options, done) => {
    expect(args).toContain('--list-mcp-drafts')
    const stdin = new PassThrough()
    stdin.once('data', () => queueMicrotask(() => {
      done(null, JSON.stringify({ status: 'mcp_drafts_ready', workspaceRevision, drafts }))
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

it('retires a pending MCP inventory only for its own Settings request', async () => {
  const { sender, listMcpDrafts, cancelMcpDraftOperation } = setup()
  const oldBridge = pendingWorkspaceBridge()
  const oldResult = listMcpDrafts(sender, 'project', 101)
  await oldBridge.written
  const oldSignal = execFile.mock.lastCall![2].signal
  cancelMcpDraftOperation({ ...sender, senderFrame: {} }, 101)
  expect(oldSignal.aborted).toBe(false)
  cancelMcpDraftOperation(sender, 101)
  expect(oldSignal.aborted).toBe(true)

  const newBridge = pendingWorkspaceBridge()
  const newResult = listMcpDrafts(sender, 'project', 102)
  await newBridge.written
  cancelMcpDraftOperation(sender, 101)
  expect(execFile.mock.lastCall![2].signal.aborted).toBe(false)
  const inventory = { status: 'mcp_drafts_ready', workspaceRevision: mcpWorkspaceRevision, drafts: [httpDraft] }
  oldBridge.reply(inventory)
  await expect(oldResult).resolves.toEqual({ status: 'unavailable' })
  newBridge.reply(inventory)
  await expect(newResult).resolves.toMatchObject({ status: 'ready' })
})

it('invalidates a delivered MCP inventory when its Settings panel retires', async () => {
  const { sender, listMcpDrafts, cancelMcpDraftOperation, reviewMcpCatalog, createMcpDraft } = setup()
  stubMcpDraftList([httpDraft])
  const { visit } = await listMcpDrafts(sender, 'project', 101) as { visit: number }
  expect(visit).toBe(1)
  cancelMcpDraftOperation(sender, 101)

  await expect(reviewMcpCatalog(sender, 'project', 'saved-draft', visit, 102))
    .resolves.toEqual({ status: 'unavailable' })
  await expect(createMcpDraft(sender, 'project', 'new-draft', visit, 103, 'http://127.0.0.1:8123/mcp'))
    .resolves.toEqual({ status: 'unavailable' })
  expect(execFile).toHaveBeenCalledTimes(1)
  expect(showMessageBox).not.toHaveBeenCalled()
})

it('withholds an MCP catalog already in flight when its Settings inventory retires', async () => {
  const { sender, listMcpDrafts, cancelMcpDraftOperation, reviewMcpCatalog } = setup()
  stubMcpDraftList([httpDraft])
  const { visit } = await listMcpDrafts(sender, 'project', 101) as { visit: number }
  const bridge = pendingWorkspaceBridge()
  const result = reviewMcpCatalog(sender, 'project', httpDraft.serverId, visit, 102)
  await bridge.written

  cancelMcpDraftOperation(sender, 101)
  expect(bridge.stdin.writableEnded).toBe(true)
  bridge.reply({
    status: 'mcp_catalog_ready', workspace: 'project', serverId: httpDraft.serverId,
    draftRevision: httpDraft.revision, tools: ['read'], resources: null, prompts: null, rejected: 0
  })
  await expect(result).resolves.toEqual({ status: 'unavailable' })
})

it('retires an MCP creation confirmation when its Settings inventory retires', async () => {
  const { sender, listMcpDrafts, cancelMcpDraftOperation, createMcpDraft } = setup()
  stubMcpDraftList([httpDraft])
  const { visit } = await listMcpDrafts(sender, 'project', 101) as { visit: number }
  showMessageBox.mockResolvedValueOnce({ response: 1 })
  const result = createMcpDraft(sender, 'project', 'new-draft', visit, 102, 'http://127.0.0.1/mcp')
  expect(showMessageBox).toHaveBeenCalledTimes(1)

  cancelMcpDraftOperation(sender, 101)
  await expect(result).resolves.toEqual({ status: 'cancelled' })
  expect(execFile).toHaveBeenCalledTimes(1)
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
  const summary = { ...previousSummary, calendarStarted: true, inboxStarted: false, linkedActionCount: 2, actionOutcomes: ['verified', null] }
  const inboxSummary = { ...summary, calendarStarted: false, inboxStarted: true }
  const lightSummary = { ...summary, calendarStarted: false, homeLightStarted: true }
  const repositorySummary = { ...summary, calendarStarted: false, repositoryStarted: true }
  const fileSummary = { ...summary, calendarStarted: false, fileStarted: true }
  await expect(read([summary])).resolves.toEqual({ status: 'ready', runs: [summary] })
  await expect(read([{ ...inboxSummary, mailbox: 'private mailbox', occurrenceKey: 'private key', transcript: 'private synthetic input', actionIds: ['private-action'] }]))
    .resolves.toEqual({ status: 'ready', runs: [inboxSummary] })
  await expect(read([{ ...lightSummary, entityId: 'light.private', occurrenceKey: 'private key' }]))
    .resolves.toEqual({ status: 'ready', runs: [lightSummary] })
  await expect(read([{ ...repositorySummary, repository: 'owner/private', occurrenceKey: 'private key' }]))
    .resolves.toEqual({ status: 'ready', runs: [repositorySummary] })
  await expect(read([{ ...fileSummary, file: 'private file', occurrenceKey: 'private key' }]))
    .resolves.toEqual({ status: 'ready', runs: [fileSummary] })
  const legacy = { ...summary, calendarStarted: false, linkedActionCount: null, actionOutcomes: null }
  await expect(read([legacy])).resolves.toEqual({ status: 'ready', runs: [legacy] })
  await expect(read([previousSummary])).resolves.toEqual({ status: 'ready', runs: [legacy] })
  await expect(read([{ ...previousSummary, linkedActionCount: 2 }]))
    .resolves.toEqual({ status: 'ready', runs: [{ ...summary, calendarStarted: false, actionOutcomes: null }] })
  await expect(read([])).resolves.toEqual({ status: 'ready', runs: [] })
  for (const invalid of [
    null, [null], [summary, summary], [{ ...summary, durationMs: 10 }],
    [{ ...summary, status: 'verified' }], [{ ...summary, agentVersion: 0 }], Array(11).fill(summary),
    [{ ...summary, linkedActionCount: -1 }], [{ ...summary, linkedActionCount: 1.5 }],
    [{ ...summary, calendarStarted: 'calendar_agent' }],
    [{ ...inboxSummary, inboxStarted: 'email_inbox_agent' }],
    [{ ...inboxSummary, calendarStarted: true }],
    [{ ...lightSummary, homeLightStarted: 'light.private' }],
    [{ ...lightSummary, inboxStarted: true }],
    [{ ...repositorySummary, repositoryStarted: 'owner/private' }],
    [{ ...repositorySummary, homeLightStarted: true }],
    [{ ...fileSummary, fileStarted: 'private file' }],
    [{ ...fileSummary, timerStarted: true }],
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
  bridge.reply({
    status: 'mcp_catalog_ready', workspace: 'project', serverId: httpDraft.serverId, draftRevision: httpDraft.revision,
    tools: ['sample.tool'], resources: ['Fixture Resource', 'Fixture Resource'],
    prompts: [], rejected: 1, schema: 'private', resourceUri: 'fixture://private'
  })
  await expect(pending).resolves.toEqual({
    status: 'ready', tools: ['sample.tool'], resources: ['Fixture Resource', 'Fixture Resource'],
    prompts: [], rejected: 1
  })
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
    action: 'create_mcp_draft', workspace: 'project', server_id: 'fresh-draft', endpoint,
    workspace_revision: mcpWorkspaceRevision
  })
  await expect(create('second-draft')).resolves.toEqual({ status: 'unavailable' })
  bridge.reply({ status: 'mcp_draft_saved' })
  await expect(saving).resolves.toEqual({ status: 'saved' })
  await expect(create('second-draft')).resolves.toEqual({ status: 'unavailable' })
})

it.each([null, 'short', 'g'.repeat(64)])('rejects invalid MCP workspace revisions', async (revision) => {
  const { sender, listMcpDrafts, createMcpDraft } = setup()
  stubMcpDraftList([], revision)
  await expect(listMcpDrafts(sender, 'project')).resolves.toEqual({ status: 'unavailable' })
  await expect(createMcpDraft(sender, 'project', 'fresh-draft', 1, 1, 'http://127.0.0.1/catalog'))
    .resolves.toEqual({ status: 'unavailable' })
  expect(showMessageBox).not.toHaveBeenCalled()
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
  bridge.reply({
    status: 'mcp_catalog_ready', workspace: 'project', serverId: httpDraft.serverId, draftRevision: httpDraft.revision,
    tools: ['late_tool'], resources: ['Late Resource'], prompts: null, rejected: 0
  })
  await expect(pending).resolves.toEqual({ status: 'unavailable' })
})

it('rejects a mismatched catalog target, malformed names and invalid projected counts', async () => {
  const { sender, listMcpDrafts, reviewMcpCatalog } = setup()
  stubMcpDraftList([httpDraft])
  await listMcpDrafts(sender, 'project')
  for (const result of [
    { workspace: 'other' },
    { serverId: 'other-server' },
    { draftRevision: '0'.repeat(64) },
    { draftRevision: undefined },
    { tools: ['duplicate', 'duplicate'], rejected: 0 },
    { tools: ['tool\n'], rejected: 0 },
    { tools: ['tool'], rejected: 512 },
    { resources: [{ uri: 'fixture://private', name: 'Fixture' }] },
    { resources: ['invalid\u202eresource'] },
    { resources: ['a'.repeat(257)] },
    { prompts: ['duplicate', 'duplicate'] },
    { tools: ['tool'], resources: ['Fixture'], prompts: ['sample'], rejected: 510 }
  ]) {
    const bridge = pendingWorkspaceBridge()
    const pending = reviewMcpCatalog(sender, 'project', 'saved-draft', 1, 1)
    bridge.reply({
      status: 'mcp_catalog_ready', workspace: 'project', serverId: httpDraft.serverId, draftRevision: httpDraft.revision,
      tools: [], resources: null, prompts: null, rejected: 0, ...result
    })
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
  const { window, sender, list, change, register, changeMonitoring } = setup()
  window.isFocused = () => false
  await expect(list(sender, inventoryRequest)).resolves.toEqual({ status: 'unavailable' })
  const workspace = await change(sender, 'fixture', true, inventoryRequest)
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
  const bridge = pendingWorkspaceBridge()
  const pending = change(sender, 'fixture-workspace', true, inventoryRequest, { user: 'fixture-other' })
  await bridge.written
  expect(showMessageBox.mock.calls[0][1]).toMatchObject({ message: 'Allow for workspace fixture-workspace?', defaultId: 0 })
  expect(execFile.mock.lastCall![1]).toContain('--set-settings-workspace-access')
  expect(bridge.payload()).toEqual({
    user: session.userId, session_id: session.sessionId, data_scope: 'private',
    action: 'set_settings_workspace_access', workspace: 'fixture-workspace', allowed: true
  })
  bridge.reply({ status: 'workspace_access_saved', scope: 'fixture-workspace', allowed: true })
  await expect(pending).resolves.toEqual({ status: 'saved' })

  const mismatch = pendingWorkspaceBridge()
  const next = change(sender, 'fixture-workspace', false, nextInventoryRequest)
  await mismatch.written
  mismatch.reply({ status: 'workspace_access_saved', scope: 'fixture-workspace', allowed: true })
  await expect(next).resolves.toEqual({ status: 'unavailable' })
  expect(spawnSync).not.toHaveBeenCalled()
})

it('rejects untrusted frames, another window and invalid inputs before confirmation', async () => {
  const { sender, frame, list, change } = setup()
  await expect(list({ ...sender, sender: {} }, inventoryRequest)).resolves.toEqual({ status: 'unavailable' })
  await expect(list(sender, { requestId: inventoryRequest })).resolves.toEqual({ status: 'unavailable' })
  await expect(change({ ...sender, senderFrame: { ...frame } }, 'fixture', true, inventoryRequest)).resolves.toEqual({ status: 'unavailable' })
  await expect(change(sender, 'fixture\n', true, inventoryRequest)).resolves.toEqual({ status: 'unavailable' })
  await expect(change(sender, 'fixture', 'true', inventoryRequest)).resolves.toEqual({ status: 'unavailable' })
  await expect(change(sender, 'fixture', true, '')).resolves.toEqual({ status: 'unavailable' })
  frame.url = 'https://example.invalid/index.html'
  await expect(list(sender, inventoryRequest)).resolves.toEqual({ status: 'unavailable' })
  expect(showMessageBox).not.toHaveBeenCalled()
  expect(spawnSync).not.toHaveBeenCalled()
})

it('never changes access after cancellation or main-frame navigation', async () => {
  const { sender, contents, change, cancelDraft } = setup()
  showMessageBox.mockResolvedValueOnce({ response: 0 })
  await expect(change(sender, 'fixture', false, inventoryRequest)).resolves.toEqual({ status: 'cancelled' })
  showMessageBox.mockResolvedValueOnce({ response: 1 })
  const approved = change(sender, 'fixture', true, inventoryRequest)
  contents.emit('did-start-navigation', { isMainFrame: true })
  await expect(approved).resolves.toEqual({ status: 'cancelled' })
  showMessageBox.mockResolvedValueOnce({ response: 1 })
  const departing = change(sender, 'fixture', true, nextInventoryRequest)
  cancelDraft(sender, nextInventoryRequest)
  await expect(departing).resolves.toEqual({ status: 'cancelled' })
  expect(execFile).not.toHaveBeenCalled()
  expect(spawnSync).not.toHaveBeenCalled()
})

it('closes the workspace change pipe if the authenticated Settings visit ends during the save', async () => {
  const { sender, change, cancelDraft } = setup()
  showMessageBox.mockResolvedValue({ response: 1 })
  const bridge = pendingWorkspaceBridge()
  const pending = change(sender, 'fixture', false, inventoryRequest)
  await bridge.written
  cancelDraft(sender, nextInventoryRequest)
  expect(bridge.stdin.writableEnded).toBe(false)
  cancelDraft(sender, inventoryRequest)
  expect(bridge.stdin.writableEnded).toBe(true)
  bridge.reply({ status: 'workspace_access_saved', scope: 'fixture', allowed: false })
  await expect(pending).resolves.toEqual({ status: 'unavailable' })
})

const monitorCandidate = {
  agentId: 'fixture-agent', name: 'Fixture', scope: 'fixture-workspace', digest: 'a'.repeat(64), intervalSeconds: 3600
}
const preview = {
  status: 'ready', definitionsAvailable: true,
  workspaces: [{ scope: monitorCandidate.scope, allowed: true }], monitorCandidates: [monitorCandidate],
  memoryAgents: []
}

it.each([true, false])('changes exact monitor Inbox consent after native review (%s)', async (allowed) => {
  const { sender, list, setMonitorInboxConsent } = setup()
  const jobId = '8993fab2-df86-4ab3-9552-1984b125c89a'
  const digest = 'b'.repeat(64)
  const expiresAt = allowed ? null : '2026-12-02T20:00:00+00:00'
  const inbox = { ...monitorCandidate, jobId, digest, expiresAt }
  const listing = { ...preview, monitorCandidates: [], monitorInbox: [inbox] }
  const inventory = pendingWorkspaceBridge()
  const pending = list(sender, inventoryRequest)
  await inventory.written
  inventory.reply(listing)
  await expect(pending).resolves.toMatchObject({
    monitorInbox: [{ agentId: inbox.agentId, name: inbox.name, scope: inbox.scope, jobId, expiresAt }]
  })
  expect(JSON.stringify(await pending)).not.toContain(digest)

  const preflight = pendingWorkspaceBridge()
  const write = pendingWorkspaceBridge()
  showMessageBox.mockResolvedValue({ response: 1 })
  const consent = setMonitorInboxConsent(sender, jobId, allowed, nextInventoryRequest)
  await preflight.written
  preflight.reply(listing)
  await write.written
  const status = allowed ? 'inbox_allowed' : 'inbox_revoked'
  write.reply({ status })
  await expect(consent).resolves.toBe(status)
  const dialog = showMessageBox.mock.lastCall![1]
  expect(dialog).toMatchObject({ defaultId: 0, cancelId: 0 })
  if (allowed) expect(dialog.detail).toContain('desktop Notifications and on your paired phones')
  expect(write.payload()).toMatchObject({
    action: 'set_monitor_inbox_consent', job_id: jobId, confirmed_digest: digest, allowed
  })
})

it('retires monitor Inbox confirmation when the Settings visit ends', async () => {
  const { sender, setMonitorInboxConsent, cancelDraft } = setup()
  const jobId = '8993fab2-df86-4ab3-9552-1984b125c89a'
  const preflight = pendingWorkspaceBridge()
  let accept!: (value: { response: number }) => void
  let started!: () => void
  const dialogStarted = new Promise<void>(resolve => { started = resolve })
  showMessageBox.mockImplementationOnce(() => new Promise(resolve => { accept = resolve; started() }))
  const pending = setMonitorInboxConsent(sender, jobId, true, inventoryRequest)
  await preflight.written
  preflight.reply({ ...preview, monitorInbox: [{ ...monitorCandidate, jobId, expiresAt: null }] })
  await dialogStarted
  cancelDraft(sender, inventoryRequest)
  accept({ response: 1 })
  await expect(pending).resolves.toBe('cancelled')
  expect(execFile).toHaveBeenCalledTimes(1)
})

it('confirms a fresh owner monitor preview and submits only the exact reviewed definition', async () => {
  const { sender, register, list } = setup()
  const bridge = pendingWorkspaceBridge()
  const pending = list(sender, inventoryRequest)
  await bridge.written
  bridge.reply(preview)
  const listed = await pending
  expect(listed).toMatchObject({ monitorCandidates: [{ agentId: monitorCandidate.agentId }] })
  expect(JSON.stringify(listed)).not.toContain(monitorCandidate.digest)
  const preflight = pendingWorkspaceBridge()
  const save = pendingWorkspaceBridge()
  showMessageBox.mockResolvedValue({ response: 1 })
  const registering = register(sender, 'fixture-agent', false, inventoryRequest)
  await preflight.written
  expect(preflight.payload()).toMatchObject({ action: 'list_settings_workspaces' })
  preflight.reply(preview)
  await save.written
  expect(execFile.mock.lastCall![1]).toContain('--register-monitor')
  save.reply({ status: 'scheduled' })
  await expect(registering).resolves.toBe('scheduled')
  expect(showMessageBox.mock.calls[0][1]).toMatchObject({ message: 'Schedule Fixture to run hourly?', defaultId: 0 })
  expect(save.payload()).toEqual({
    user: session.userId, session_id: session.sessionId, data_scope: 'private',
    action: 'register_monitor', agent_id: 'fixture-agent', workspace: monitorCandidate.scope,
    confirmed_digest: monitorCandidate.digest, interval_seconds: 3600
  })
  expect(spawnSync).not.toHaveBeenCalled()
})

it('shows and saves the same daily time and zone under native owner review', async () => {
  const { sender, register } = setup()
  const preflight = pendingWorkspaceBridge()
  const save = pendingWorkspaceBridge()
  const selection = { time: '09:05', timeZone: 'America/Chicago' }
  showMessageBox.mockResolvedValue({ response: 1 })
  const pending = register(sender, monitorCandidate.agentId, false, inventoryRequest, selection)
  await preflight.written
  preflight.reply(preview)
  await save.written
  expect(showMessageBox.mock.lastCall![1]).toMatchObject({
    message: 'Schedule monitoring for Fixture every day at 09:05 (America/Chicago)?',
    defaultId: 0
  })
  expect(save.payload()).toMatchObject({
    confirmed_digest: monitorCandidate.digest,
    daily_schedule: 'daily:09:05@America/Chicago'
  })
  save.reply({ status: 'scheduled' })
  await expect(pending).resolves.toBe('scheduled')
})

it.each([
  { time: '24:00', timeZone: 'UTC' },
  { time: '09:05', timeZone: 'America/Missing' },
  { time: '09:05', timeZone: 'UTC\n' }
])('rejects a malformed daily schedule before native review (%j)', async daily => {
  const { sender, register } = setup()
  await expect(register(sender, monitorCandidate.agentId, false, inventoryRequest, daily))
    .resolves.toBe('unavailable')
  expect(execFile).not.toHaveBeenCalled()
  expect(showMessageBox).not.toHaveBeenCalled()
})

it('cancels a retired Settings monitor preview before it can show a native dialog', async () => {
  const { sender, register, cancelDraft } = setup()
  const preflight = pendingWorkspaceBridge()
  const pending = register(sender, 'fixture-agent', false, inventoryRequest)
  await preflight.written
  cancelDraft(sender, nextInventoryRequest)
  expect(preflight.stdin.writableEnded).toBe(false)
  cancelDraft(sender, inventoryRequest)
  expect(preflight.stdin.writableEnded).toBe(true)
  preflight.reply(preview)
  await expect(pending).resolves.toBe('cancelled')
  expect(showMessageBox).not.toHaveBeenCalled()
})

it('drops a monitor confirmation from a visit that ended while its dialog was open', async () => {
  const { sender, register, window } = setup()
  const preflight = pendingWorkspaceBridge()
  const dialogStarted = new Promise<void>(resolve => {
    showMessageBox.mockImplementationOnce(() => { resolve(); return { response: 1 } })
  })
  const pending = register(sender, 'fixture-agent', false, inventoryRequest)
  await preflight.written
  preflight.reply(preview)
  await dialogStarted
  window.emit('hide')
  await expect(pending).resolves.toBe('cancelled')
  expect(execFile).toHaveBeenCalledTimes(1)
})

it('closes the monitor registration bridge and withholds a late receipt after focus leaves', async () => {
  const { sender, register, window } = setup()
  const preflight = pendingWorkspaceBridge()
  const save = pendingWorkspaceBridge()
  showMessageBox.mockResolvedValue({ response: 1 })
  const pending = register(sender, 'fixture-agent', false, inventoryRequest)
  await preflight.written
  preflight.reply(preview)
  await save.written
  window.emit('blur')
  expect(save.stdin.writableEnded).toBe(true)
  save.reply({ status: 'scheduled' })
  await expect(pending).resolves.toBe('unavailable')
})

it.each([undefined, 'daily:09:05@America/Chicago'])('preserves the paused monitor cadence and revision (%s)', async fixedSchedule => {
  const { sender, register, list } = setup()
  const resume = '8993fab2-df86-4ab3-9552-1984b125c89a:' + 'b'.repeat(64)
  const paused = { ...preview, monitorCandidates: [{ ...monitorCandidate, resume, fixedSchedule }] }
  const inventory = pendingWorkspaceBridge()
  const pending = list(sender, inventoryRequest)
  await inventory.written
  inventory.reply(paused)
  const listed = await pending
  expect(listed).toMatchObject({ monitorCandidates: [{ agentId: monitorCandidate.agentId, paused: true }] })
  expect(JSON.stringify(listed)).not.toContain(resume)
  const wrongOperation = pendingWorkspaceBridge()
  const wrong = register(sender, monitorCandidate.agentId, false, inventoryRequest)
  await wrongOperation.written
  wrongOperation.reply(paused)
  await expect(wrong).resolves.toBe('unavailable')
  expect(showMessageBox).not.toHaveBeenCalled()
  const preflight = pendingWorkspaceBridge()
  const save = pendingWorkspaceBridge()
  showMessageBox.mockResolvedValue({ response: 1 })
  const resuming = register(sender, monitorCandidate.agentId, true, nextInventoryRequest)
  await preflight.written
  preflight.reply(paused)
  await save.written
  expect(execFile.mock.lastCall![1]).toContain('--resume-monitor')
  save.reply({ status: 'resumed' })
  await expect(resuming).resolves.toBe('resumed')
  expect(showMessageBox.mock.lastCall![1]).toMatchObject({
    message: fixedSchedule ? 'Resume monitoring for Fixture every day at 09:05 (America/Chicago)?'
      : 'Resume hourly monitoring for Fixture?', defaultId: 0
  })
  expect(save.payload()).toMatchObject({
    action: 'resume_monitor', confirmed_schedule: resume,
    ...(fixedSchedule ? { daily_schedule: fixedSchedule } : {})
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
  return { status: 'monitoring_ready', monitoring: { expiresAt, paused } }
}

it('retires a scheduled monitoring permission preview before native confirmation', async () => {
  const { sender, changeMonitoring, cancelDraft } = setup()
  showMessageBox.mockResolvedValue({ response: 0 })
  const preview = pendingWorkspaceBridge()
  const pending = changeMonitoring(sender, true, inventoryRequest)
  expect(showMessageBox).not.toHaveBeenCalled()
  await preview.written
  expect(execFile.mock.lastCall?.[1]).toContain('--get-scheduled-monitoring')
  cancelDraft(sender, inventoryRequest)
  expect(preview.stdin.writableEnded).toBe(true)
  preview.reply(monitoringReply(null))
  await expect(pending).resolves.toEqual({ status: 'cancelled' })
  expect(showMessageBox).not.toHaveBeenCalled()
})

it('discards a scheduled monitoring status when the window loses focus', async () => {
  const { sender, window, monitoring } = setup()
  const preview = pendingWorkspaceBridge()
  const pending = monitoring(sender, inventoryRequest)
  await preview.written
  window.emit('blur')
  expect(preview.stdin.writableEnded).toBe(true)
  preview.reply(monitoringReply(null))
  await expect(pending).resolves.toEqual({ status: 'unavailable' })

  const fresh = pendingWorkspaceBridge()
  const next = monitoring(sender, nextInventoryRequest)
  await fresh.written
  expect(fresh.payload()).toEqual({
    user: session.userId, session_id: session.sessionId, data_scope: 'private', action: 'get_scheduled_monitoring'
  })
  fresh.reply(monitoringReply(null))
  await expect(next).resolves.toEqual({ status: 'ready', expiresAt: null, paused: false })
})

it('saves scheduled monitoring only after native owner confirmation and returns the expiry', async () => {
  const { sender, monitoring, changeMonitoring } = setup()
  await expect(monitoring({ ...sender, sender: {} }, inventoryRequest)).resolves.toEqual({ status: 'unavailable' })
  const expiry = '2026-11-26T04:00:00+00:00'
  showMessageBox.mockResolvedValue({ response: 1 })
  const preview = pendingWorkspaceBridge()
  const write = pendingWorkspaceBridge()
  const pending = changeMonitoring(sender, true, inventoryRequest)
  await preview.written
  preview.reply(monitoringReply(null))
  await write.written
  expect(execFile.mock.lastCall![1]).toContain('--set-scheduled-monitoring')
  write.reply(monitoringReply(expiry))
  await expect(pending)
    .resolves.toEqual({ status: 'ready', expiresAt: expiry, paused: false })
  expect(showMessageBox.mock.calls[0][1]).toMatchObject({
    message: 'Allow scheduled monitoring for 24 hours?', defaultId: 0
  })
  expect(write.payload()).toEqual({
    user: session.userId, session_id: session.sessionId, data_scope: 'private',
    action: 'set_scheduled_monitoring', allowed: true
  })
})

it('allows revocation while paused and discards approval after navigation', async () => {
  const { sender, contents, changeMonitoring } = setup()
  const grant = monitoringReply('2026-11-26T04:00:00+00:00', true)
  const pausedPreview = pendingWorkspaceBridge()
  const paused = changeMonitoring(sender, true, inventoryRequest)
  await pausedPreview.written
  pausedPreview.reply(grant)
  await expect(paused).resolves.toEqual({ status: 'unavailable' })
  expect(showMessageBox).not.toHaveBeenCalled()
  showMessageBox.mockImplementationOnce(async () => {
    contents.emit('did-start-navigation', { isMainFrame: true })
    return { response: 1 }
  })
  const preview = pendingWorkspaceBridge()
  const cancelled = changeMonitoring(sender, false, nextInventoryRequest)
  await preview.written
  preview.reply(grant)
  await expect(cancelled).resolves.toEqual({ status: 'cancelled' })
  expect(showMessageBox.mock.calls[0][1]).toMatchObject({ message: 'Revoke scheduled monitoring?' })
  expect(execFile).toHaveBeenCalledTimes(2)
})

it('closes the consent write when Settings exits and withholds a late grant receipt', async () => {
  const { sender, changeMonitoring, cancelDraft } = setup()
  showMessageBox.mockResolvedValue({ response: 1 })
  const preview = pendingWorkspaceBridge()
  const write = pendingWorkspaceBridge()
  const pending = changeMonitoring(sender, true, inventoryRequest)
  await preview.written
  preview.reply(monitoringReply(null))
  await write.written
  cancelDraft(sender, inventoryRequest)
  expect(write.stdin.writableEnded).toBe(true)
  write.reply(monitoringReply('2026-11-26T04:00:00+00:00'))
  await expect(pending).resolves.toEqual({ status: 'unavailable' })
})
