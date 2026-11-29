import { dialog, ipcMain, type BrowserWindow, type IpcMainInvokeEvent, type MessageBoxOptions } from 'electron'
import { execFile, spawnSync } from 'node:child_process'
import { randomUUID } from 'node:crypto'
import type { CalendarConsentResult } from '../../types/ipc'
import type {
  AgentDraftEditResult, AgentDraftLifecycleResult, AgentDraftReferenceReview, AgentDraftTextResult, AgentMonitorCandidate,
  AgentMonitorRegistrationResult, AgentRunHistoryResult, AgentRunSummary,
  AgentNoteResult, AgentRestriction, AgentWorkspaceCreateResult, AgentWorkspacesResult, McpCatalogReviewResult, McpDraftEditResult, McpDraftsResult,
  ScheduledMonitoringResult, WorkspaceAgent, WorkspaceAgentRevision
} from '../../types/ipc'
import { bridgeSpawnOptions, resolveBridgePath, resolvePythonCommand } from '../bridgeResolver'
import { privateSessionPayload, type ElectronSessionIdentity } from '../sessionIdentity'
import { isTrustedRendererUrl } from '../window'

const SCOPE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/
const MCP_SERVER = /^[a-z0-9][a-z0-9_-]{0,47}$/
const MCP_TOOL = /^[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}$/
const MCP_ENDPOINT = /^https?:\/\/(?:127\.0\.0\.1|\[::1\])(?::([0-9]{1,5}))?(\/[A-Za-z0-9._~/-]*)$/
const AGENT_STATES = ['draft', 'validated', 'approved', 'active', 'paused', 'revoked'] as const
const RUN_STATES = ['running', 'completed', 'failed', 'cancelled', 'interrupted'] as const
const ACTION_OUTCOMES = ['completed', 'verified', 'unverified', 'failed', 'cancelled'] as const

function isScope(value: unknown): value is string {
  return typeof value === 'string' && value === value.trim() && SCOPE.test(value)
}

function isNote(value: unknown): value is string {
  return typeof value === 'string' && value.length <= 180 && value === value.trim() &&
    !/[\p{C}\p{Zl}\p{Zp}]/u.test(value)
}

function isRevision(value: unknown): value is string | null {
  return value === null || (typeof value === 'string' && /^[0-9a-f]{64}$/.test(value))
}

function isDraftText(value: unknown, limit: number): value is string {
  return typeof value === 'string' && value.length > 0 && value.length <= limit &&
    value === value.trim() && !/[\p{C}\p{Zl}\p{Zp}]/u.test(value)
}

function isDraftName(value: unknown): value is string {
  return isDraftText(value, 120)
}

function isMcpEndpoint(value: unknown): value is string {
  if (typeof value !== 'string' || value.length > 512 || value !== value.trim()) return false
  const match = MCP_ENDPOINT.exec(value)
  if (!match) return false
  const [, port, path] = match
  return (!port || (Number(port) >= 1 && Number(port) <= 65_535)) &&
    !path.includes('//') && !path.split('/').some(segment => segment === '.' || segment === '..')
}

function bridgeRequest(
  session: ElectronSessionIdentity,
  payload: Record<string, unknown>
): Record<string, unknown> {
  const result = spawnSync(
    resolvePythonCommand(),
    [resolveBridgePath('rex_agent_workspaces_bridge.py')],
    {
      ...bridgeSpawnOptions(),
      input: JSON.stringify(privateSessionPayload(session, payload)),
      encoding: 'utf8',
      timeout: 7_000,
      windowsHide: true
    }
  )
  if (result.status !== 0) throw new Error('Workspace bridge unavailable')
  return JSON.parse(result.stdout)
}

function projectRunHistory(result: Record<string, unknown>): AgentRunHistoryResult {
  const { status, runs } = result
  if (status !== 'agent_runs_ready' || !Array.isArray(runs) || runs.length > 10) {
    return { status: 'unavailable' }
  }
  const summaries: AgentRunSummary[] = []
  const seen = new Set<string>()
  for (const row of runs) {
    if (row === null || typeof row !== 'object') return { status: 'unavailable' }
    const { runId, status, durationMs, agentVersion, linkedActionCount = null, actionOutcomes = null } = row as Record<string, unknown>
    const state = RUN_STATES.find(known => known === status)
    if (typeof runId !== 'string' || !/^[0-9a-f]{32}$/.test(runId) || seen.has(runId) || !state ||
      typeof agentVersion !== 'number' || !Number.isSafeInteger(agentVersion) || agentVersion < 1 ||
      (linkedActionCount !== null &&
        (typeof linkedActionCount !== 'number' || !Number.isSafeInteger(linkedActionCount) || linkedActionCount < 0)) ||
      (durationMs !== null && (typeof durationMs !== 'number' || !Number.isSafeInteger(durationMs) || durationMs < 0)) ||
      ((state === 'running' || state === 'interrupted') !== (durationMs === null))) {
      return { status: 'unavailable' }
    }
    let outcomes: AgentRunSummary['actionOutcomes'] = null
    if (actionOutcomes !== null) {
      if (!Array.isArray(actionOutcomes) || actionOutcomes.length > 64 || actionOutcomes.length !== linkedActionCount) {
        return { status: 'unavailable' }
      }
      outcomes = []
      for (const item of actionOutcomes) {
        const outcome = item === null ? null : ACTION_OUTCOMES.find(known => known === item)
        if (outcome === undefined) return { status: 'unavailable' }
        outcomes.push(outcome)
      }
    }
    seen.add(runId)
    summaries.push({ runId, status: state, durationMs, agentVersion, linkedActionCount, actionOutcomes: outcomes })
  }
  return { status: 'ready', runs: summaries }
}

type MonitorPreview = AgentMonitorCandidate & { digest: string; intervalSeconds: number; resume?: string }
type AgentDraftSummary = WorkspaceAgent & { revision: string }
type AgentDraftEdit = { kind: 'rename'; name: string } | { kind: 'archive' }
type AgentDraftConfirmationResult =
  | { status: 'approved'; draft: AgentDraftSummary }
  | { status: Exclude<AgentDraftLifecycleResult['status'], 'approved' | 'validated'> }
type AgentConfirmation = 'approve' | 'activate' | 'resume' | 'reapprove' | AgentRestriction
const AGENT_CONFIRMATION = {
  approve: { label: 'Approve draft', message: 'Approve this validated agent draft?',
    detail: 'Save approval for this exact revision. Activation requires a separate step.',
    flag: '--approve-agent', action: 'approve_agent_draft' },
  activate: { label: 'Activate agent', message: 'Activate this approved agent?',
    detail: 'Activate this exact revision if the local model is ready.',
    flag: '--activate-agent', action: 'activate_agent_draft' },
  resume: { label: 'Resume agent', message: 'Resume this paused agent?',
    detail: 'Allow interactive runs for this exact revision if the local model is ready.',
    flag: '--resume-agent', action: 'resume_agent' },
  reapprove: { label: 'Approve again', message: 'Approve this revoked agent again?',
    detail: 'Save new approval for this exact revision. Activation requires a separate step.',
    flag: '--reapprove-agent', action: 'reapprove_agent' },
  pause: { label: 'Pause agent', message: 'Pause this agent?',
    detail: 'The agent cannot start new runs while paused.', flag: '--restrict-agent', action: 'restrict_agent' },
  revoke: { label: 'Revoke approval', message: 'Revoke approval for this agent?',
    detail: 'The agent will lose approval to run. Existing records are preserved.',
    flag: '--restrict-agent', action: 'restrict_agent' }
} as const
type WorkspacePreview = Omit<Extract<AgentWorkspacesResult, { status: 'ready' }>, 'monitorCandidates'> & {
  draftAgents?: AgentDraftSummary[]
  monitorCandidates: MonitorPreview[]
}

function readWorkspaces(
  session: ElectronSessionIdentity,
  payload: Record<string, unknown>
): WorkspacePreview | null {
  try {
    const data = bridgeRequest(session, payload)
    if (data.status !== 'ready' || typeof data.definitionsAvailable !== 'boolean' ||
      !Array.isArray(data.workspaces) || !Array.isArray(data.monitorCandidates) ||
      !Array.isArray(data.memoryAgents)) return null
    const seen = new Set<string>()
    const workspaces = data.workspaces.map((row) => {
      if (!row || !isScope(row.scope) || typeof row.allowed !== 'boolean' || seen.has(row.scope)) {
        throw new Error('Invalid workspace list')
      }
      seen.add(row.scope)
      return { scope: row.scope, allowed: row.allowed as boolean }
    })
    function readAgent(row: unknown, agentIds: Set<string>): WorkspaceAgent {
      if (!row || typeof row !== 'object') throw new Error('Invalid workspace agent')
      const { agentId, scope, name } = row as Record<string, unknown>
      if (!isScope(agentId) || !isScope(scope) || agentIds.has(agentId) ||
        typeof name !== 'string' || !name ||
        !workspaces.some(workspace => workspace.scope === scope && workspace.allowed)) {
        throw new Error('Invalid workspace agent')
      }
      agentIds.add(agentId)
      return { agentId, scope, name: name.length > 160 || /[\p{Cc}\p{Cf}]/u.test(name) ? agentId : name }
    }
    const memoryIds = new Set<string>()
    const memoryAgents = data.memoryAgents.map(row => readAgent(row, memoryIds))
    const localIds = new Set<string>()
    if (data.localAgents !== undefined && (!Array.isArray(data.localAgents) || data.localAgents.length > 64)) {
      return null
    }
    const localAgents = data.localAgents?.map(row => readAgent(row, localIds))
    if (data.draftAgents !== undefined && (!Array.isArray(data.draftAgents) || data.draftAgents.length > 64)) {
      return null
    }
    const draftIds = new Set<string>()
    const draftAgents: AgentDraftSummary[] | undefined = data.draftAgents?.map(row => {
      const draft = readAgent(row, draftIds)
      if (!isDraftName(row.name) || typeof row.revision !== 'string' || !isRevision(row.revision)) {
        throw new Error('Invalid draft summary')
      }
      return { ...draft, revision: row.revision }
    })
    if (data.agentRevisions !== undefined && (!Array.isArray(data.agentRevisions) || data.agentRevisions.length > 64)) {
      return null
    }
    const revisionIds = new Set<string>()
    const agentRevisions: WorkspaceAgentRevision[] | undefined = data.agentRevisions?.map(row => {
      const agent = readAgent(row, revisionIds)
      const { revision, lifecycle } = row
      if (!isDraftName(row.name) || typeof revision !== 'string' || !isRevision(revision) ||
        !AGENT_STATES.some(state => state === lifecycle)) {
        throw new Error('Invalid agent lifecycle')
      }
      return { ...agent, revision, lifecycle }
    })
    const monitorIds = new Set<string>()
    const monitorCandidates: MonitorPreview[] = data.monitorCandidates.map((row) => {
      const agent = readAgent(row, monitorIds)
      if (typeof row.digest !== 'string' ||
        !/^[0-9a-f]{64}$/.test(row.digest) || row.intervalSeconds !== 3600 ||
        (row.resume !== undefined && (typeof row.resume !== 'string' ||
          !/^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}:[0-9a-f]{64}$/.test(row.resume)))) {
        throw new Error('Invalid monitor list')
      }
      return {
        ...agent, digest: row.digest,
        intervalSeconds: row.intervalSeconds, paused: row.resume !== undefined, resume: row.resume
      }
    })
    return {
      status: 'ready', workspaces, definitionsAvailable: data.definitionsAvailable, monitorCandidates, memoryAgents,
      ...(draftAgents ? { draftAgents } : {}),
      ...(agentRevisions ? { agentRevisions } : {}),
      ...(localAgents ? { localAgents } : {})
    }
  } catch {
    return null
  }
}

function callBridge(session: ElectronSessionIdentity, payload: Record<string, unknown>): AgentWorkspacesResult {
  const result = readWorkspaces(session, payload)
  if (!result) return { status: 'unavailable' }
  const monitorCandidates = result.monitorCandidates.map(({ agentId, name, scope, paused }) => ({ agentId, name, scope, paused }))
  const { workspaces, definitionsAvailable, memoryAgents, localAgents, agentRevisions } = result
  return {
    status: 'ready', workspaces, definitionsAvailable, memoryAgents, monitorCandidates,
    ...(agentRevisions ? { agentRevisions } : {}),
    ...(localAgents ? { localAgents } : {})
  }
}

function readMonitoring(session: ElectronSessionIdentity, payload: Record<string, unknown>): ScheduledMonitoringResult {
  try {
    const result = bridgeRequest(session, payload)
    if (result.status !== 'monitoring_ready' || !result.monitoring || typeof result.monitoring !== 'object') {
      return { status: 'unavailable' }
    }
    const { expiresAt, paused } = result.monitoring as Record<string, unknown>
    if (typeof paused !== 'boolean' || (expiresAt !== null &&
      (typeof expiresAt !== 'string' || !Number.isFinite(Date.parse(expiresAt))))) {
      return { status: 'unavailable' }
    }
    return { status: 'ready', expiresAt, paused }
  } catch {
    return { status: 'unavailable' }
  }
}

function projectCalendarConsent(result: Record<string, unknown>): CalendarConsentResult {
  const { status, configured, paused, monitorExpiresAt, notifyExpiresAt } = result
  const isExpiry = (value: unknown): value is string | null =>
    value === null || (typeof value === 'string' && Number.isFinite(Date.parse(value)))
  if (status !== 'calendar_consent_ready' || typeof configured !== 'boolean' || typeof paused !== 'boolean' ||
    !isExpiry(monitorExpiresAt) || !isExpiry(notifyExpiresAt)) return { status: 'unavailable' }
  return { status: 'ready', configured, paused, monitorExpiresAt, notifyExpiresAt }
}

export function registerAgentWorkspaceHandlers(window: BrowserWindow, session: ElectronSessionIdentity): void {
  const contents = window.webContents
  const listChannel = 'rex:listAgentWorkspaces'
  const listRunChannel = 'rex:listAgentRuns'
  const cancelRunHistoryChannel = 'rex:cancelAgentRunHistory'
  const createWorkspaceChannel = 'rex:createFirstAgentWorkspace'
  const createDraftChannel = 'rex:createAgentDraft'
  const draftModelChannel = 'rex:setAgentDraftModel'
  const renameDraftChannel = 'rex:renameAgentDraft'
  const getDraftTextChannel = 'rex:getAgentDraftText'
  const setDraftTextChannel = 'rex:setAgentDraftText'
  const setWallLimitChannel = 'rex:setAgentDraftWallLimit'
  const setToolLimitChannel = 'rex:setAgentDraftToolLimit'
  const setInputTokenLimitChannel = 'rex:setAgentDraftInputTokenLimit'
  const setOutputTokenLimitChannel = 'rex:setAgentDraftOutputTokenLimit'
  const setReadRetryLimitChannel = 'rex:setAgentDraftReadRetryLimit'
  const setPrivateMemoryChannel = 'rex:setAgentDraftPrivateMemory'
  const setClockChannel = 'rex:setAgentDraftClock'
  const archiveDraftChannel = 'rex:archiveAgentDraft'
  const inspectDraftChannel = 'rex:inspectAgentDraftReferences'
  const validateDraftChannel = 'rex:validateAgentDraft'
  const approveDraftChannel = 'rex:approveAgentDraft'
  const activateDraftChannel = 'rex:activateAgentDraft'
  const resumeAgentChannel = 'rex:resumeAgent'
  const reapproveAgentChannel = 'rex:reapproveAgent'
  const restrictAgentChannel = 'rex:restrictAgent'
  const cancelDraftChannel = 'rex:cancelAgentDraftConfirmation'
  const listMcpDraftsChannel = 'rex:listMcpDrafts'
  const reviewMcpCatalogChannel = 'rex:reviewMcpCatalog'
  const replaceMcpEndpointChannel = 'rex:replaceMcpEndpoint'
  const createMcpDraftChannel = 'rex:createMcpDraft'
  const cancelMcpDraftOperationChannel = 'rex:cancelMcpDraftOperation'
  const changeChannel = 'rex:setAgentWorkspaceAccess'
  const monitorChannel = 'rex:registerAgentMonitor'
  const getNoteChannel = 'rex:getAgentNote'
  const setNoteChannel = 'rex:setAgentNote'
  const getMonitoringChannel = 'rex:getScheduledMonitoring'
  const setMonitoringChannel = 'rex:setScheduledMonitoring'
  const getCalendarConsentChannel = 'rex:getCalendarConsent'
  const setCalendarConsentChannel = 'rex:setCalendarConsent'
  let visit = 0
  let mcpVisit = 0
  let mcpDrafts: { scope: string; ids: Set<string>; revisions: Map<string, string> } | undefined
  let mcpListRead: AbortController | undefined
  let mcpOperation: { requestId: number; cancel: () => void } | undefined
  let cancelDraftConfirmation: (() => void) | undefined
  let cancelDraftRequest: (() => void) | undefined
  let draftVisit: { requestId: string; retire: () => void } | undefined
  let historyRead: { id: string; controller: AbortController } | undefined
  let noteVisit: { requestId: string } | undefined
  let noteOperation: AbortController | undefined
  let confirming = false
  const endMcpVisit = (): void => {
    mcpVisit += 1
    mcpDrafts = undefined
    mcpListRead?.abort()
    mcpOperation?.cancel()
  }
  const endFocusedReads = (): void => {
    cancelDraftRequest?.()
    historyRead?.controller.abort()
    noteOperation?.abort()
  }
  const endVisit = (): void => {
    visit += 1
    endMcpVisit()
    cancelDraftConfirmation?.()
    noteVisit = undefined
    endFocusedReads()
  }
  const currentSender = (event: IpcMainInvokeEvent): boolean =>
    !window.isDestroyed() && window.isVisible() && !contents.isDestroyed() &&
    event.sender === contents && event.senderFrame === contents.mainFrame &&
    !!event.senderFrame && isTrustedRendererUrl(event.senderFrame.url)

  window.on('hide', endVisit)
  window.on('blur', () => { endMcpVisit(); cancelDraftConfirmation?.(); endFocusedReads() })
  window.on('close', endVisit)
  contents.on('did-start-navigation', (details) => { if (details.isMainFrame) endVisit() })
  contents.on('render-process-gone', endVisit)
  window.once('closed', () => {
    endFocusedReads()
    ipcMain.removeHandler(listChannel)
    ipcMain.removeHandler(listRunChannel)
    ipcMain.removeHandler(cancelRunHistoryChannel)
    ipcMain.removeHandler(createWorkspaceChannel)
    ipcMain.removeHandler(createDraftChannel)
    ipcMain.removeHandler(draftModelChannel)
    ipcMain.removeHandler(renameDraftChannel)
    ipcMain.removeHandler(getDraftTextChannel)
    ipcMain.removeHandler(setDraftTextChannel)
    ipcMain.removeHandler(setWallLimitChannel)
    ipcMain.removeHandler(setToolLimitChannel)
    ipcMain.removeHandler(setInputTokenLimitChannel)
    ipcMain.removeHandler(setOutputTokenLimitChannel)
    ipcMain.removeHandler(setReadRetryLimitChannel)
    ipcMain.removeHandler(setPrivateMemoryChannel)
    ipcMain.removeHandler(setClockChannel)
    ipcMain.removeHandler(archiveDraftChannel)
    ipcMain.removeHandler(inspectDraftChannel)
    ipcMain.removeHandler(validateDraftChannel)
    ipcMain.removeHandler(approveDraftChannel)
    ipcMain.removeHandler(activateDraftChannel)
    ipcMain.removeHandler(resumeAgentChannel)
    ipcMain.removeHandler(reapproveAgentChannel)
    ipcMain.removeHandler(restrictAgentChannel)
    ipcMain.removeHandler(cancelDraftChannel)
    ipcMain.removeHandler(listMcpDraftsChannel)
    ipcMain.removeHandler(reviewMcpCatalogChannel)
    ipcMain.removeHandler(replaceMcpEndpointChannel)
    ipcMain.removeHandler(createMcpDraftChannel)
    ipcMain.removeHandler(cancelMcpDraftOperationChannel)
    ipcMain.removeHandler(changeChannel)
    ipcMain.removeHandler(monitorChannel)
    ipcMain.removeHandler(getNoteChannel)
    ipcMain.removeHandler(setNoteChannel)
    ipcMain.removeHandler(getMonitoringChannel)
    ipcMain.removeHandler(setMonitoringChannel)
    ipcMain.removeHandler(getCalendarConsentChannel)
    ipcMain.removeHandler(setCalendarConsentChannel)
  })

  ipcMain.handle(listChannel, (event): AgentWorkspacesResult =>
    currentSender(event) ? callBridge(session, { action: 'list' }) : { status: 'unavailable' }
  )
  ipcMain.handle(listRunChannel, async (event, id: unknown, agent: unknown, scope: unknown): Promise<AgentRunHistoryResult> => {
    const unavailable = { status: 'unavailable' } as const
    if (!currentSender(event) || !window.isFocused() || confirming || historyRead ||
      typeof id !== 'string' || !/^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/.test(id) ||
      !isScope(agent) || !isScope(scope)) return unavailable
    const controller = new AbortController()
    historyRead = { id, controller }
    try {
      return await new Promise<AgentRunHistoryResult>((resolve) => {
        const child = execFile(
          resolvePythonCommand(),
          [resolveBridgePath('rex_agent_workspaces_bridge.py'), '--list-agent-runs'],
          { ...bridgeSpawnOptions(), signal: controller.signal, timeout: 7_000, maxBuffer: 16 * 1024, windowsHide: true },
          (error, stdout) => {
            if (error || controller.signal.aborted || !currentSender(event) || !window.isFocused()) {
              return resolve(unavailable)
            }
            try { resolve(projectRunHistory(JSON.parse(stdout))) } catch { resolve(unavailable) }
          }
        )
        const input = child.stdin
        if (!input) { controller.abort(); resolve(unavailable); return }
        input.on('error', () => { controller.abort(); resolve(unavailable) })
        input.write(JSON.stringify(privateSessionPayload(session, {
          action: 'list_agent_runs', agent_id: agent, workspace: scope
        })) + '\n')
      })
    } catch {
      return unavailable
    } finally {
      historyRead = undefined
    }
  })
  ipcMain.handle(cancelRunHistoryChannel, (event, id: unknown) => {
    if (currentSender(event) && historyRead?.id === id) historyRead?.controller.abort()
  })
  ipcMain.handle(getCalendarConsentChannel, (event): CalendarConsentResult => {
    if (!currentSender(event)) return { status: 'unavailable' }
    try {
      return projectCalendarConsent(bridgeRequest(session, { action: 'get_calendar_consent' }))
    } catch {
      return { status: 'unavailable' }
    }
  })
  function writeConfirmedDraft(flag: string, payload: Record<string, unknown>,
    current: () => boolean): Promise<Record<string, unknown>> {
    return new Promise((resolve) => {
      let cancelled = false
      const child = execFile(
        resolvePythonCommand(),
        [resolveBridgePath('rex_agent_workspaces_bridge.py'), flag],
        { ...bridgeSpawnOptions(), timeout: 7_000, maxBuffer: 16 * 1024, windowsHide: true },
        (error, stdout) => {
          if (cancelled || !current() || error) return resolve({})
          try { resolve(JSON.parse(stdout)) } catch { resolve({}) }
        }
      )
      const input = child.stdin
      if (!input) { child.kill(); resolve({}); return }
      cancelDraftConfirmation = () => {
        if (cancelled) return
        cancelled = true
        input.end()
      }
      input.on('error', () => { cancelled = true; child.kill() })
      input.write(JSON.stringify(privateSessionPayload(session, payload)) + '\n')
    })
  }
  async function confirmDraftEdit<Result extends { status: string }>(event: IpcMainInvokeEvent, requestId: string,
    options: Pick<MessageBoxOptions, 'title' | 'message' | 'detail'> & { confirmLabel: string },
    save: (current: () => boolean) => Promise<Result>): Promise<Result | { status: 'cancelled' | 'unavailable' }> {
    const origin = visit
    let retired = false
    const current = (): boolean => !retired && origin === visit && currentSender(event) && window.isFocused()
    confirming = true
    draftVisit = { requestId, retire: () => { retired = true; cancelDraftConfirmation?.() } }
    try {
      const { response } = await dialog.showMessageBox(window, {
        title: options.title ?? 'AskRex agent drafts',
        type: 'question',
        message: options.message,
        detail: options.detail,
        buttons: ['Cancel', options.confirmLabel],
        cancelId: 0,
        defaultId: 0
      })
      await new Promise<void>((resolve) => setImmediate(resolve))
      if (response !== 1 || !current()) return { status: 'cancelled' }
      return await save(current)
    } catch {
      // Return a fixed status because the editor may contain private data.
      return { status: 'unavailable' }
    } finally {
      draftVisit = undefined
      cancelDraftConfirmation = undefined
      confirming = false
    }
  }
  ipcMain.handle(setCalendarConsentChannel, async (event, kind: unknown, allowed: unknown,
    requestId: unknown): Promise<CalendarConsentResult> => {
    const unavailable = { status: 'unavailable' } as const
    if (!currentSender(event) || !window.isFocused() || confirming || !isScope(requestId) ||
      (kind !== 'monitor' && kind !== 'notify') || typeof allowed !== 'boolean') return unavailable
    try {
      const preview = bridgeRequest(session, { action: 'get_calendar_consent' })
      const state = projectCalendarConsent(preview)
      if (state.status !== 'ready') return unavailable
      const { binding, source, sourceKind } = preview
      let sourceReview = ''
      if (allowed) {
        if (state.paused || !state.configured || typeof binding !== 'string' ||
          !isRevision(binding) || !isDraftText(source, 1000) ||
          (sourceKind !== 'local' && sourceKind !== 'https')) return unavailable
        sourceReview = sourceKind === 'https'
          ? `Configured feed server: ${source}\nFeed reference: ${binding.slice(0, 12)}`
          : `Local calendar: ${source}`
      }
      const operation = kind === 'monitor' ? 'background calendar reads' : 'private mobile calendar notices'
      return confirmDraftEdit<CalendarConsentResult>(event, requestId, {
        title: 'AskRex calendar permissions',
        message: `${allowed ? 'Allow' : 'Revoke'} ${operation}?`,
        detail: allowed ? `${sourceReview}\n\nThis permission expires after 24 hours. ` +
          'Background reads and saving notices to your personal AskRex Inbox require separate permissions.'
          : 'This removes this calendar permission from your profile across all calendar sources.',
        confirmLabel: allowed ? 'Allow for 24 hours' : 'Revoke permission'
      }, async (current) => projectCalendarConsent(await writeConfirmedDraft('--set-calendar-consent', {
        action: 'set_calendar_consent', kind, allowed, confirmed_binding: allowed ? binding : null
      }, current)))
    } catch {
      return unavailable
    }
  })
  ipcMain.handle(createWorkspaceChannel, async (event, requestId: unknown): Promise<AgentWorkspaceCreateResult> => {
    if (!currentSender(event) || !window.isFocused() || confirming || !isScope(requestId)) {
      return { status: 'unavailable' }
    }
    const workspaces = readWorkspaces(session, { action: 'list' })
    if (!workspaces?.definitionsAvailable) return { status: 'unavailable' }
    if (workspaces.workspaces.length) return { status: 'conflict' }
    const scope = `private_${randomUUID().replaceAll('-', '')}`
    return confirmDraftEdit<AgentWorkspaceCreateResult>(event, requestId, {
      title: 'AskRex agent workspace access',
      message: 'Create your private agent workspace?',
      detail: `Workspace: ${scope}\n\nYour profile can use this workspace to save agent drafts. Each agent still needs separate approval to run.`,
      confirmLabel: 'Create workspace'
    }, async (current) => {
      const { status, scope: saved } = await writeConfirmedDraft('--create-first-workspace', {
        action: 'create_first_workspace', workspace: scope
      }, current)
      if (status === 'workspace_created' && saved === scope) return { status: 'created' }
      if (status === 'workspace_conflict') return { status: 'conflict' }
      return { status: 'unavailable' }
    })
  })
  const editDraft = async (event: IpcMainInvokeEvent, agentId: unknown, scope: unknown, revision: unknown,
    requestId: unknown, edit: AgentDraftEdit): Promise<AgentDraftEditResult> => {
    if (!currentSender(event) || !window.isFocused() || !isScope(agentId) || !isScope(scope) ||
      typeof revision !== 'string' || !isRevision(revision) || !isScope(requestId) || confirming) {
      return { status: 'unavailable' }
    }
    const previous = readWorkspaces(session, { action: 'list' })?.draftAgents
      ?.find(draft => draft.agentId === agentId && draft.scope === scope)
    if (!previous || previous.revision !== revision) return { status: 'conflict' }
    if (edit.kind === 'rename' && previous.name === edit.name) return { status: 'ready', draft: previous }
    const target = { agent_id: agentId, workspace: scope, expected_revision: revision }
    const archiving = edit.kind === 'archive'
    const operation = archiving ? 'Archive' : 'Rename'
    return confirmDraftEdit<AgentDraftEditResult>(event, requestId, {
      message: `${operation} this agent draft?`,
      detail: `Agent: ${agentId}\nWorkspace: ${scope}\n\nCurrent name: ${previous.name}\n` +
        (archiving ? 'This draft will be retained privately as archived.' : `New name: ${edit.name}`),
      confirmLabel: `${operation} draft`
    }, async (current) => {
      const result = await writeConfirmedDraft(archiving ? '--archive-agent' : '--rename-agent', archiving
        ? { action: 'archive_agent_draft', ...target }
        : { action: 'rename_agent_draft', ...target, name: edit.name }, current)
      if (result.status === 'draft_conflict') return { status: 'conflict' }
      if (archiving) return { status: result.status === 'draft_archived' ? 'archived' : 'unavailable' }
      const draft = result.draft as Record<string, unknown> | undefined
      if (result.status === 'draft_ready' && draft?.agentId === agentId && draft.scope === scope &&
        draft.name === edit.name && typeof draft.revision === 'string' && isRevision(draft.revision) &&
        draft.revision !== revision) {
        return { status: 'ready', draft: { agentId, scope, name: edit.name, revision: draft.revision } }
      }
      return { status: 'unavailable' }
    })
  }
  ipcMain.handle(createDraftChannel, async (event, scope: unknown, requestId: unknown,
    name: unknown, purpose: unknown, instructions: unknown): Promise<AgentDraftEditResult> => {
    if (!currentSender(event) || !window.isFocused() || confirming || !isScope(scope) ||
      !isScope(requestId) || !isDraftName(name) || !isDraftText(purpose, 160) ||
      !isDraftText(instructions, 600)) return { status: 'unavailable' }
    const workspaces = readWorkspaces(session, { action: 'list' })
    if (!workspaces?.definitionsAvailable ||
      !workspaces.workspaces.some(workspace => workspace.scope === scope && workspace.allowed)) {
      return { status: 'unavailable' }
    }
    const agentId = `agent_${randomUUID().replaceAll('-', '')}`
    return confirmDraftEdit<AgentDraftEditResult>(event, requestId, {
      message: 'Save this private agent draft?',
      detail: `Workspace: ${scope}\nName: ${name}\nPurpose: ${purpose}\nInstructions: ${instructions}\n\n` +
        'The agent will be saved as a draft. It needs a local model and separate approval before it can run.',
      confirmLabel: 'Save draft'
    }, async (current) => {
      const result = await writeConfirmedDraft('--create-agent-draft', {
        action: 'create_agent_draft', workspace: scope, agent_id: agentId, name, purpose, instructions
      }, current)
      if (result.status === 'draft_conflict') return { status: 'conflict' }
      const draft = result.draft as Record<string, unknown> | undefined
      if (result.status === 'draft_ready' && draft?.agentId === agentId && draft.scope === scope &&
        draft.name === name && typeof draft.revision === 'string' && isRevision(draft.revision)) {
        return { status: 'ready', draft: { agentId, scope, name, revision: draft.revision } }
      }
      return { status: 'unavailable' }
    })
  })
  ipcMain.handle(renameDraftChannel, async (event, agentId: unknown, scope: unknown, revision: unknown,
    requestId: unknown, name: unknown) => isDraftName(name)
      ? editDraft(event, agentId, scope, revision, requestId, { kind: 'rename', name }) : { status: 'unavailable' }
  )
  function isLimit(value: unknown, minimum: number, maximum: number): value is number {
    return typeof value === 'number' && Number.isInteger(value) && value >= minimum && value <= maximum
  }
  async function runDraftVisit(event: IpcMainInvokeEvent, requestId: string,
    flag: string, payload: Record<string, unknown>): Promise<Record<string, unknown>> {
    if (!currentSender(event) || !window.isFocused() || confirming) return { status: 'unavailable' }
    let retired = false
    const current = (): boolean => !retired && currentSender(event) && window.isFocused()
    const retire = (): void => { retired = true; cancelDraftConfirmation?.() }
    confirming = true
    cancelDraftRequest = retire
    draftVisit = { requestId, retire }
    try {
      const result = await writeConfirmedDraft(flag, payload, current)
      if (!current()) return { status: 'cancelled' }
      return result && typeof result === 'object' && !Array.isArray(result) ? result : { status: 'unavailable' }
    } catch {
      return { status: 'unavailable' }
    } finally {
      draftVisit = undefined
      cancelDraftRequest = undefined
      cancelDraftConfirmation = undefined
      confirming = false
    }
  }
  async function readDraftText(event: IpcMainInvokeEvent, agentId: unknown, scope: unknown,
    revision: unknown, requestId: unknown): Promise<
    (Extract<AgentDraftTextResult, { status: 'ready' }> & { draft: AgentDraftSummary }) |
    Exclude<AgentDraftTextResult, { status: 'ready' }> | { status: 'cancelled' }
  > {
    if (!isScope(agentId) || !isScope(scope) || typeof revision !== 'string' || !isRevision(revision) ||
      !isScope(requestId)) return { status: 'unavailable' }
    const result = await runDraftVisit(event, requestId, '--get-agent-draft-text', {
      action: 'get_agent_draft_text', agent_id: agentId, workspace: scope, expected_revision: revision
    })
    const draft = result.draft as Record<string, unknown> | undefined
    const { purpose, instructions, wallSeconds, toolCalls = null, inputTokens = null, outputTokens = null,
      readRetries = null, privateMemory, clockAllowed } = result
    if (result.status === 'cancelled') return { status: 'cancelled' }
    if (result.status === 'draft_conflict') return { status: 'conflict' }
    if (result.status === 'draft_text_ready' && draft?.agentId === agentId && draft.scope === scope &&
      draft.revision === revision && isDraftName(draft.name) &&
      (purpose === null || isDraftText(purpose, 160)) && (instructions === null || isDraftText(instructions, 600)) &&
      (wallSeconds === null || isLimit(wallSeconds, 0, 300)) &&
      (toolCalls === null || isLimit(toolCalls, 0, 64)) &&
      (inputTokens === null || isLimit(inputTokens, 0, 32768)) &&
      (outputTokens === null || isLimit(outputTokens, 0, 4096)) &&
      (readRetries === null || isLimit(readRetries, 0, 1)) &&
      (privateMemory === undefined || privateMemory === null || typeof privateMemory === 'boolean') &&
      (clockAllowed === undefined || clockAllowed === null || typeof clockAllowed === 'boolean')) {
      return { status: 'ready', purpose, instructions, wallSeconds, toolCalls, inputTokens, outputTokens, readRetries,
        ...(privateMemory === undefined ? {} : { privateMemory }),
        ...(clockAllowed === undefined ? {} : { clockAllowed }),
        draft: { agentId, scope, revision, name: draft.name } }
    }
    return { status: 'unavailable' }
  }
  ipcMain.handle(getDraftTextChannel, async (event, agentId: unknown, scope: unknown,
    revision: unknown, requestId: unknown): Promise<AgentDraftTextResult> => {
    const result = await readDraftText(event, agentId, scope, revision, requestId)
    if (result.status === 'cancelled') return { status: 'unavailable' }
    if (result.status !== 'ready') return { status: result.status }
    const { purpose, instructions, wallSeconds, toolCalls, inputTokens, outputTokens, readRetries, privateMemory, clockAllowed } = result
    return { status: 'ready', purpose, instructions, wallSeconds, toolCalls, inputTokens, outputTokens, readRetries,
      ...(privateMemory === undefined ? {} : { privateMemory }),
      ...(clockAllowed === undefined ? {} : { clockAllowed }) }
  })
  ipcMain.handle(setDraftTextChannel, async (event, agentId: unknown, scope: unknown, revision: unknown,
    requestId: unknown, field: unknown, text: unknown): Promise<AgentDraftEditResult> => {
    if (!isScope(requestId) || (field !== 'purpose' && field !== 'instructions') ||
      !isDraftText(text, field === 'purpose' ? 160 : 600)) return { status: 'unavailable' }
    const previous = await readDraftText(event, agentId, scope, revision, requestId)
    if (previous.status !== 'ready') return { status: previous.status }
    const { draft } = previous
    if (previous[field] === text) return { status: 'ready', draft }
    return confirmDraftEdit(event, requestId, {
      message: `Save this draft's ${field}?`,
      detail: `Agent: ${draft.name} (${draft.agentId})\nWorkspace: ${draft.scope}\n\n` +
        `Current ${field}: ${previous[field] ?? 'Legacy text cannot be shown here.'}\nNew ${field}: ${text}`,
      confirmLabel: 'Save draft'
    }, async (current) => {
      const result = await writeConfirmedDraft('--set-agent-draft-text', {
        action: 'set_agent_draft_text', agent_id: draft.agentId, workspace: draft.scope,
        expected_revision: draft.revision, field, text
      }, current)
      if (result.status === 'draft_conflict') return { status: 'conflict' }
      const saved = result.draft as Record<string, unknown> | undefined
      if (result.status === 'draft_text_saved' && result.text === text && saved?.agentId === draft.agentId &&
        saved.scope === draft.scope && saved.name === draft.name && typeof saved.revision === 'string' &&
        isRevision(saved.revision) &&
        saved.revision !== draft.revision) return { status: 'ready', draft: { ...draft, revision: saved.revision } }
      return { status: 'unavailable' }
    })
  })
  ipcMain.handle(setPrivateMemoryChannel, async (event, agentId: unknown, scope: unknown, revision: unknown,
    requestId: unknown, allowed: unknown): Promise<AgentDraftEditResult> => {
    if (!isScope(requestId) || typeof allowed !== 'boolean') return { status: 'unavailable' }
    const previous = await readDraftText(event, agentId, scope, revision, requestId)
    if (previous.status !== 'ready') return { status: previous.status }
    if (typeof previous.privateMemory !== 'boolean') return { status: 'unavailable' }
    const { draft } = previous
    if (previous.privateMemory === allowed) return { status: 'ready', draft }
    return confirmDraftEdit(event, requestId, {
      message: allowed ? 'Allow this agent to read its private memory?' : 'Turn off private memory access for this agent?',
      detail: `Agent: ${draft.name} (${draft.agentId})\nWorkspace: ${draft.scope}\n\n` +
        (allowed ? 'After separate approval and activation, this agent can read its own saved private context in local interactive runs.'
          : 'This changes the draft setting. Saved private notes are retained.'),
      confirmLabel: allowed ? 'Allow in draft' : 'Turn off in draft'
    }, async (current) => {
      const result = await writeConfirmedDraft('--set-agent-draft-private-memory', {
        action: 'set_agent_draft_private_memory', agent_id: draft.agentId, workspace: draft.scope,
        expected_revision: draft.revision, allowed
      }, current)
      if (!current()) return { status: 'cancelled' }
      if (result.status === 'draft_conflict') return { status: 'conflict' }
      const saved = result.draft as Record<string, unknown> | undefined
      if (result.status === 'draft_private_memory_saved' && result.privateMemory === allowed &&
        saved?.agentId === draft.agentId && saved.scope === draft.scope && saved.name === draft.name &&
        typeof saved.revision === 'string' && isRevision(saved.revision) && saved.revision !== draft.revision) {
        return { status: 'ready', draft: { ...draft, revision: saved.revision } }
      }
      return { status: 'unavailable' }
    })
  })
  ipcMain.handle(setClockChannel, async (event, agentId: unknown, scope: unknown, revision: unknown,
    requestId: unknown, allowed: unknown): Promise<AgentDraftEditResult> => {
    if (!isScope(requestId) || typeof allowed !== 'boolean') return { status: 'unavailable' }
    const previous = await readDraftText(event, agentId, scope, revision, requestId)
    if (previous.status !== 'ready') return { status: previous.status }
    if (typeof previous.clockAllowed !== 'boolean') return { status: 'unavailable' }
    const { draft } = previous
    if (previous.clockAllowed === allowed) return { status: 'ready', draft }
    return confirmDraftEdit(event, requestId, {
      message: allowed ? 'Allow the local clock in this agent draft?' : 'Remove the local clock from this agent draft?',
      detail: `Agent: ${draft.name} (${draft.agentId})\nWorkspace: ${draft.scope}\n\n` +
        'Tool: Read the current date and time (time_now). Approval and activation are separate steps.',
      confirmLabel: allowed ? 'Allow in draft' : 'Remove from draft'
    }, async (current) => {
      const result = await writeConfirmedDraft('--set-agent-draft-clock', {
        action: 'set_agent_draft_clock', agent_id: draft.agentId, workspace: draft.scope,
        expected_revision: draft.revision, allowed
      }, current)
      if (!current()) return { status: 'cancelled' }
      if (result.status === 'draft_conflict') return { status: 'conflict' }
      const saved = result.draft as Record<string, unknown> | undefined
      if (result.status === 'draft_clock_saved' && result.clockAllowed === allowed &&
        saved?.agentId === draft.agentId && saved.scope === draft.scope && saved.name === draft.name &&
        typeof saved.revision === 'string' && isRevision(saved.revision) && saved.revision !== draft.revision) {
        return { status: 'ready', draft: { ...draft, revision: saved.revision } }
      }
      return { status: 'unavailable' }
    })
  })
  function registerDraftLimit(channel: string, limit: {
    field: 'wallSeconds' | 'toolCalls' | 'inputTokens' | 'outputTokens' | 'readRetries'
    minimum: number; maximum: number; name: string; unit: string
    flag: string; action: string; argument: string; savedStatus: string
  }) {
    ipcMain.handle(channel, async (event, agentId: unknown, scope: unknown, revision: unknown,
      requestId: unknown, value: unknown): Promise<AgentDraftEditResult> => {
      if (!isScope(requestId) || !isLimit(value, limit.minimum, limit.maximum)) return { status: 'unavailable' }
      const previous = await readDraftText(event, agentId, scope, revision, requestId)
      if (previous.status !== 'ready') return { status: previous.status }
      const { draft } = previous
      const oldValue = previous[limit.field]
      if (oldValue === value) return { status: 'ready', draft }
      return confirmDraftEdit(event, requestId, {
        message: `Save this draft ${limit.name}?`,
        detail: `Agent: ${draft.name} (${draft.agentId})\nWorkspace: ${draft.scope}\n\n` +
          `Current limit (${limit.unit}): ${oldValue ?? 'Unavailable'}\nNew limit (${limit.unit}): ${value}`,
        confirmLabel: 'Save draft'
      }, async (current) => {
        const tokenField = limit.argument === 'tokens' ? { field: limit.field } : {}
        const result = await writeConfirmedDraft(limit.flag, {
          action: limit.action, agent_id: draft.agentId, workspace: draft.scope,
          expected_revision: draft.revision, ...tokenField, [limit.argument]: value
        }, current)
        if (result.status === 'draft_conflict') return { status: 'conflict' }
        const saved = result.draft as Record<string, unknown> | undefined
        if (result.status === limit.savedStatus && result[limit.field] === value &&
          saved?.agentId === draft.agentId && saved.scope === draft.scope && saved.name === draft.name &&
          typeof saved.revision === 'string' && isRevision(saved.revision) && saved.revision !== draft.revision) {
          return { status: 'ready', draft: { ...draft, revision: saved.revision } }
        }
        return { status: 'unavailable' }
      })
    })
  }
  registerDraftLimit(setWallLimitChannel, {
    field: 'wallSeconds', minimum: 1, maximum: 300, name: 'run time limit', unit: 'seconds',
    flag: '--set-agent-draft-wall-limit', action: 'set_agent_draft_wall_limit',
    argument: 'seconds', savedStatus: 'draft_wall_limit_saved'
  })
  registerDraftLimit(setToolLimitChannel, {
    field: 'toolCalls', minimum: 0, maximum: 64, name: 'tool call limit', unit: 'tool calls per run',
    flag: '--set-agent-draft-tool-limit', action: 'set_agent_draft_tool_limit',
    argument: 'tool_calls', savedStatus: 'draft_tool_limit_saved'
  })
  registerDraftLimit(setInputTokenLimitChannel, {
    field: 'inputTokens', minimum: 0, maximum: 32768, name: 'input token limit', unit: 'tokens per model request',
    flag: '--set-agent-draft-token-limit', action: 'set_agent_draft_token_limit',
    argument: 'tokens', savedStatus: 'draft_token_limit_saved'
  })
  registerDraftLimit(setOutputTokenLimitChannel, {
    field: 'outputTokens', minimum: 0, maximum: 4096, name: 'output token budget', unit: 'tokens per run',
    flag: '--set-agent-draft-token-limit', action: 'set_agent_draft_token_limit',
    argument: 'tokens', savedStatus: 'draft_token_limit_saved'
  })
  registerDraftLimit(setReadRetryLimitChannel, {
    field: 'readRetries', minimum: 0, maximum: 1, name: 'read-only retry limit', unit: 'retries per read-only tool call',
    flag: '--set-agent-draft-read-retry-limit', action: 'set_agent_draft_read_retry_limit',
    argument: 'read_retries', savedStatus: 'draft_read_retry_limit_saved'
  })
  ipcMain.handle(archiveDraftChannel, (event, agentId: unknown, scope: unknown, revision: unknown, requestId: unknown) =>
    editDraft(event, agentId, scope, revision, requestId, { kind: 'archive' })
  )
  ipcMain.handle(draftModelChannel, async (event, agentId: unknown, scope: unknown, revision: unknown,
    requestId: unknown): Promise<AgentDraftEditResult> => {
    if (!isScope(requestId) || !isScope(agentId) || !isScope(scope) ||
      typeof revision !== 'string' || !isRevision(revision)) {
      return { status: 'unavailable' }
    }
    const result = await runDraftVisit(event, requestId, '--get-agent-draft-model', {
      action: 'get_agent_draft_model', agent_id: agentId, workspace: scope, expected_revision: revision
    })
    const { status, provider, model, digest } = result
    if (status === 'cancelled') return { status: 'cancelled' }
    if (status === 'draft_model_unavailable') return { status: 'model_unavailable' }
    if (status === 'draft_conflict') return { status: 'conflict' }
    const draft = result.draft as Record<string, unknown> | undefined
    if (status !== 'draft_model_ready' || draft?.agentId !== agentId || draft.scope !== scope ||
      draft.revision !== revision || !isDraftName(draft.name) || !isDraftText(provider, 48) || !isDraftText(model, 300) ||
      typeof digest !== 'string' || !isRevision(digest)) return { status: 'unavailable' }
    const name = draft.name
    return confirmDraftEdit<AgentDraftEditResult>(event, requestId, {
      message: 'Use this local model for the agent draft?',
      detail: `Agent: ${name}\nWorkspace: ${scope}\nProvider: ${provider}\nModel: ${model}\n\n` +
        'This updates the draft. Validation, approval, and activation are separate steps.',
      confirmLabel: 'Save local model'
    }, async (current) => {
      const saved = await writeConfirmedDraft('--set-agent-draft-model', {
        action: 'set_agent_draft_model', agent_id: agentId, workspace: scope,
        expected_revision: revision, confirmed_model: digest
      }, current)
      if (saved.status === 'draft_conflict') return { status: 'conflict' }
      const updated = saved.draft as Record<string, unknown> | undefined
      if (saved.status === 'draft_model_saved' && updated?.agentId === agentId && updated.scope === scope &&
        updated.name === name && typeof updated.revision === 'string' && isRevision(updated.revision)) {
        return { status: 'ready', draft: { agentId, scope, name, revision: updated.revision } }
      }
      return { status: 'unavailable' }
    })
  })
  ipcMain.handle(validateDraftChannel, async (event, agentId: unknown, scope: unknown,
    revision: unknown, requestId: unknown): Promise<AgentDraftLifecycleResult> => {
    if (!isScope(agentId) || !isScope(scope) || typeof revision !== 'string' || !isRevision(revision) ||
      !isScope(requestId)) return { status: 'unavailable' }
    const { status, draft } = await runDraftVisit(event, requestId, '--validate-agent', {
      action: 'validate_agent_draft', agent_id: agentId, workspace: scope, expected_revision: revision
    })
    if (status === 'draft_conflict') return { status: 'conflict' }
    if (status === 'draft_validation_blocked') return { status: 'blocked' }
    const saved = draft as Record<string, unknown> | undefined
    if (status === 'draft_validated' && saved?.agentId === agentId && saved.scope === scope &&
      isDraftName(saved.name) && typeof saved.revision === 'string' &&
      isRevision(saved.revision) && saved.revision !== revision) return { status: 'validated' }
    return { status: 'unavailable' }
  })
  const confirmAgentChange = async (event: IpcMainInvokeEvent, agentId: unknown, scope: unknown,
    revision: unknown, requestId: unknown, operation: AgentConfirmation): Promise<AgentDraftConfirmationResult> => {
    const unavailable = { status: 'unavailable' } as const
    if (!currentSender(event) || !window.isFocused() || !isScope(agentId) || !isScope(scope) ||
      typeof revision !== 'string' || !isRevision(revision) || !isScope(requestId) || confirming) return unavailable
    const origin = visit
    let retired = false
    const current = (): boolean => !retired && origin === visit && currentSender(event) && window.isFocused()
    const target = { agent_id: agentId, workspace: scope, expected_revision: revision }
    const restriction = operation === 'pause' || operation === 'revoke' ? operation : null
    const confirmation = AGENT_CONFIRMATION[operation]
    confirming = true
    draftVisit = { requestId, retire: () => { retired = true; cancelDraftConfirmation?.() } }
    try {
      let name: string
      if (restriction || operation === 'resume' || operation === 'reapprove') {
        const preview = readWorkspaces(session, { action: 'list' })
        if (!preview?.agentRevisions) return unavailable
        const draft = preview.agentRevisions
          .find(row => row.agentId === agentId && row.scope === scope && row.revision === revision)
        const lifecycle = draft?.lifecycle
        const eligible = operation === 'resume' && lifecycle === 'paused' ||
          operation === 'reapprove' && lifecycle === 'revoked' ||
          restriction === 'pause' && lifecycle === 'active' ||
          restriction === 'revoke' && (lifecycle === 'active' || lifecycle === 'approved' || lifecycle === 'paused')
        if (!draft || !eligible) {
          return { status: 'conflict' }
        }
        name = draft.name
      } else {
        const activating = operation === 'activate'
        const preview = bridgeRequest(session, {
          action: activating ? 'get_approved_agent_draft' : 'get_validated_agent_draft', ...target
        })
        if (preview.status === 'draft_conflict') return { status: 'conflict' }
        const draft = preview.draft as Record<string, unknown> | undefined
        const ready = activating ? 'draft_activation_ready' : 'draft_approval_ready'
        if (preview.status !== ready || draft?.agentId !== agentId ||
          draft.scope !== scope || draft.revision !== revision || !isDraftName(draft.name)) return unavailable
        name = draft.name
      }
      const { response } = await dialog.showMessageBox(window, {
        title: 'AskRex agent lifecycle',
        type: 'question',
        message: confirmation.message,
        detail: `Agent: ${name} (${agentId})\nWorkspace: ${scope}\n\n${confirmation.detail}`,
        buttons: ['Cancel', confirmation.label],
        cancelId: 0,
        defaultId: 0
      })
      await new Promise<void>(resolve => setImmediate(resolve))
      if (response !== 1 || !current()) return { status: 'cancelled' }
      const payload = { action: confirmation.action, ...target, ...(restriction ? { restriction } : {}) }
      const { status, draft: saved } = await writeConfirmedDraft(confirmation.flag, payload, current)
      if (status === 'draft_conflict') return { status: 'conflict' }
      if (restriction) {
        const expected = restriction === 'pause' ? 'paused' : 'revoked'
        return status === expected ? { status: expected } : unavailable
      }
      if (operation === 'activate' || operation === 'resume') {
        if (status === 'activated') return { status: operation === 'resume' ? 'resumed' : 'activated' }
        return status === 'activation_blocked' ? { status: 'blocked' } : unavailable
      }
      if (status === 'draft_validation_blocked') return { status: 'blocked' }
      const approved = saved as Record<string, unknown> | undefined
      if (status === 'draft_approved' && approved?.agentId === agentId && approved.scope === scope &&
        approved.name === name && typeof approved.revision === 'string' &&
        isRevision(approved.revision) && approved.revision !== revision) {
        return { status: 'approved', draft: { agentId, scope, name, revision: approved.revision } }
      }
      return unavailable
    } catch {
      return unavailable
    } finally {
      draftVisit = undefined
      cancelDraftConfirmation = undefined
      confirming = false
    }
  }
  ipcMain.handle(approveDraftChannel, (event, agentId: unknown, scope: unknown, revision: unknown, requestId: unknown) =>
    confirmAgentChange(event, agentId, scope, revision, requestId, 'approve')
  )
  ipcMain.handle(activateDraftChannel, (event, agentId: unknown, scope: unknown, revision: unknown, requestId: unknown) =>
    confirmAgentChange(event, agentId, scope, revision, requestId, 'activate')
  )
  ipcMain.handle(resumeAgentChannel, (event, agentId: unknown, scope: unknown, revision: unknown, requestId: unknown) =>
    confirmAgentChange(event, agentId, scope, revision, requestId, 'resume')
  )
  ipcMain.handle(reapproveAgentChannel, (event, agentId: unknown, scope: unknown, revision: unknown, requestId: unknown) =>
    confirmAgentChange(event, agentId, scope, revision, requestId, 'reapprove')
  )
  ipcMain.handle(restrictAgentChannel, (event, agentId: unknown, scope: unknown, revision: unknown,
    requestId: unknown, restriction: unknown) => restriction === 'pause' || restriction === 'revoke'
      ? confirmAgentChange(event, agentId, scope, revision, requestId, restriction)
      : { status: 'unavailable' })
  ipcMain.handle(cancelDraftChannel, (event, requestId: unknown) => {
    if (!currentSender(event) || !isScope(requestId)) return
    if (draftVisit?.requestId === requestId) draftVisit.retire()
    if (noteVisit?.requestId === requestId) {
      noteVisit = undefined
      noteOperation?.abort()
    }
  })
  async function readDraftReferences(event: IpcMainInvokeEvent, agentId: unknown, scope: unknown,
    revision: unknown, requestId: unknown): Promise<
    (Extract<AgentDraftReferenceReview, { status: 'ready' }> & { draft?: AgentDraftSummary }) |
    Exclude<AgentDraftReferenceReview, { status: 'ready' }> | { status: 'cancelled' }
  > {
    if (!isScope(agentId) || !isScope(scope) || typeof revision !== 'string' || !isRevision(revision) ||
      !isScope(requestId)) {
      return { status: 'unavailable' }
    }
    const { status, capabilities, skills, model, configuredModel, residentModel, runtimePolicy,
      draft: target, removableCapabilities } =
      await runDraftVisit(event, requestId, '--inspect-agent-draft-references', {
        action: 'inspect_agent_draft_references', agent_id: agentId, workspace: scope, expected_revision: revision
      })
    if (status === 'draft_conflict') return { status: 'conflict' }
    if (status === 'cancelled') return { status: 'cancelled' }
    const configuredRouteChecked = configuredModel === 'route_unavailable' ||
      configuredModel === 'outside_allowlist' || configuredModel === 'matches_configuration'
    const residentStateKnown = residentModel === 'cold' || residentModel === 'busy' ||
      residentModel === 'ready' || residentModel === 'unavailable' ||
      residentModel === 'route_unavailable' || residentModel === 'not_applicable'
    if (status === 'draft_references_checked' &&
      residentStateKnown &&
      (runtimePolicy === 'supported' || runtimePolicy === 'blocked') &&
      (configuredModel === 'matches_configuration'
        ? residentModel !== 'not_applicable'
        : residentModel === 'not_applicable') &&
      (capabilities === 'none' || capabilities === 'deny_only' || capabilities === 'resolved' ||
        capabilities === 'invalid_binding' || capabilities === 'unknown_capability') &&
      (skills === 'none' || skills === 'resolved' || skills === 'invalid_reference' || skills === 'unavailable') &&
      ((model === 'local_policy' && configuredRouteChecked) ||
        ((model === 'none' || model === 'invalid_policy' || model === 'unsupported_provider') &&
          configuredModel === 'not_applicable'))) {
      const result = { status: 'ready', capabilities, skills, model, configuredModel, residentModel, runtimePolicy } as const
      if (removableCapabilities === undefined && target === undefined) return result
      const draft = target as Record<string, unknown> | null | undefined
      if (capabilities !== 'resolved' || draft?.agentId !== agentId || draft.scope !== scope ||
        draft.revision !== revision || !isDraftName(draft.name) || !Array.isArray(removableCapabilities) ||
        removableCapabilities.length < 1 || removableCapabilities.length > 32 ||
        !removableCapabilities.every(isScope) || new Set(removableCapabilities).size !== removableCapabilities.length) {
        return { status: 'unavailable' }
      }
      return { ...result, removableCapabilities, draft: { agentId, scope, revision, name: draft.name } }
    }
    return { status: 'unavailable' }
  }
  ipcMain.handle(inspectDraftChannel, async (event, agentId: unknown, scope: unknown,
    revision: unknown, requestId: unknown): Promise<AgentDraftReferenceReview> => {
    const result = await readDraftReferences(event, agentId, scope, revision, requestId)
    if (result.status === 'cancelled') return { status: 'unavailable' }
    if (result.status !== 'ready') return result
    const { capabilities, skills, model, configuredModel, residentModel, runtimePolicy, removableCapabilities } = result
    return { status: 'ready', capabilities, skills, model, configuredModel, residentModel, runtimePolicy,
      ...(removableCapabilities === undefined ? {} : { removableCapabilities }) }
  })
  ipcMain.handle('rex:removeAgentDraftCapability', async (event, agentId: unknown, scope: unknown,
    revision: unknown, requestId: unknown, capabilityId: unknown): Promise<AgentDraftEditResult> => {
    if (!isScope(requestId) || !isScope(capabilityId)) return { status: 'unavailable' }
    const origin = visit
    const previous = await readDraftReferences(event, agentId, scope, revision, requestId)
    if (previous.status !== 'ready') return { status: previous.status }
    const { draft, removableCapabilities } = previous
    if (!draft || !removableCapabilities?.includes(capabilityId)) return { status: 'unavailable' }
    if (origin !== visit || !currentSender(event) || !window.isFocused()) return { status: 'cancelled' }
    return confirmDraftEdit(event, requestId, {
      message: 'Remove this capability from the agent draft?',
      detail: `Agent: ${draft.name} (${draft.agentId})\nWorkspace: ${draft.scope}\n\n` +
        `Remove every allow rule for ${capabilityId}.`,
      confirmLabel: 'Remove from draft'
    }, async (current) => {
      const result = await writeConfirmedDraft('--remove-agent-draft-capability', {
        action: 'remove_agent_draft_capability', agent_id: draft.agentId, workspace: draft.scope,
        expected_revision: draft.revision, capability_id: capabilityId
      }, current)
      if (!current()) return { status: 'cancelled' }
      if (result.status === 'draft_conflict') return { status: 'conflict' }
      const saved = result.draft as Record<string, unknown> | undefined
      if (result.status === 'draft_capability_removed' && result.capabilityId === capabilityId &&
        saved?.agentId === draft.agentId && saved.scope === draft.scope && saved.name === draft.name &&
        typeof saved.revision === 'string' && isRevision(saved.revision) && saved.revision !== draft.revision) {
        return { status: 'ready', draft: { ...draft, revision: saved.revision } }
      }
      return { status: 'unavailable' }
    })
  })
  ipcMain.handle(listMcpDraftsChannel, async (event, scope: unknown): Promise<McpDraftsResult> => {
    if (!currentSender(event) || !window.isFocused() || !isScope(scope)) return { status: 'unavailable' }
    endMcpVisit()
    const origin = mcpVisit
    const controller = new AbortController()
    mcpListRead = controller
    try {
      const { status, drafts } = await new Promise<Record<string, unknown>>((resolve) => {
        const child = execFile(
          resolvePythonCommand(),
          [resolveBridgePath('rex_agent_workspaces_bridge.py'), '--list-mcp-drafts'],
          { ...bridgeSpawnOptions(), signal: controller.signal, timeout: 7_000, maxBuffer: 16 * 1024, windowsHide: true },
          (error, stdout) => {
            if (error || controller.signal.aborted) return resolve({})
            try { resolve(JSON.parse(stdout)) } catch { resolve({}) }
          }
        )
        const input = child.stdin
        if (!input) { controller.abort(); resolve({}); return }
        input.on('error', () => { controller.abort(); resolve({}) })
        input.write(JSON.stringify(privateSessionPayload(session, {
          action: 'list_mcp_drafts', workspace: scope
        })) + '\n')
      })
      if (controller.signal.aborted || origin !== mcpVisit || !currentSender(event) || !window.isFocused() ||
        status !== 'mcp_drafts_ready' || !Array.isArray(drafts) || drafts.length > 64) {
        return { status: 'unavailable' }
      }
      const seen = new Set<string>()
      const revisions = new Map<string, string>()
      const projected = drafts.map((draft) => {
        const { serverId, transport, revision } = draft
        if (typeof serverId !== 'string' || serverId !== serverId.trim() ||
          !MCP_SERVER.test(serverId) || seen.has(serverId) ||
          (transport !== 'http' && transport !== 'stdio')) throw new Error('Invalid MCP draft list')
        if (transport === 'http') {
          if (typeof revision !== 'string' || !isRevision(revision) || revision.length !== 64) {
            throw new Error('Invalid MCP draft revision')
          }
          revisions.set(serverId, revision)
        }
        seen.add(serverId)
        return { serverId, transport }
      })
      mcpDrafts = { scope, ids: seen, revisions }
      return { status: 'ready', visit: origin, drafts: projected }
    } catch {
      return { status: 'unavailable' }
    } finally {
      if (mcpListRead === controller) mcpListRead = undefined
    }
  })
  ipcMain.handle(reviewMcpCatalogChannel, async (event, scope: unknown, serverId: unknown,
    listedVisit: unknown, requestId: unknown): Promise<McpCatalogReviewResult> => {
    const unavailable = { status: 'unavailable' } as const
    if (!currentSender(event) || !window.isFocused() || confirming || mcpOperation ||
      typeof requestId !== 'number' || !Number.isSafeInteger(requestId) || requestId < 1 ||
      !isScope(scope) || scope !== mcpDrafts?.scope || typeof serverId !== 'string' ||
      listedVisit !== mcpVisit) return unavailable
    const revision = mcpDrafts.revisions.get(serverId)
    if (!revision) return unavailable
    const origin = mcpVisit
    let cancelled = false
    try {
      return await new Promise<McpCatalogReviewResult>((resolve) => {
        const child = execFile(
          resolvePythonCommand(),
          [resolveBridgePath('rex_agent_workspaces_bridge.py'), '--review-mcp'],
          { ...bridgeSpawnOptions(), timeout: 12_000, maxBuffer: 64 * 1024, windowsHide: true },
          (error, stdout) => {
            if (error || cancelled || origin !== mcpVisit ||
              !currentSender(event) || !window.isFocused()) return resolve(unavailable)
            try {
              const { status, tools, rejected } = JSON.parse(stdout)
              if (status !== 'mcp_catalog_ready' || !Array.isArray(tools) ||
                !Number.isInteger(rejected) || rejected < 0 || tools.length + rejected > 512 ||
                new Set(tools).size !== tools.length || !tools.every(name =>
                  typeof name === 'string' && name === name.trim() && MCP_TOOL.test(name))) {
                return resolve(unavailable)
              }
              resolve({ status: 'ready', tools, rejected })
            } catch {
              resolve(unavailable)
            }
          }
        )
        const input = child.stdin
        if (!input) { child.kill(); resolve(unavailable); return }
        mcpOperation = {
          requestId,
          cancel: () => { cancelled = true; input.end() }
        }
        input.on('error', () => { cancelled = true; child.kill() })
        input.write(JSON.stringify(privateSessionPayload(session, {
          action: 'review_mcp_catalog', workspace: scope, server_id: serverId, draft_revision: revision
        })) + '\n')
      })
    } catch {
      return unavailable
    } finally {
      mcpOperation = undefined
    }
  })
  async function saveMcpDraft(event: IpcMainInvokeEvent, scope: unknown, serverId: unknown,
    listedVisit: unknown, requestId: unknown, endpoint: unknown, creating: boolean): Promise<McpDraftEditResult> {
    const unavailable = { status: 'unavailable' } as const
    if (!currentSender(event) || !window.isFocused() || confirming || mcpOperation ||
      typeof requestId !== 'number' || !Number.isSafeInteger(requestId) || requestId < 1 ||
      !isScope(scope) || scope !== mcpDrafts?.scope || typeof serverId !== 'string' ||
      listedVisit !== mcpVisit) return unavailable
    const revision = mcpDrafts.revisions.get(serverId)
    if (serverId !== serverId.trim() || !MCP_SERVER.test(serverId) || !isMcpEndpoint(endpoint)) {
      return { status: 'invalid' }
    }
    if (creating) {
      if (mcpDrafts.ids.has(serverId)) return { status: 'conflict' }
      if (mcpDrafts.ids.size >= 64) return { status: 'limit' }
    } else if (!revision) return unavailable
    let retired = false
    const current = (): boolean => !retired && listedVisit === mcpVisit &&
      currentSender(event) && window.isFocused()
    confirming = true
    mcpOperation = { requestId, cancel: () => { retired = true; cancelDraftConfirmation?.() } }
    try {
      const { response } = await dialog.showMessageBox(window, {
        title: 'AskRex disabled MCP drafts',
        type: 'question',
        message: creating ? 'Create this disabled MCP draft?' : 'Replace the loopback address for this draft?',
        detail: `Server: ${serverId}\nWorkspace: ${scope}\n\nNew address: ${endpoint}\nThe draft stays disabled.`,
        buttons: ['Cancel', creating ? 'Create draft' : 'Save address'],
        cancelId: 0,
        defaultId: 0
      })
      await new Promise<void>((resolve) => setImmediate(resolve))
      if (response !== 1 || !current()) return { status: 'cancelled' }
      mcpDrafts = undefined
      const result = await writeConfirmedDraft(creating ? '--create-mcp-draft' : '--replace-mcp-endpoint', {
        action: creating ? 'create_mcp_draft' : 'replace_mcp_endpoint',
        workspace: scope, server_id: serverId, endpoint,
        ...(creating ? {} : { draft_revision: revision })
      }, current)
      if (result.status === 'mcp_draft_saved') return { status: 'saved' }
      if (result.status === 'mcp_draft_conflict') return { status: 'conflict' }
      if (creating && result.status === 'mcp_draft_limit') return { status: 'limit' }
    } catch {
      // Keep private draft details out of diagnostics.
    } finally {
      mcpOperation = undefined
      cancelDraftConfirmation = undefined
      confirming = false
    }
    return unavailable
  }
  ipcMain.handle(replaceMcpEndpointChannel, (event, scope, serverId, listedVisit, requestId, endpoint) =>
    saveMcpDraft(event, scope, serverId, listedVisit, requestId, endpoint, false))
  ipcMain.handle(createMcpDraftChannel, (event, scope, serverId, listedVisit, requestId, endpoint) =>
    saveMcpDraft(event, scope, serverId, listedVisit, requestId, endpoint, true))
  ipcMain.handle(cancelMcpDraftOperationChannel, (event, requestId: unknown) => {
    if (currentSender(event) && mcpOperation?.requestId === requestId) mcpOperation?.cancel()
  })
  async function noteRequest(
    event: IpcMainInvokeEvent,
    action: 'get_agent_note' | 'set_agent_note',
    payload: Record<string, unknown>
  ): Promise<AgentNoteResult> {
    const unavailable = { status: 'unavailable' } as const
    noteOperation?.abort()
    const controller = new AbortController()
    noteOperation = controller
    try {
      const result = await new Promise<AgentNoteResult>((resolve) => {
        const flag = action === 'get_agent_note' ? '--get-agent-note' : '--set-agent-note'
        const child = execFile(
          resolvePythonCommand(),
          [resolveBridgePath('rex_agent_workspaces_bridge.py'), flag],
          { ...bridgeSpawnOptions(), timeout: 7_000, maxBuffer: 4096, windowsHide: true },
          (error, stdout) => {
            if (error || controller.signal.aborted || !currentSender(event) || !window.isFocused()) {
              return resolve(unavailable)
            }
            try {
              const { status, note, revision } = JSON.parse(stdout)
              if (status === 'note_ready' && isNote(note) && isRevision(revision)) {
                return resolve({ status: 'ready', note, revision })
              }
            } catch { /* Bridge failures may include the private note. */ }
            resolve(unavailable)
          }
        )
        const input = child.stdin
        if (!input) { child.kill(); resolve(unavailable); return }
        // EOF revokes the Core visit before its next private storage check.
        controller.signal.addEventListener('abort', () => {
          input.end()
          resolve(unavailable)
        }, { once: true })
        input.on('error', () => controller.abort())
        input.write(JSON.stringify(privateSessionPayload(session, { ...payload, action })) + '\n')
      })
      return !controller.signal.aborted && currentSender(event) && window.isFocused() ? result : unavailable
    } catch {
      return unavailable
    } finally {
      if (noteOperation === controller) noteOperation = undefined
    }
  }
  ipcMain.handle(getNoteChannel, (event, agentId: unknown, scope: unknown,
    requestId: unknown): Promise<AgentNoteResult> | AgentNoteResult => {
    const unavailable = { status: 'unavailable' } as const
    if (!currentSender(event) || !window.isFocused() || confirming || !isScope(agentId) || !isScope(scope) ||
      !isScope(requestId)) {
      return unavailable
    }
    const operation = { requestId }
    noteVisit = operation
    return noteRequest(event, 'get_agent_note', { agent_id: agentId, workspace: scope }).then(result =>
      noteVisit === operation ? result : unavailable
    ).finally(() => {
      if (noteVisit === operation) noteVisit = undefined
    })
  })
  ipcMain.handle(setNoteChannel, async (event, agentId: unknown, scope: unknown,
    note: unknown, revision: unknown, requestId: unknown): Promise<AgentNoteResult> => {
    if (!currentSender(event) || !window.isFocused() || !isScope(agentId) || !isScope(scope) ||
      !isNote(note) || !isRevision(revision) || !isScope(requestId) || confirming) return { status: 'unavailable' }
    const target = { agent_id: agentId, workspace: scope }
    const origin = visit
    const operation = { requestId }
    const current = (): boolean => noteVisit === operation && origin === visit &&
      currentSender(event) && window.isFocused()
    noteVisit = operation
    confirming = true
    try {
      const previous = await noteRequest(event, 'get_agent_note', target)
      if (!current()) return { status: 'cancelled' }
      if (previous.status !== 'ready' || previous.revision !== revision) return { status: 'unavailable' }
      if (previous.note === note) return previous
      const { response } = await dialog.showMessageBox(window, {
        title: 'AskRex private agent memory',
        type: 'question',
        message: note ? `Save a private note for ${agentId}?` : `Clear the private note for ${agentId}?`,
        detail: note ? `Workspace: ${scope}\n\n${note}` : `Workspace: ${scope}`,
        buttons: ['Cancel', note ? 'Save note' : 'Clear note'],
        defaultId: 0,
        cancelId: 0
      })
      await new Promise<void>((resolve) => setImmediate(resolve))
      if (response !== 1 || !current()) {
        return { status: 'cancelled' }
      }
      const saved = await noteRequest(event, 'set_agent_note', { ...target, note, expected_revision: revision })
      return current() && saved.status === 'ready' && saved.note === note ? saved : { status: 'unavailable' }
    } catch {
      return { status: 'unavailable' }
    } finally {
      if (noteVisit === operation) noteVisit = undefined
      confirming = false
    }
  })
  ipcMain.handle(changeChannel, async (event, scope: unknown, allowed: unknown): Promise<AgentWorkspacesResult> => {
    if (!currentSender(event) || !window.isFocused() || !isScope(scope) || typeof allowed !== 'boolean' || confirming) {
      return { status: 'unavailable' }
    }
    const origin = visit
    confirming = true
    try {
      const decision = allowed ? 'Allow' : 'Remove access'
      const { response } = await dialog.showMessageBox(window, {
        title: 'AskRex agent workspace access',
        type: 'question',
        message: `${decision} for workspace ${scope}?`,
        detail: allowed
          ? 'Agents still need their own approval and permissions to run in this workspace.'
          : 'Agents lose permission to run in this workspace under your profile.',
        buttons: ['Cancel', decision],
        defaultId: 0,
        cancelId: 0
      })
      if (response !== 1 || origin !== visit || !currentSender(event)) return { status: 'cancelled' }
      return callBridge(session, { action: 'set', workspace: scope, allowed })
    } catch {
      return { status: 'unavailable' }
    } finally {
      confirming = false
    }
  })

  ipcMain.handle(monitorChannel, async (event, agentId: unknown, resume: unknown): Promise<AgentMonitorRegistrationResult> => {
    if (!currentSender(event) || !window.isFocused() || !isScope(agentId) || typeof resume !== 'boolean' || confirming) return 'unavailable'
    const preview = readWorkspaces(session, { action: 'list' })?.monitorCandidates.find(row => row.agentId === agentId)
    if (!preview || preview.paused !== resume) return 'unavailable'
    const origin = visit
    confirming = true
    try {
      const { response } = await dialog.showMessageBox(window, {
        title: 'AskRex background monitoring',
        type: 'question',
        message: resume ? `Resume hourly monitoring for ${preview.name}?` : `Schedule ${preview.name} to run hourly?`,
        detail: `Agent ${preview.agentId} in workspace ${preview.scope} needs current read-only permissions and a monitoring grant at each run. ` +
          (resume ? 'Missed runs are skipped. This does not run the monitor immediately.' : 'You can pause or remove this schedule in Tasks.'),
        buttons: ['Cancel', resume ? 'Resume hourly run' : 'Schedule hourly run'],
        defaultId: 0,
        cancelId: 0
      })
      if (response !== 1 || origin !== visit || !currentSender(event)) return 'cancelled'
      const reply = bridgeRequest(session, {
        action: resume ? 'resume_monitor' : 'register_monitor',
        ...(resume ? { confirmed_schedule: preview.resume } : {}),
        agent_id: preview.agentId,
        confirmed_digest: preview.digest,
        interval_seconds: preview.intervalSeconds
      })
      const expected = resume ? 'resumed' : 'scheduled'
      return reply.status === expected ? expected : 'unavailable'
    } catch {
      return 'unavailable'
    } finally {
      confirming = false
    }
  })

  ipcMain.handle(getMonitoringChannel, (event): ScheduledMonitoringResult =>
    currentSender(event) ? readMonitoring(session, { action: 'get_scheduled_monitoring' }) : { status: 'unavailable' }
  )

  ipcMain.handle(setMonitoringChannel, async (event, allowed: unknown): Promise<ScheduledMonitoringResult> => {
    if (!currentSender(event) || !window.isFocused() || typeof allowed !== 'boolean' || confirming) return { status: 'unavailable' }
    const existing = readMonitoring(session, { action: 'get_scheduled_monitoring' })
    if (existing.status !== 'ready' || (allowed && existing.paused)) return { status: 'unavailable' }
    if ((existing.expiresAt !== null) === allowed) return existing
    const origin = visit
    confirming = true
    try {
      const decision = allowed ? 'Allow for 24 hours' : 'Revoke monitoring'
      const { response } = await dialog.showMessageBox(window, {
        title: 'AskRex scheduled monitoring permission',
        type: 'question',
        message: allowed ? 'Allow scheduled monitoring for 24 hours?' : 'Revoke scheduled monitoring?',
        detail: allowed
          ? 'Existing schedules may run under their current read-only permissions. Notifications and actions keep their separate permissions.'
          : 'All your scheduled agent checks will wait for monitoring permission again.',
        buttons: ['Cancel', decision],
        defaultId: 0,
        cancelId: 0
      })
      if (response !== 1 || origin !== visit || !currentSender(event)) return { status: 'cancelled' }
      return readMonitoring(session, { action: 'set_scheduled_monitoring', allowed })
    } catch {
      return { status: 'unavailable' }
    } finally {
      confirming = false
    }
  })
}
