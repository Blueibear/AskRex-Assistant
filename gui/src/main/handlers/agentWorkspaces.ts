import { dialog, ipcMain, type BrowserWindow, type IpcMainInvokeEvent, type MessageBoxOptions } from 'electron'
import { execFile } from 'node:child_process'
import { randomUUID } from 'node:crypto'
import { platform } from 'node:os'
import { draftAutomationFields, isStoredAutomation, storedAutomationLabels } from '../../types/agentDraftAutomation'
import { unsupportedAgentDraftPolicyLabels } from '../../types/ipc'
import type {
  AgentConsentResult, AgentConsentStatus, CalendarConsentResult, FileAgentConsentResult, RepositoryArchiveSelection,
  TimerAgentCandidate, TimerAgentCandidates
} from '../../types/ipc'
import type {
  AgentDraftEditResult, AgentDraftLifecycleResult, AgentDraftReferenceReview, AgentDraftTextResult,
  AgentDraftUnsupportedPolicy, AgentMonitorCandidate,
  AgentMonitorRegistrationResult, AgentRunHistoryResult, AgentRunSummary,
  AgentNoteResult, AgentRestriction, AgentWorkspaceCreateResult, AgentWorkspacesResult, McpCatalogReviewResult, McpDraftEditResult, McpDraftsResult,
  ScheduledMonitoringResult, WorkspaceAgent, WorkspaceAgentRevision
} from '../../types/ipc'
import { bridgeSpawnOptions, resolveBridgePath, resolvePythonCommand } from '../bridgeResolver'
import { privateSessionPayload, type ElectronSessionIdentity } from '../sessionIdentity'
import { isTrustedRendererUrl } from '../window'
import { FILE_AGENT_REVIEW_MS, reviewFileAgentInDialogs } from './fileAgentReview'

const SCOPE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/
const MCP_SERVER = /^[a-z0-9][a-z0-9_-]{0,47}$/
const MCP_TOOL = /^[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}$/
const MCP_RESOURCE_NON_PRINTABLE = /(?! )[\p{C}\p{Z}]/u
const MCP_ENDPOINT = /^https?:\/\/(?:127\.0\.0\.1|\[::1\])(?::([0-9]{1,5}))?(\/[A-Za-z0-9._~/-]*)$/
const AGENT_STATES = ['draft', 'validated', 'approved', 'active', 'paused', 'revoked'] as const
const REQUEST_ID = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/
const WORKSPACE_INVENTORY_MAX_BYTES = 1024 * 1024
const REPOSITORY_REVIEW_MS = 60_000
const TIMER_REVIEW_MS = 60_000
const RUN_STATES = ['running', 'completed', 'failed', 'cancelled', 'interrupted'] as const
const ACTION_OUTCOMES = ['completed', 'verified', 'unverified', 'failed', 'cancelled'] as const

function isUnsupportedDraftPolicy(value: unknown): value is AgentDraftUnsupportedPolicy {
  return typeof value === 'string' && Object.hasOwn(unsupportedAgentDraftPolicyLabels, value)
}

function referenceGroup(value: unknown): { count: number; digest: string } | null {
  const group = value as Record<string, unknown> | null | undefined
  if (typeof group?.count !== 'number' || !Number.isSafeInteger(group.count) || group.count < 1 ||
    typeof group.digest !== 'string' || !isRevision(group.digest)) return null
  return { count: group.count, digest: group.digest }
}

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

function isWorkspaceGrantRevision(value: unknown): value is string {
  return typeof value === 'string' && (value === 'legacy' || /^[0-9a-f]{32}$/.test(value))
}

function isDraftText(value: unknown, limit: number): value is string {
  return typeof value === 'string' && value.length > 0 && value.length <= limit &&
    value === value.trim() && !/[\p{C}\p{Zl}\p{Zp}]/u.test(value)
}

function isDraftName(value: unknown): value is string {
  return isDraftText(value, 120)
}

function isHomeLightEntity(value: unknown): value is string {
  return typeof value === 'string' && value === value.trim() && /^light\.[a-z0-9_]{1,64}$/.test(value)
}

function isTimerId(value: unknown): value is string {
  return typeof value === 'string' && value.length === 16 && /^tmr_[0-9a-f]{12}$/.test(value)
}

function projectTimerCandidates(result: Record<string, unknown>): TimerAgentCandidates {
  if (result.status !== 'timer_agent_candidates_ready' || !Array.isArray(result.timers) ||
    result.timers.length > 40) return { status: 'unavailable' }
  const timers: TimerAgentCandidate[] = []
  for (const entry of result.timers) {
    const { timerId, name, deadlineAt } = (entry ?? {}) as Record<string, unknown>
    if (!isTimerId(timerId) || (name !== null && !isDraftName(name)) ||
      typeof deadlineAt !== 'string' || !Number.isFinite(Date.parse(deadlineAt))) return { status: 'unavailable' }
    timers.push({ timerId, name, deadlineAt })
  }
  return { status: 'ready', timers }
}

function isHomeServer(value: unknown): value is string {
  if (!isDraftText(value, 320) || !/^https?:\/\/[^/?#\\]+$/.test(value)) return false
  try {
    const url = new URL(value)
    return !!url.hostname && !url.username && !url.password
  } catch {
    return false
  }
}

function isGitHubRepository(value: unknown): value is string {
  return typeof value === 'string' && value === value.trim() &&
    /^[a-z\d][a-z\d-]{0,38}\/[a-z\d._-]{1,100}$/i.test(value) && !/\/\.{1,2}$/.test(value)
}

function isGitHubProviderId(value: unknown): value is string {
  return typeof value === 'string' && /^[1-9]\d{0,18}$/.test(value) &&
    value === value.trim() && BigInt(value) < 2n ** 63n
}

function isRepositoryArchiveSelection(value: unknown): value is RepositoryArchiveSelection {
  if (!value || typeof value !== 'object' || Object.keys(value).length !== 6) return false
  const selection = value as Record<string, unknown>
  return isScope(selection.agentId) && isScope(selection.scope) && isGitHubRepository(selection.repository) &&
    [selection.repositoryId, selection.appId, selection.installationId].every(isGitHubProviderId)
}

function projectAgentConsent(result: Record<string, unknown>, status: string,
  source?: 'light' | 'repository'): AgentConsentStatus {
  const unavailable = { status: 'unavailable' } as const
  if (result.status !== status) return unavailable
  if (result.approval === null) return { status: 'ready', approval: null }
  if (!result.approval || typeof result.approval !== 'object') return unavailable
  const { name, scope, expiresAt, entityId, repository } = result.approval as Record<string, unknown>
  if (!isDraftName(name) || !isScope(scope) || typeof expiresAt !== 'string' ||
    !Number.isFinite(Date.parse(expiresAt))) return unavailable
  if (source === 'light') {
    return isHomeLightEntity(entityId) ? { status: 'ready', approval: { name, scope, expiresAt, entityId } } : unavailable
  }
  if (source === 'repository') {
    return isGitHubRepository(repository) ? { status: 'ready', approval: { name, scope, expiresAt, repository } } : unavailable
  }
  return { status: 'ready', approval: { name, scope, expiresAt } }
}

function isMcpEndpoint(value: unknown): value is string {
  if (typeof value !== 'string' || value.length > 512 || value !== value.trim()) return false
  const match = MCP_ENDPOINT.exec(value)
  if (!match) return false
  const [, port, path] = match
  return (!port || (Number(port) >= 1 && Number(port) <= 65_535)) &&
    !path.includes('//') && !path.split('/').some(segment => segment === '.' || segment === '..')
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
    const { runId, status, durationMs, agentVersion, calendarStarted = false, inboxStarted = false, homeLightStarted,
      repositoryStarted, timerStarted, fileStarted, linkedActionCount = null, actionOutcomes = null } = row as Record<string, unknown>
    const state = RUN_STATES.find(known => known === status)
    if (typeof runId !== 'string' || !/^[0-9a-f]{32}$/.test(runId) || seen.has(runId) || !state ||
      typeof agentVersion !== 'number' || !Number.isSafeInteger(agentVersion) || agentVersion < 1 ||
      typeof calendarStarted !== 'boolean' || typeof inboxStarted !== 'boolean' ||
      (homeLightStarted !== undefined && homeLightStarted !== true) ||
      (repositoryStarted !== undefined && repositoryStarted !== true) ||
      (timerStarted !== undefined && timerStarted !== true) ||
      (fileStarted !== undefined && fileStarted !== true) ||
      [calendarStarted, inboxStarted, homeLightStarted, repositoryStarted, timerStarted, fileStarted].filter(Boolean).length > 1 ||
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
    summaries.push({
      runId, status: state, durationMs, agentVersion, calendarStarted, inboxStarted,
      ...(homeLightStarted ? { homeLightStarted } : {}),
      ...(repositoryStarted ? { repositoryStarted } : {}),
      ...(timerStarted ? { timerStarted } : {}),
      ...(fileStarted ? { fileStarted } : {}),
      linkedActionCount, actionOutcomes: outcomes
    })
  }
  return { status: 'ready', runs: summaries }
}

type MonitorPreview = AgentMonitorCandidate & { digest: string; intervalSeconds: number; resume?: string; fixedSchedule?: string }
type MonitorInboxPreview = WorkspaceAgent & { jobId: string; digest: string; expiresAt: string | null; scheduleLabel?: string }
type MonitorInboxResult = 'inbox_allowed' | 'inbox_revoked' | 'cancelled' | 'unavailable'

const HOURLY_MONITOR = 'interval:3600'

function dailyMonitorLabel(value: string): string | undefined {
  const match = /^daily:([01][0-9]|2[0-3]):([0-5][0-9])@([A-Za-z0-9_+/-]{1,100})$/.exec(value)
  if (match && match[0] === value) return `every day at ${match[1]}:${match[2]} (${match[3]})`
  return undefined
}

function readMonitorSchedule(value: unknown): string | undefined {
  if (value === undefined) return undefined
  if (typeof value === 'string' && (value === HOURLY_MONITOR || dailyMonitorLabel(value))) return value
  throw new Error('Invalid monitor schedule')
}

function selectedDailyMonitor(value: unknown): string | null {
  const daily = value as Record<string, unknown> | null
  if (!daily || typeof daily.time !== 'string' || daily.time.length !== 5 ||
    typeof daily.timeZone !== 'string' || daily.timeZone.length > 100) return null
  const schedule = `daily:${daily.time}@${daily.timeZone}`
  if (!dailyMonitorLabel(schedule)) return null
  try {
    new Intl.DateTimeFormat(undefined, { timeZone: daily.timeZone })
    return schedule
  } catch {
    return null
  }
}
type AgentDraftSummary = WorkspaceAgent & { revision: string }
type AgentDraftEdit = { kind: 'rename'; name: string } | { kind: 'archive' }
type AgentDraftConfirmationResult =
  | { status: 'approved'; draft: AgentDraftSummary }
  | { status: Exclude<AgentDraftLifecycleResult['status'], 'approved' | 'validated'> }
type AgentConfirmation = 'approve' | 'activate' | 'resume' | 'reapprove' | AgentRestriction
const AGENT_CONFIRMATION = {
  approve: { preview: 'get_validated_agent_draft', ready: 'draft_approval_ready',
    label: 'Approve draft', message: 'Approve this validated agent draft?',
    detail: 'Save approval for this exact revision. Activation requires a separate step.',
    flag: '--approve-agent', action: 'approve_agent_draft' },
  activate: { preview: 'get_approved_agent_draft', ready: 'draft_activation_ready',
    label: 'Activate agent', message: 'Activate this approved agent?',
    detail: 'Activate this exact revision if the local model is ready. Scheduled runs, calendar runs, and Inbox notices each require separate approval in Context & Privacy.',
    flag: '--activate-agent', action: 'activate_agent_draft' },
  resume: { preview: 'get_paused_agent_draft', ready: 'draft_resume_ready',
    label: 'Resume agent', message: 'Resume this paused agent?',
    detail: 'Allow interactive runs for this exact revision if the local model is ready.',
    flag: '--resume-agent', action: 'resume_agent' },
  reapprove: { preview: 'get_revoked_agent_draft', ready: 'draft_approval_ready',
    label: 'Approve again', message: 'Approve this revoked agent again?',
    detail: 'Save new approval for this exact revision. Activation requires a separate step.',
    flag: '--reapprove-agent', action: 'reapprove_agent' },
  pause: { preview: 'get_agent_revision', ready: 'agent_revision_ready',
    label: 'Pause agent', message: 'Pause this agent?',
    detail: 'The agent cannot start new runs while paused.', flag: '--restrict-agent', action: 'restrict_agent' },
  revoke: { preview: 'get_agent_revision', ready: 'agent_revision_ready',
    label: 'Revoke approval', message: 'Revoke approval for this agent?',
    detail: 'The agent will lose approval to run. Existing records are preserved.',
    flag: '--restrict-agent', action: 'restrict_agent' },
  private_memory: { preview: 'get_agent_revision', ready: 'agent_revision_ready',
    label: 'Stop memory use', message: 'Stop this agent using its private memory?',
    detail: 'The agent keeps its current status but can no longer read its private notes. ' +
      'A run that already started stops. The saved notes are kept.',
    flag: '--restrict-agent', action: 'restrict_agent' }
} as const

type AgentChangeTarget = { agent_id: string; workspace: string; expected_revision: string }
type AgentChangeFields =
  | { confirmed_activation: string }
  | { workspace_grant_revision: string; confirmed_approval: string }
  | { workspace_grant_revision: string; restriction: AgentRestriction }
type AgentChangeReview =
  | { status: 'ready'; name: string; fields: AgentChangeFields }
  | { status: 'blocked' | 'conflict' | 'unavailable' }

function agentChangeTarget(agentId: unknown, scope: unknown, revision: unknown): AgentChangeTarget | null {
  if (!isScope(agentId) || !isScope(scope) || typeof revision !== 'string' || !isRevision(revision)) return null
  return { agent_id: agentId, workspace: scope, expected_revision: revision }
}

function restrictionEligible(restriction: AgentRestriction, lifecycle: unknown, privateMemory: boolean): boolean {
  switch (restriction) {
    case 'pause': return lifecycle === 'active'
    case 'revoke': return lifecycle === 'active' || lifecycle === 'approved' || lifecycle === 'paused'
    case 'private_memory': return privateMemory && lifecycle !== 'draft' && lifecycle !== 'validated'
  }
}

function reviewAgentChange(operation: AgentConfirmation, target: AgentChangeTarget,
  preview: Record<string, unknown>): AgentChangeReview {
  const { status } = preview
  if (status === 'draft_conflict') return { status: 'conflict' }
  if ((operation === 'activate' || operation === 'resume') && status === 'activation_blocked') {
    return { status: 'blocked' }
  }
  if ((operation === 'approve' || operation === 'reapprove') && status === 'draft_validation_blocked') {
    return { status: 'blocked' }
  }
  const draft = preview.draft as Record<string, unknown> | undefined
  if (status !== AGENT_CONFIRMATION[operation].ready || draft?.agentId !== target.agent_id ||
    draft.scope !== target.workspace || draft.revision !== target.expected_revision || !isDraftName(draft.name)) {
    return { status: 'unavailable' }
  }
  return reviewAgentAuthority(operation, draft.name, preview)
}

function reviewAgentAuthority(operation: AgentConfirmation, name: string,
  preview: Record<string, unknown>): AgentChangeReview {
  const unavailable = { status: 'unavailable' } as const
  if (operation === 'activate' || operation === 'resume') {
    const { activationDigest } = preview
    if (typeof activationDigest !== 'string' || !isRevision(activationDigest)) return unavailable
    return { status: 'ready', name, fields: { confirmed_activation: activationDigest } }
  }

  const { workspaceGrantRevision } = preview
  if (!isWorkspaceGrantRevision(workspaceGrantRevision)) return unavailable
  const grant = { workspace_grant_revision: workspaceGrantRevision }
  if (operation === 'approve' || operation === 'reapprove') {
    const { approvalDigest } = preview
    if (typeof approvalDigest !== 'string' || !isRevision(approvalDigest)) return unavailable
    return { status: 'ready', name, fields: { ...grant, confirmed_approval: approvalDigest } }
  }

  const { lifecycle, privateMemory } = preview
  if (!AGENT_STATES.some(state => state === lifecycle) || typeof privateMemory !== 'boolean') return unavailable
  if (!restrictionEligible(operation, lifecycle, privateMemory)) return { status: 'conflict' }
  return { status: 'ready', name, fields: { restriction: operation, ...grant } }
}

function projectAgentChange(operation: AgentConfirmation, target: AgentChangeTarget, name: string,
  lifecycle: unknown, reply: Record<string, unknown>): AgentDraftConfirmationResult {
  const unavailable = { status: 'unavailable' } as const
  const { status } = reply
  if (status === 'draft_conflict') return { status: 'conflict' }
  if (operation === 'private_memory') {
    // Withdrawal narrows authority only, so the lifecycle must be unchanged.
    return status === 'private_memory_withdrawn' && reply.lifecycle === lifecycle
      ? { status: 'private_memory_withdrawn' }
      : unavailable
  }
  if (operation === 'pause' || operation === 'revoke') {
    const expected = operation === 'pause' ? 'paused' : 'revoked'
    return status === expected ? { status: expected } : unavailable
  }
  if (operation === 'activate' || operation === 'resume') {
    if (status === 'activated') return { status: operation === 'resume' ? 'resumed' : 'activated' }
    return status === 'activation_blocked' ? { status: 'blocked' } : unavailable
  }
  return projectAgentApproval(target, name, reply)
}

function projectAgentApproval(target: AgentChangeTarget, name: string,
  reply: Record<string, unknown>): AgentDraftConfirmationResult {
  if (reply.status === 'draft_validation_blocked') return { status: 'blocked' }
  const { agent_id: agentId, workspace: scope, expected_revision: revision } = target
  const approved = reply.draft as Record<string, unknown> | undefined
  if (reply.status === 'draft_approved' && approved?.agentId === agentId && approved.scope === scope &&
    approved.name === name && typeof approved.revision === 'string' &&
    isRevision(approved.revision) && approved.revision !== revision) {
    return { status: 'approved', draft: { agentId, scope, name, revision: approved.revision } }
  }
  return { status: 'unavailable' }
}

type WorkspacePreview = Omit<Extract<AgentWorkspacesResult, { status: 'ready' }>, 'monitorCandidates' | 'monitorInbox'> & {
  draftAgents?: AgentDraftSummary[]
  monitorCandidates: MonitorPreview[]
  monitorInbox?: MonitorInboxPreview[]
}

function parseWorkspaces(data: Record<string, unknown>): WorkspacePreview | null {
  try {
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
      const fixedSchedule = readMonitorSchedule(row.fixedSchedule)
      if (typeof row.digest !== 'string' ||
        !/^[0-9a-f]{64}$/.test(row.digest) || row.intervalSeconds !== 3600 ||
        (row.resume !== undefined && (typeof row.resume !== 'string' ||
          !/^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}:[0-9a-f]{64}$/.test(row.resume)))) {
        throw new Error('Invalid monitor list')
      }
      return {
        ...agent, digest: row.digest,
        intervalSeconds: row.intervalSeconds, paused: row.resume !== undefined, resume: row.resume,
        fixedSchedule,
        ...(fixedSchedule ? { scheduleLabel: dailyMonitorLabel(fixedSchedule) ?? 'every hour' } : {})
      }
    })
    const monitorInboxIds = new Set<string>()
    const monitorInboxAgents = new Set<string>()
    const monitorInbox = data.monitorInbox === undefined ? undefined : ((): MonitorInboxPreview[] => {
      if (!Array.isArray(data.monitorInbox)) throw new Error('Invalid monitor Inbox list')
      return data.monitorInbox.map(row => {
        const agent = readAgent(row, monitorInboxAgents)
        const { jobId, digest, expiresAt } = row
        const fixedSchedule = readMonitorSchedule(row.fixedSchedule)
        if (typeof jobId !== 'string' || !REQUEST_ID.test(jobId) || monitorInboxIds.has(jobId) ||
          typeof digest !== 'string' || !isRevision(digest) ||
          (expiresAt !== null && (typeof expiresAt !== 'string' || !Number.isFinite(Date.parse(expiresAt))))) {
          throw new Error('Invalid monitor Inbox permission')
        }
        monitorInboxIds.add(jobId)
        return { ...agent, jobId, digest, expiresAt,
          ...(fixedSchedule ? { scheduleLabel: dailyMonitorLabel(fixedSchedule) ?? 'every hour' } : {}) }
      })
    })()
    return {
      status: 'ready', workspaces, definitionsAvailable: data.definitionsAvailable, monitorCandidates, memoryAgents,
      ...(monitorInbox ? { monitorInbox } : {}),
      ...(draftAgents ? { draftAgents } : {}),
      ...(agentRevisions ? { agentRevisions } : {}),
      ...(localAgents ? { localAgents } : {})
    }
  } catch {
    return null
  }
}

function projectWorkspaces(result: WorkspacePreview | null): AgentWorkspacesResult {
  if (!result) return { status: 'unavailable' }
  const monitorCandidates = result.monitorCandidates.map(({ agentId, name, scope, paused, scheduleLabel }) =>
    ({ agentId, name, scope, paused, ...(scheduleLabel ? { scheduleLabel } : {}) }))
  const monitorInbox = result.monitorInbox?.map(({ agentId, name, scope, jobId, expiresAt }) =>
    ({ agentId, name, scope, jobId, expiresAt }))
  const { workspaces, definitionsAvailable, memoryAgents, localAgents, agentRevisions } = result
  return {
    status: 'ready', workspaces, definitionsAvailable, memoryAgents, monitorCandidates,
    ...(monitorInbox ? { monitorInbox } : {}),
    ...(agentRevisions ? { agentRevisions } : {}),
    ...(localAgents ? { localAgents } : {})
  }
}

function projectMonitoring(result: Record<string, unknown>): ScheduledMonitoringResult {
  if (result.status !== 'monitoring_ready' || !result.monitoring || typeof result.monitoring !== 'object') {
    return { status: 'unavailable' }
  }
  const { expiresAt, paused } = result.monitoring as Record<string, unknown>
  if (typeof paused !== 'boolean' || (expiresAt !== null &&
    (typeof expiresAt !== 'string' || !Number.isFinite(Date.parse(expiresAt))))) {
    return { status: 'unavailable' }
  }
  return { status: 'ready', expiresAt, paused }
}

function projectCalendarConsent(result: Record<string, unknown>): CalendarConsentResult {
  const { status, configured, paused, monitorExpiresAt, notifyExpiresAt } = result
  const isExpiry = (value: unknown): value is string | null =>
    value === null || (typeof value === 'string' && Number.isFinite(Date.parse(value)))
  if (status !== 'calendar_consent_ready' || typeof configured !== 'boolean' || typeof paused !== 'boolean' ||
    !isExpiry(monitorExpiresAt) || !isExpiry(notifyExpiresAt)) return { status: 'unavailable' }
  return { status: 'ready', configured, paused, monitorExpiresAt, notifyExpiresAt }
}

function calendarConsentReview(preview: Record<string, unknown>, allowed: boolean) {
  const state = projectCalendarConsent(preview)
  if (state.status !== 'ready') return null
  if (!allowed) return { sourceReview: '', binding: null }
  const { binding, source, sourceKind } = preview
  if (state.paused || !state.configured || typeof binding !== 'string' ||
    !isRevision(binding) || !isDraftText(source, 1000) ||
    (sourceKind !== 'local' && sourceKind !== 'https')) return null
  const sourceReview = sourceKind === 'https'
    ? `Configured feed server: ${source}\nFeed reference: ${binding.slice(0, 12)}`
    : `Local calendar: ${source}`
  return { sourceReview, binding }
}

function calendarConsentPrompt(kind: 'monitor' | 'notify', allowed: boolean, sourceReview: string) {
  const operation = kind === 'monitor' ? 'background calendar reads' : 'private mobile calendar notices'
  return {
    title: 'AskRex calendar permissions',
    message: `${allowed ? 'Allow' : 'Revoke'} ${operation}?`,
    detail: allowed ? `${sourceReview}\n\nThis permission expires after 24 hours. ` +
      'Background reads and saving notices to your personal AskRex Inbox require separate permissions.'
      : 'This removes this calendar permission from your profile across all calendar sources.',
    confirmLabel: allowed ? 'Allow for 24 hours' : 'Revoke permission'
  }
}

function monitorSelection(listing: WorkspacePreview | null, agentId: string, resume: boolean, daily: string | undefined) {
  const preview = listing?.monitorCandidates.find(row => row.agentId === agentId)
  if (!preview || preview.paused !== resume || (daily && preview.fixedSchedule)) return null
  const schedule = preview.fixedSchedule ?? daily ?? HOURLY_MONITOR
  return { preview, schedule, label: dailyMonitorLabel(schedule) }
}

function monitorPrompt(preview: MonitorPreview, resume: boolean, label: string | undefined): MessageBoxOptions {
  const button = label ? (resume ? 'Resume daily run' : 'Schedule daily run')
    : (resume ? 'Resume hourly run' : 'Schedule hourly run')
  return {
    title: 'AskRex background monitoring',
    type: 'question',
    message: label
      ? `${resume ? 'Resume monitoring' : 'Schedule monitoring'} for ${preview.name} ${label}?`
      : resume ? `Resume hourly monitoring for ${preview.name}?` : `Schedule ${preview.name} to run hourly?`,
    detail: `Agent ${preview.agentId} in workspace ${preview.scope} needs current read-only permissions and a monitoring grant at each run. ` +
      (label ? 'If the local time is skipped, that day is skipped. If it happens twice, the monitor uses the first time. ' : '') +
      (resume ? 'Missed runs are skipped. This does not run the monitor immediately.' : 'You can pause or remove this schedule in Tasks.'),
    buttons: ['Cancel', button],
    defaultId: 0,
    cancelId: 0
  }
}

export function registerAgentWorkspaceHandlers(window: BrowserWindow, session: ElectronSessionIdentity): void {
  const contents = window.webContents
  const listChannel = 'rex:listAgentWorkspaces'
  const cancelListChannel = 'rex:cancelAgentWorkspaceList'
  const listRunChannel = 'rex:listAgentRuns'
  const cancelRunHistoryChannel = 'rex:cancelAgentRunHistory'
  const createWorkspaceChannel = 'rex:createFirstAgentWorkspace'
  const createDraftChannel = 'rex:createAgentDraft'
  const cloneDraftChannel = 'rex:cloneAgentDraft'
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
  const setMotionChannel = 'rex:setAgentDraftMotion'
  const archiveDraftChannel = 'rex:archiveAgentDraft'
  const inspectDraftChannel = 'rex:inspectAgentDraftReferences'
  const addProcedureChannel = 'rex:addAgentDraftProcedure'
  const removeProcedureChannel = 'rex:removeAgentDraftProcedure'
  const removeObsoleteProceduresChannel = 'rex:removeObsoleteAgentDraftProcedures'
  const clearDraftAutomationChannel = 'rex:clearAgentDraftAutomation'
  const clearDraftPolicyChannel = 'rex:clearAgentDraftPolicy'
  const setDraftAutomationChannel = 'rex:setAgentDraftAutomation'
  const removeCapabilityChannel = 'rex:removeAgentDraftCapability'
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
  const monitorInboxChannel = 'rex:setMonitorInboxConsent'
  const getNoteChannel = 'rex:getAgentNote'
  const setNoteChannel = 'rex:setAgentNote'
  const getMonitoringChannel = 'rex:getScheduledMonitoring'
  const setMonitoringChannel = 'rex:setScheduledMonitoring'
  const getCalendarConsentChannel = 'rex:getCalendarConsent'
  const getCalendarAgentConsentChannel = 'rex:getCalendarAgentConsent'
  const getInboxAgentConsentChannel = 'rex:getInboxAgentConsent'
  const getHomeLightAgentConsentChannel = 'rex:getHomeLightAgentConsent'
  const listTimerAgentCandidatesChannel = 'rex:listTimerAgentCandidates'
  const getTimerAgentConsentChannel = 'rex:getTimerAgentConsent'
  const getRepositoryAgentConsentChannel = 'rex:getRepositoryAgentConsent'
  const setCalendarConsentChannel = 'rex:setCalendarConsent'
  const setCalendarAgentConsentChannel = 'rex:setCalendarAgentConsent'
  const setInboxAgentConsentChannel = 'rex:setInboxAgentConsent'
  const setHomeLightAgentConsentChannel = 'rex:setHomeLightAgentConsent'
  const setTimerAgentConsentChannel = 'rex:setTimerAgentConsent'
  const setFileAgentConsentChannel = 'rex:setFileAgentConsent'
  const getFileAgentConsentChannel = 'rex:getFileAgentConsent'
  const setRepositoryAgentConsentChannel = 'rex:setRepositoryAgentConsent'
  let visit = 0
  let mcpVisit = 0
  let mcpDrafts: {
    scope: string; workspaceRevision: string; ids: Set<string>; revisions: Map<string, string>
  } | undefined
  let mcpInventoryRequest: { requestId: number; controller: AbortController } | undefined
  let mcpOperation: { requestId: number; cancel: () => void } | undefined
  let cancelDraftConfirmation: (() => void) | undefined
  let cancelDraftRequest: (() => void) | undefined
  let draftVisit: { requestId: string; retire: () => void } | undefined
  let workspaceRead: { id: string; retire: () => void } | undefined
  let workspaceBridge: Promise<Record<string, unknown>> | undefined
  let historyRead: { id: string; controller: AbortController } | undefined
  const permissionReads = new Map<string, { requestId: string; retire: () => void }>()
  let noteVisit: { requestId: string } | undefined
  let noteOperation: AbortController | undefined
  let monitorVisit: { requestId: string; retire: () => void } | undefined
  let confirming = false
  const endMcpVisit = (): void => {
    mcpVisit += 1
    mcpDrafts = undefined
    mcpInventoryRequest?.controller.abort()
    mcpInventoryRequest = undefined
    mcpOperation?.cancel()
  }
  const endFocusedReads = (): void => {
    workspaceRead?.retire()
    monitorVisit?.retire()
    cancelDraftRequest?.()
    historyRead?.controller.abort()
    for (const read of permissionReads.values()) read.retire()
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
    ipcMain.removeHandler(cancelListChannel)
    ipcMain.removeHandler(listRunChannel)
    ipcMain.removeHandler(cancelRunHistoryChannel)
    ipcMain.removeHandler(createWorkspaceChannel)
    ipcMain.removeHandler(createDraftChannel)
    ipcMain.removeHandler(cloneDraftChannel)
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
    ipcMain.removeHandler(setMotionChannel)
    ipcMain.removeHandler(archiveDraftChannel)
    ipcMain.removeHandler(inspectDraftChannel)
    ipcMain.removeHandler(addProcedureChannel)
    ipcMain.removeHandler(removeProcedureChannel)
    ipcMain.removeHandler(removeObsoleteProceduresChannel)
    ipcMain.removeHandler(clearDraftAutomationChannel)
    ipcMain.removeHandler(clearDraftPolicyChannel)
    ipcMain.removeHandler(setDraftAutomationChannel)
    ipcMain.removeHandler(removeCapabilityChannel)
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
    ipcMain.removeHandler(monitorInboxChannel)
    ipcMain.removeHandler(getNoteChannel)
    ipcMain.removeHandler(setNoteChannel)
    ipcMain.removeHandler(getMonitoringChannel)
    ipcMain.removeHandler(setMonitoringChannel)
    ipcMain.removeHandler(getCalendarConsentChannel)
    ipcMain.removeHandler(getCalendarAgentConsentChannel)
    ipcMain.removeHandler(getInboxAgentConsentChannel)
    ipcMain.removeHandler(getHomeLightAgentConsentChannel)
    ipcMain.removeHandler(listTimerAgentCandidatesChannel)
    ipcMain.removeHandler(getTimerAgentConsentChannel)
    ipcMain.removeHandler(getRepositoryAgentConsentChannel)
    ipcMain.removeHandler(setCalendarConsentChannel)
    ipcMain.removeHandler(setCalendarAgentConsentChannel)
    ipcMain.removeHandler(setInboxAgentConsentChannel)
    ipcMain.removeHandler(setHomeLightAgentConsentChannel)
    ipcMain.removeHandler(setTimerAgentConsentChannel)
    ipcMain.removeHandler(setFileAgentConsentChannel)
    ipcMain.removeHandler(getFileAgentConsentChannel)
    ipcMain.removeHandler(setRepositoryAgentConsentChannel)
  })

  ipcMain.handle(listChannel, async (event, id: unknown): Promise<AgentWorkspacesResult> => {
    const unavailable = { status: 'unavailable' } as const
    if (!currentSender(event) || !window.isFocused() ||
      typeof id !== 'string' || !REQUEST_ID.test(id) || workspaceRead?.id === id) return unavailable
    workspaceRead?.retire()
    let retired = false
    let cancelPipe: (() => void) | undefined
    const read = { id, retire: () => { retired = true; cancelPipe?.() } }
    workspaceRead = read
    const current = (): boolean => !retired && workspaceRead === read && currentSender(event) && window.isFocused()
    let pending: typeof workspaceBridge
    try {
      // Let the retired reader exit before starting another process.
      if (workspaceBridge) await workspaceBridge.catch(() => undefined)
      if (!current()) return unavailable
      workspaceBridge = pending = requestVisitBridge('--list-settings-workspaces', {
        action: 'list_settings_workspaces'
      }, current, cancel => { cancelPipe = cancel }, WORKSPACE_INVENTORY_MAX_BYTES)
      const result = await pending
      return current() ? projectWorkspaces(parseWorkspaces(result)) : unavailable
    } catch {
      return unavailable
    } finally {
      if (workspaceRead === read) workspaceRead = undefined
      if (pending && workspaceBridge === pending) workspaceBridge = undefined
    }
  })
  ipcMain.handle(cancelListChannel, (event, id: unknown) => {
    if (currentSender(event) && workspaceRead?.id === id) workspaceRead?.retire()
  })
  ipcMain.handle(listRunChannel, async (event, id: unknown, agent: unknown, scope: unknown): Promise<AgentRunHistoryResult> => {
    const unavailable = { status: 'unavailable' } as const
    if (!currentSender(event) || !window.isFocused() || confirming || historyRead ||
      typeof id !== 'string' || !REQUEST_ID.test(id) ||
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
  async function readPermissionVisit<Result>(event: IpcMainInvokeEvent, requestId: unknown,
    flag: string, action: string, project: (result: Record<string, unknown>) => Result
  ): Promise<Result | { status: 'unavailable' }> {
    const unavailable = { status: 'unavailable' } as const
    if (!currentSender(event) || !window.isFocused() || confirming ||
      typeof requestId !== 'string' || !REQUEST_ID.test(requestId)) return unavailable
    permissionReads.get(action)?.retire()
    const origin = visit
    let retired = false
    let closeInput: (() => void) | undefined
    const read = { requestId, retire: (): void => { retired = true; closeInput?.() } }
    permissionReads.set(action, read)
    const current = (): boolean => !retired && origin === visit && currentSender(event) && window.isFocused()
    try {
      const result = await requestVisitBridge(flag, { action }, current, cancel => { closeInput = cancel })
      return current() ? project(result) : unavailable
    } catch {
      return unavailable
    } finally {
      if (permissionReads.get(action) === read) permissionReads.delete(action)
    }
  }
  ipcMain.handle(getCalendarConsentChannel, (event, requestId: unknown): Promise<CalendarConsentResult> =>
    readPermissionVisit(event, requestId, '--get-calendar-consent', 'get_calendar_consent', projectCalendarConsent)
  )
  ipcMain.handle(getCalendarAgentConsentChannel, (event, requestId: unknown): Promise<AgentConsentStatus> =>
    readPermissionVisit<AgentConsentStatus>(event, requestId, '--get-calendar-agent-consent', 'get_calendar_agent_consent',
      result => projectAgentConsent(result, 'calendar_agent_consent_ready'))
  )
  ipcMain.handle(getInboxAgentConsentChannel, (event, requestId: unknown): Promise<AgentConsentStatus> =>
    readPermissionVisit<AgentConsentStatus>(event, requestId, '--get-inbox-agent-consent', 'get_inbox_agent_consent',
      result => projectAgentConsent(result, 'inbox_agent_consent_ready'))
  )
  ipcMain.handle(getHomeLightAgentConsentChannel, (event, requestId: unknown): Promise<AgentConsentStatus> =>
    readPermissionVisit<AgentConsentStatus>(event, requestId, '--get-home-light-agent-consent', 'get_home_light_agent_consent',
      result => projectAgentConsent(result, 'home_light_agent_consent_ready', 'light'))
  )
  ipcMain.handle(listTimerAgentCandidatesChannel, (event, requestId: unknown): Promise<TimerAgentCandidates> =>
    readPermissionVisit(event, requestId, '--list-timer-agent-candidates', 'list_timer_agent_candidates',
      projectTimerCandidates)
  )
  ipcMain.handle(getTimerAgentConsentChannel, (event, requestId: unknown): Promise<AgentConsentStatus> =>
    readPermissionVisit(event, requestId, '--get-timer-agent-consent', 'get_timer_agent_consent',
      result => projectAgentConsent(result, 'timer_agent_consent_ready'))
  )
  ipcMain.handle(getRepositoryAgentConsentChannel, (event, requestId: unknown): Promise<AgentConsentStatus> =>
    readPermissionVisit<AgentConsentStatus>(event, requestId, '--get-repository-agent-consent', 'get_repository_agent_consent',
      result => projectAgentConsent(result, 'repository_agent_consent_ready', 'repository'))
  )
  function writeConfirmedDraft(flag: string, payload: Record<string, unknown>,
    current: () => boolean, maxBuffer?: number): Promise<Record<string, unknown>> {
    return requestVisitBridge(flag, payload, current, cancel => { cancelDraftConfirmation = cancel }, maxBuffer)
  }
  function requestVisitBridge(flag: string, payload: Record<string, unknown>, current: () => boolean,
    registerCancel: (cancel: () => void) => void, maxBuffer = 16 * 1024): Promise<Record<string, unknown>> {
    return new Promise((resolve) => {
      let cancelled = false
      const child = execFile(
        resolvePythonCommand(),
        [resolveBridgePath('rex_agent_workspaces_bridge.py'), flag],
        { ...bridgeSpawnOptions(), timeout: 7_000, maxBuffer, windowsHide: true },
        (error, stdout) => {
          if (cancelled || !current() || error) return resolve({})
          try { resolve(JSON.parse(stdout)) } catch { resolve({}) }
        }
      )
      const input = child.stdin
      if (!input) { child.kill(); resolve({}); return }
      registerCancel(() => {
        if (cancelled) return
        cancelled = true
        input.end()
      })
      input.on('error', () => { cancelled = true; child.kill() })
      input.write(JSON.stringify(privateSessionPayload(session, payload)) + '\n')
    })
  }
  ipcMain.handle(getFileAgentConsentChannel, (event, requestId: unknown): Promise<FileAgentConsentResult> =>
    readPermissionVisit<FileAgentConsentResult>(event, requestId, '--get-file-agent-consent', 'get_file_agent_consent',
      ({ status, expiresAt }) => status === 'file_agent_consent_ready' &&
        (expiresAt === null || (typeof expiresAt === 'string' && Number.isFinite(Date.parse(expiresAt))))
        ? { status: 'ready', expiresAt } : { status: 'unavailable' })
  )
  ipcMain.handle(setFileAgentConsentChannel, async (event, agent: unknown, scope: unknown, revision: unknown,
    requestId: unknown): Promise<FileAgentConsentResult> => {
    const unavailable = { status: 'unavailable' } as const
    const clearing = agent === null && scope === null && revision === null
    const selected = isScope(agent) && isScope(scope) && typeof revision === 'string' && isRevision(revision)
    if (platform() !== 'win32' || confirming || !currentSender(event) || !window.isFocused() ||
      (!clearing && !selected) ||
      typeof requestId !== 'string' || !REQUEST_ID.test(requestId)) return unavailable
    const origin = visit
    const visitId = randomUUID()
    const deadline = performance.now() + FILE_AGENT_REVIEW_MS
    const lifetime = new AbortController()
    let closeInput: (() => void) | undefined
    const retire = (): void => { lifetime.abort(); closeInput?.() }
    const current = (): boolean => !lifetime.signal.aborted && performance.now() < deadline &&
      origin === visit && currentSender(event) && window.isFocused()
    const timeout = setTimeout(retire, FILE_AGENT_REVIEW_MS)
    confirming = true
    draftVisit = { requestId, retire }
    cancelDraftRequest = retire
    try {
      if (clearing) {
        const { response } = await dialog.showMessageBox(window, {
          title: 'AskRex file monitoring', type: 'question', message: 'Clear your saved file permission?',
          buttons: ['Cancel', 'Clear permission'], cancelId: 0, defaultId: 0, noLink: true, signal: lifetime.signal
        })
        await new Promise<void>(resolve => setImmediate(resolve))
        if (response !== 1 || !current()) return { status: 'cancelled' }
        const removed = await requestVisitBridge('--clear-file-agent-consent', { action: 'clear_file_agent_consent' },
          current, cancel => { closeInput = cancel })
        if (!current()) return { status: 'cancelled' }
        return removed.status === 'file_agent_consent_cleared' ? { status: 'cleared' } : unavailable
      }
      if (!selected) return unavailable
      return await reviewFileAgentInDialogs(window, agent, scope, current, lifetime.signal, async (action, fields) => {
        if (!current()) return {}
        return requestVisitBridge('--' + action.replaceAll('_', '-'), {
          ...fields, action, agent_id: agent, workspace: scope, expected_revision: revision, visit_id: visitId
        }, current, cancel => { closeInput = cancel })
      })
    } catch {
      return current() ? unavailable : { status: 'cancelled' }
    } finally {
      clearTimeout(timeout)
      draftVisit = undefined
      cancelDraftRequest = undefined
      confirming = false
    }
  })
  async function confirmDraftEdit<Result extends { status: string }>(event: IpcMainInvokeEvent, requestId: string,
    options: Pick<MessageBoxOptions, 'title' | 'message' | 'detail' | 'signal'> & { confirmLabel: string },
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
        ...(options.signal ? { signal: options.signal } : {}),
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
    const origin = visit
    try {
      const preview = await runDraftVisit(event, requestId, '--review-calendar-consent', {
        action: 'review_calendar_consent'
      })
      if (preview.status === 'cancelled' || origin !== visit || !currentSender(event) || !window.isFocused()) {
        return { status: 'cancelled' }
      }
      const review = calendarConsentReview(preview, allowed)
      if (!review) return unavailable
      const prompt = calendarConsentPrompt(kind, allowed, review.sourceReview)
      return confirmDraftEdit<CalendarConsentResult>(event, requestId, prompt, async (current) =>
        projectCalendarConsent(await writeConfirmedDraft('--set-calendar-consent', {
          action: 'set_calendar_consent', kind, allowed, confirmed_binding: review.binding
        }, current)))
    } catch {
      return unavailable
    }
  })
  ipcMain.handle(setCalendarAgentConsentChannel, async (event, target: unknown, scope: unknown,
    requestId: unknown): Promise<AgentConsentResult> => {
    const unavailable = { status: 'unavailable' } as const
    const cancelled = { status: 'cancelled' } as const
    if (!currentSender(event) || !window.isFocused() || confirming || !isScope(requestId)) return unavailable
    if (target === null && scope === null) {
      return confirmDraftEdit<AgentConsentResult>(event, requestId, {
        title: 'AskRex calendar agent permission',
        message: 'Clear saved calendar agent permission?',
        detail: 'This clears agent consent for your profile. Your calendar read and Inbox permissions stay in place.',
        confirmLabel: 'Clear permission'
      }, async (current) => {
        const result = await writeConfirmedDraft('--clear-calendar-agent-consent', {
          action: 'clear_calendar_agent_consent'
        }, current)
        if (!current()) return cancelled
        return result.status === 'calendar_agent_consent_cleared' ? { status: 'cleared' } : unavailable
      })
    }
    if (!isScope(target) || !isScope(scope)) return unavailable
    const origin = visit
    const selection = { agent_id: target, workspace: scope, calendar_agent_mode: 'event_start' }
    const review = await runDraftVisit(event, requestId, '--review-calendar-agent', {
      action: 'review_calendar_agent', ...selection
    })
    if (review.status === 'cancelled' || origin !== visit || !currentSender(event) || !window.isFocused()) return cancelled
    const { digest, name, feedId, feedReference, sourceKind, source } = review
    if (review.status !== 'calendar_agent_review_ready' || review.calendarAgentMode !== 'event_start' ||
      typeof digest !== 'string' || !isRevision(digest) ||
      !isDraftName(name) || !isDraftText(feedId, 100) || typeof feedReference !== 'string' ||
      !isRevision(feedReference) || !isDraftText(source, 1000) ||
      (sourceKind !== 'local' && sourceKind !== 'https')) return unavailable
    return confirmDraftEdit<AgentConsentResult>(event, requestId, {
      title: 'AskRex calendar agent permission',
      message: 'Allow this calendar to start agent runs?',
      detail: `Agent: ${name} (${target})\nWorkspace: ${scope}\nCalendar feed: ${feedId}\n` +
        `${sourceKind === 'https' ? 'Feed server' : 'Local file'}: ${source}\n` +
        `Feed reference: ${feedReference.slice(0, 12)}\n\n` +
        'A one-time event with an explicit UTC start can trigger a read-only run within 10 minutes of its start. ' +
        'AskRex can start one run per poll for your profile. It passes no event details to the agent. ' +
        'This replaces your prior calendar agent permission and expires with your current calendar read permission.',
      confirmLabel: 'Allow calendar runs'
    }, async (current) => {
      const result = await writeConfirmedDraft('--save-calendar-agent-consent', {
        action: 'save_calendar_agent_consent', ...selection, confirmed_digest: digest
      }, current)
      if (!current()) return cancelled
      return result.status === 'calendar_agent_consent_saved' && typeof result.expiresAt === 'string' &&
        Number.isFinite(Date.parse(result.expiresAt)) ? { status: 'saved', expiresAt: result.expiresAt } : unavailable
    })
  })
  ipcMain.handle(setInboxAgentConsentChannel, async (event, target: unknown, scope: unknown,
    requestId: unknown): Promise<AgentConsentResult> => {
    const unavailable = { status: 'unavailable' } as const
    const cancelled = { status: 'cancelled' } as const
    if (!currentSender(event) || !window.isFocused() || confirming || !isScope(requestId)) return unavailable
    if (target === null && scope === null) {
      return confirmDraftEdit<AgentConsentResult>(event, requestId, {
        title: 'AskRex email Inbox permission',
        message: 'Clear saved Inbox agent permission?',
        detail: 'This clears permission for email Inbox additions to start a private agent run.',
        confirmLabel: 'Clear permission'
      }, async (current) => {
        const result = await writeConfirmedDraft('--clear-inbox-agent-consent', {
          action: 'clear_inbox_agent_consent'
        }, current)
        if (!current()) return cancelled
        return result.status === 'inbox_agent_consent_cleared' ? { status: 'cleared' } : unavailable
      })
    }
    if (!isScope(target) || !isScope(scope)) return unavailable
    const origin = visit
    const selection = { agent_id: target, workspace: scope }
    const review = await runDraftVisit(event, requestId, '--review-inbox-agent', {
      action: 'review_inbox_agent', ...selection
    })
    if (review.status === 'cancelled' || origin !== visit || !currentSender(event) || !window.isFocused()) return cancelled
    const { digest, name, accountId } = review
    if (review.status !== 'inbox_agent_review_ready' || typeof digest !== 'string' || !isRevision(digest) ||
      !isDraftName(name) || !isDraftText(accountId, 128)) return unavailable
    return confirmDraftEdit<AgentConsentResult>(event, requestId, {
      title: 'AskRex email Inbox permission',
      message: 'Save permission for this email Inbox and agent?',
      detail: [
        'Agent: ' + name + ' (' + target + ')',
        'Workspace: ' + scope,
        'Email account: ' + accountId,
        '',
        'Additions to this Inbox, including messages moved or copied there, can trigger a private read-only run when supported. ' +
          'The permission replaces your prior Inbox agent permission and expires in 24 hours. After AskRex takes an initial snapshot, new Inbox additions can start a private, read-only agent run.'
      ].join('\n'),
      confirmLabel: 'Save permission'
    }, async (current) => {
      const result = await writeConfirmedDraft('--save-inbox-agent-consent', {
        action: 'save_inbox_agent_consent', ...selection, confirmed_digest: digest
      }, current)
      if (!current()) return cancelled
      return result.status === 'inbox_agent_consent_saved' && typeof result.expiresAt === 'string' &&
        Number.isFinite(Date.parse(result.expiresAt)) ? { status: 'saved', expiresAt: result.expiresAt } : unavailable
    })
  })
  ipcMain.handle(setHomeLightAgentConsentChannel, async (event, target: unknown, scope: unknown, entityId: unknown,
    requestId: unknown): Promise<AgentConsentResult> => {
    const unavailable = { status: 'unavailable' } as const
    const cancelled = { status: 'cancelled' } as const
    if (!currentSender(event) || !window.isFocused() || confirming ||
      typeof requestId !== 'string' || !REQUEST_ID.test(requestId)) return unavailable
    if (target === null && scope === null && entityId === null) {
      return confirmDraftEdit<AgentConsentResult>(event, requestId, {
        title: 'AskRex Home Assistant light permission',
        message: 'Clear saved light agent permission?',
        confirmLabel: 'Clear permission'
      }, async current => {
        const result = await writeConfirmedDraft('--clear-home-light-agent-consent', {
          action: 'clear_home_light_agent_consent'
        }, current)
        if (!current()) return cancelled
        return result.status === 'home_light_agent_consent_cleared' ? { status: 'cleared' } : unavailable
      })
    }
    if (!isScope(target) || !isScope(scope) || !isHomeLightEntity(entityId)) return unavailable
    const origin = visit
    const selection = { agent_id: target, workspace: scope, entity_id: entityId }
    const review = await runDraftVisit(event, requestId, '--review-home-light-agent', {
      action: 'review_home_light_agent', ...selection
    })
    if (review.status === 'cancelled' || origin !== visit || !currentSender(event) || !window.isFocused()) return cancelled
    const { digest, name, server, connectionReference } = review
    if (review.status !== 'home_light_agent_review_ready' || typeof digest !== 'string' || !isRevision(digest) ||
      review.entityId !== entityId || !isDraftName(name) || !isHomeServer(server) ||
      typeof connectionReference !== 'string' || !/^[a-f0-9]{12}$/.test(connectionReference)) return unavailable
    return confirmDraftEdit<AgentConsentResult>(event, requestId, {
      title: 'AskRex Home Assistant light permission',
      message: 'Save read-only permission for this light and agent?',
      detail: [
        'Agent: ' + name + ' (' + target + ')',
        'Workspace: ' + scope,
        'Light: ' + entityId,
        'Configured server: ' + server,
        'Connection reference: ' + connectionReference,
        '',
        'A fresh on/off change can start a private, read-only run of this agent. ' +
          'Permission expires after 24 hours and replaces any prior light agent permission.'
      ].join('\n'),
      confirmLabel: 'Save permission'
    }, async current => {
      const result = await writeConfirmedDraft('--save-home-light-agent-consent', {
        action: 'save_home_light_agent_consent', ...selection, confirmed_digest: digest
      }, current)
      if (!current()) return cancelled
      return result.status === 'home_light_agent_consent_saved' && typeof result.expiresAt === 'string' &&
        Number.isFinite(Date.parse(result.expiresAt)) ? { status: 'saved', expiresAt: result.expiresAt } : unavailable
    })
  })
  ipcMain.handle(setTimerAgentConsentChannel, async (event, target: unknown, scope: unknown, timerId: unknown,
    requestId: unknown): Promise<AgentConsentResult> => {
    const unavailable = { status: 'unavailable' } as const
    const cancelled = { status: 'cancelled' } as const
    if (!currentSender(event) || !window.isFocused() || confirming ||
      typeof requestId !== 'string' || !REQUEST_ID.test(requestId)) return unavailable
    if (target === null && scope === null && timerId === null) {
      return confirmDraftEdit<AgentConsentResult>(event, requestId, {
        title: 'AskRex timer agent permission',
        message: 'Clear your saved timer agent permission?',
        confirmLabel: 'Clear permission'
      }, async current => {
        const result = await writeConfirmedDraft('--clear-timer-agent-consent', {
          action: 'clear_timer_agent_consent'
        }, current)
        if (!current()) return cancelled
        return result.status === 'timer_agent_consent_cleared' ? { status: 'cleared' } : unavailable
      })
    }
    if (!isScope(target) || !isScope(scope) || !isTimerId(timerId)) return unavailable
    const origin = visit
    const deadline = performance.now() + TIMER_REVIEW_MS
    const reviewExpiresAt = String(Date.now() + TIMER_REVIEW_MS)
    const selection = { agent_id: target, workspace: scope, timer_id: timerId }
    const review = await runDraftVisit(event, requestId, '--review-timer-agent', {
      action: 'review_timer_agent', ...selection
    })
    if (review.status === 'cancelled' || origin !== visit || !currentSender(event) || !window.isFocused() ||
      performance.now() >= deadline) return cancelled
    const { digest, name, timerName, deadlineAt } = review
    if (review.status !== 'timer_agent_review_ready' || typeof digest !== 'string' || !isRevision(digest) ||
      review.timerId !== timerId || !isDraftName(name) || (timerName !== null && !isDraftName(timerName)) ||
      typeof deadlineAt !== 'string' || !Number.isFinite(Date.parse(deadlineAt)) ||
      Date.parse(deadlineAt) <= Date.now()) return unavailable
    const dialogLifetime = new AbortController()
    const timeout = setTimeout(() => {
      dialogLifetime.abort()
      cancelDraftConfirmation?.()
    }, Math.min(deadline - performance.now(), Date.parse(deadlineAt) - Date.now()))
    try {
      return await confirmDraftEdit<AgentConsentResult>(event, requestId, {
        title: 'AskRex timer agent permission',
        message: 'Save permission for this timer and agent?',
        detail: [
          `Agent: ${name} (${target})`,
          `Workspace: ${scope}`,
          `Timer: ${timerName ?? 'Unnamed timer'} (${timerId})`,
          `Due: ${new Date(deadlineAt).toLocaleString()}`,
          '',
          'This saves permission for one private, read-only run and replaces your previous timer selection. ' +
            'Permission expires 10 minutes after the reviewed deadline.'
        ].join('\n'),
        confirmLabel: 'Save permission',
        signal: dialogLifetime.signal
      }, async current => {
        const reviewCurrent = (): boolean => current() && !dialogLifetime.signal.aborted &&
          performance.now() < deadline
        if (!reviewCurrent()) return cancelled
        const result = await writeConfirmedDraft('--save-timer-agent-consent', {
          action: 'save_timer_agent_consent', ...selection, confirmed_digest: digest, review_expires_at: reviewExpiresAt
        }, reviewCurrent)
        if (!reviewCurrent()) return cancelled
        return result.status === 'timer_agent_consent_saved' && typeof result.expiresAt === 'string' &&
          Number.isFinite(Date.parse(result.expiresAt)) ? { status: 'saved', expiresAt: result.expiresAt } : unavailable
      })
    } finally {
      clearTimeout(timeout)
    }
  })
  ipcMain.handle(setRepositoryAgentConsentChannel, async (event, input: unknown, requestId: unknown): Promise<AgentConsentResult> => {
    const unavailable = { status: 'unavailable' } as const
    const cancelled = { status: 'cancelled' } as const
    if (!currentSender(event) || !window.isFocused() || confirming ||
      typeof requestId !== 'string' || !REQUEST_ID.test(requestId)) return unavailable
    if (input === null) {
      return confirmDraftEdit<AgentConsentResult>(event, requestId, {
        title: 'AskRex GitHub archive permission',
        message: 'Clear your saved GitHub archive permission?',
        confirmLabel: 'Clear permission'
      }, async current => {
        const result = await writeConfirmedDraft('--clear-repository-agent-consent', {
          action: 'clear_repository_agent_consent'
        }, current)
        if (!current()) return cancelled
        return result.status === 'repository_agent_consent_cleared' ? { status: 'cleared' } : unavailable
      })
    }
    if (!isRepositoryArchiveSelection(input)) return unavailable
    const origin = visit
    const deadline = performance.now() + REPOSITORY_REVIEW_MS
    const reviewExpiresAt = String(Date.now() + REPOSITORY_REVIEW_MS)
    const selection = {
      agent_id: input.agentId, workspace: input.scope, repository: input.repository.toLowerCase(),
      repository_id: input.repositoryId, app_id: input.appId, installation_id: input.installationId
    }
    const review = await runDraftVisit(event, requestId, '--review-repository-agent', {
      action: 'review_repository_agent', ...selection
    })
    if (review.status === 'cancelled' || origin !== visit || !currentSender(event) || !window.isFocused() ||
      performance.now() >= deadline) return cancelled
    const { digest, name, repository } = review
    if (review.status !== 'repository_agent_review_ready' || typeof digest !== 'string' || !isRevision(digest) ||
      !isDraftName(name) || repository !== selection.repository) return unavailable
    return confirmDraftEdit<AgentConsentResult>(event, requestId, {
      title: 'AskRex GitHub archive permission',
      message: 'Allow read-only archive checks for this repository?',
      detail: [
        `Agent: ${name} (${selection.agent_id})`,
        `Workspace: ${selection.workspace}`,
        `Repository: ${repository} (${selection.repository_id})`,
        `GitHub App: ${selection.app_id}, installation: ${selection.installation_id}`,
        '',
        'AskRex will request a metadata-only token for this repository. Permission expires with the token within one hour. ' +
        'A fresh archive status change can start a private, read-only run of this agent. ' +
        'This replaces your prior GitHub archive permission.'
      ].join('\n'),
      confirmLabel: 'Allow archive checks'
    }, async current => {
      const remaining = deadline - performance.now()
      if (remaining <= 0 || !current()) return cancelled
      const timer = setTimeout(() => cancelDraftConfirmation?.(), remaining)
      const reviewCurrent = (): boolean => current() && performance.now() < deadline
      try {
        const result = await writeConfirmedDraft('--save-repository-agent-consent', {
          action: 'save_repository_agent_consent', ...selection, confirmed_digest: digest, review_expires_at: reviewExpiresAt
        }, reviewCurrent)
        if (!reviewCurrent()) return cancelled
        return result.status === 'repository_agent_consent_saved' && typeof result.expiresAt === 'string' &&
          Number.isFinite(Date.parse(result.expiresAt)) ? { status: 'saved', expiresAt: result.expiresAt } : unavailable
      } finally {
        clearTimeout(timer)
      }
    })
  })
  ipcMain.handle(createWorkspaceChannel, async (event, requestId: unknown): Promise<AgentWorkspaceCreateResult> => {
    if (!currentSender(event) || !window.isFocused() || confirming || !isScope(requestId)) {
      return { status: 'unavailable' }
    }
    const preview = await readCreationWorkspaces(event, requestId)
    if (preview.status !== 'ready') return { status: preview.status }
    if (preview.workspaces.length) return { status: 'conflict' }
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
    const review = await readEditableDraft(event, agentId, scope, revision, requestId)
    if (review.status !== 'ready') return review
    const { draft: previous } = review
    if (edit.kind === 'rename' && previous.name === edit.name) return { status: 'ready', draft: previous }
    const target = {
      agent_id: agentId, workspace: scope, expected_revision: revision,
      workspace_grant_revision: review.workspaceGrantRevision
    }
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
    const preview = await readCreationWorkspaces(event, requestId, scope)
    if (preview.status !== 'ready') return { status: preview.status }
    const { workspaceGrantRevision } = preview
    if (!isWorkspaceGrantRevision(workspaceGrantRevision) ||
      !preview.workspaces.some(workspace => workspace.scope === scope && workspace.allowed)) {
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
        action: 'create_agent_draft', workspace: scope, workspace_grant_revision: workspaceGrantRevision,
        agent_id: agentId, name, purpose, instructions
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
  ipcMain.handle(cloneDraftChannel, async (event, agentId: unknown, scope: unknown, revision: unknown,
    requestId: unknown, name: unknown): Promise<AgentDraftEditResult> => {
    if (!currentSender(event) || !window.isFocused() || confirming || !isScope(agentId) ||
      !isScope(scope) || typeof revision !== 'string' || !isRevision(revision) ||
      !isScope(requestId) || !isDraftName(name)) return { status: 'unavailable' }
    const review = await readEditableDraft(event, agentId, scope, revision, requestId)
    if (review.status !== 'ready') return review
    const { draft: source } = review
    const cloneId = `agent_${randomUUID().replaceAll('-', '')}`
    return confirmDraftEdit<AgentDraftEditResult>(event, requestId, {
      message: 'Duplicate this agent draft?',
      detail: `Copy of: ${source.name}\nWorkspace: ${scope}\nNew name: ${name}\n\n` +
        'The purpose, instructions and limits are copied into a new draft. Its model, tools and ' +
        'memory choices are not copied and need your choice and separate approval.',
      confirmLabel: 'Duplicate'
    }, async (current) => {
      const result = await writeConfirmedDraft('--clone-agent-draft', {
        action: 'clone_agent_draft', workspace: scope, agent_id: agentId, expected_revision: revision,
        new_agent_id: cloneId, name, workspace_grant_revision: review.workspaceGrantRevision
      }, current)
      if (result.status === 'draft_conflict') return { status: 'conflict' }
      const draft = result.draft as Record<string, unknown> | undefined
      if (result.status === 'draft_ready' && draft?.agentId === cloneId && draft.scope === scope &&
        draft.name === name && typeof draft.revision === 'string' && isRevision(draft.revision)) {
        return { status: 'ready', draft: { agentId: cloneId, scope, name, revision: draft.revision } }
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
    flag: string, payload: Record<string, unknown>, maxBuffer?: number): Promise<Record<string, unknown>> {
    if (!currentSender(event) || !window.isFocused() || confirming) return { status: 'unavailable' }
    let retired = false
    const current = (): boolean => !retired && currentSender(event) && window.isFocused()
    const retire = (): void => { retired = true; cancelDraftConfirmation?.() }
    confirming = true
    cancelDraftRequest = retire
    draftVisit = { requestId, retire }
    try {
      const result = await writeConfirmedDraft(flag, payload, current, maxBuffer)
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
  async function readCreationWorkspaces(event: IpcMainInvokeEvent, requestId: string, scope?: string): Promise<
    { status: 'ready'; workspaces: WorkspacePreview['workspaces']; workspaceGrantRevision?: string } |
    { status: 'cancelled' | 'unavailable' }
  > {
    const result = await runDraftVisit(event, requestId, '--list-settings-workspaces', {
      action: 'list_settings_workspaces', ...(scope === undefined ? {} : { workspace: scope })
    }, WORKSPACE_INVENTORY_MAX_BYTES)
    if (result.status === 'cancelled') return { status: 'cancelled' }
    const preview = parseWorkspaces(result)
    return preview?.definitionsAvailable
      ? { status: 'ready', workspaces: preview.workspaces,
        workspaceGrantRevision: isWorkspaceGrantRevision(result.workspaceGrantRevision)
          ? result.workspaceGrantRevision : undefined }
      : { status: 'unavailable' }
  }
  async function readEditableDraft(event: IpcMainInvokeEvent, agentId: string, scope: string,
    revision: string, requestId: string): Promise<
    (Extract<AgentDraftEditResult, { status: 'ready' }> & { workspaceGrantRevision: string }) |
    Exclude<AgentDraftEditResult, { status: 'ready' }>
  > {
    const { status, draft, lifecycle, workspaceGrantRevision } = await runDraftVisit(event, requestId, '--get-agent-revision', {
      action: 'get_agent_revision', agent_id: agentId, workspace: scope, expected_revision: revision
    })
    if (status === 'cancelled') return { status: 'cancelled' }
    if (status === 'draft_conflict') return { status: 'conflict' }
    const target = draft as Record<string, unknown> | undefined
    if (status !== 'agent_revision_ready' || target?.agentId !== agentId || target.scope !== scope ||
      target.revision !== revision || !isDraftName(target.name) ||
      !AGENT_STATES.some(state => state === lifecycle)) return { status: 'unavailable' }
    if (lifecycle !== 'draft') return { status: 'conflict' }
    if (!isWorkspaceGrantRevision(workspaceGrantRevision)) {
      return { status: 'unavailable' }
    }
    return { status: 'ready', draft: { agentId, scope, revision, name: target.name }, workspaceGrantRevision }
  }
  async function readDraftText(event: IpcMainInvokeEvent, agentId: unknown, scope: unknown,
    revision: unknown, requestId: unknown): Promise<
    (Extract<AgentDraftTextResult, { status: 'ready' }> & { draft: AgentDraftSummary; workspaceGrantRevision: string }) |
    Exclude<AgentDraftTextResult, { status: 'ready' }> | { status: 'cancelled' }
  > {
    if (!isScope(agentId) || !isScope(scope) || typeof revision !== 'string' || !isRevision(revision) ||
      !isScope(requestId)) return { status: 'unavailable' }
    const result = await runDraftVisit(event, requestId, '--get-agent-draft-text', {
      action: 'get_agent_draft_text', agent_id: agentId, workspace: scope, expected_revision: revision
    })
    const draft = result.draft as Record<string, unknown> | undefined
    const { purpose, instructions, wallSeconds, toolCalls = null, inputTokens = null, outputTokens = null,
      readRetries = null, privateMemory, clockAllowed, motionAllowed, manualTrigger, inboxNotice,
      workspaceGrantRevision } = result
    if (result.status === 'cancelled') return { status: 'cancelled' }
    if (result.status === 'draft_conflict') return { status: 'conflict' }
    if (result.status === 'draft_text_ready' && draft?.agentId === agentId && draft.scope === scope &&
      draft.revision === revision && isDraftName(draft.name) && isWorkspaceGrantRevision(workspaceGrantRevision) &&
      (purpose === null || isDraftText(purpose, 160)) && (instructions === null || isDraftText(instructions, 600)) &&
      (wallSeconds === null || isLimit(wallSeconds, 0, 300)) &&
      (toolCalls === null || isLimit(toolCalls, 0, 64)) &&
      (inputTokens === null || isLimit(inputTokens, 0, 32768)) &&
      (outputTokens === null || isLimit(outputTokens, 0, 4096)) &&
      (readRetries === null || isLimit(readRetries, 0, 1)) &&
      (privateMemory === undefined || privateMemory === null || typeof privateMemory === 'boolean') &&
      (clockAllowed === undefined || clockAllowed === null || typeof clockAllowed === 'boolean') &&
      (motionAllowed === undefined || motionAllowed === null || typeof motionAllowed === 'boolean') &&
      (manualTrigger === undefined || manualTrigger === null || typeof manualTrigger === 'boolean') &&
      (inboxNotice === undefined || inboxNotice === null || typeof inboxNotice === 'boolean')) {
      return { status: 'ready', purpose, instructions, wallSeconds, toolCalls, inputTokens, outputTokens, readRetries,
        ...(privateMemory === undefined ? {} : { privateMemory }),
        ...(clockAllowed === undefined ? {} : { clockAllowed }),
        ...(motionAllowed === undefined ? {} : { motionAllowed }),
        ...(manualTrigger === undefined ? {} : { manualTrigger }),
        ...(inboxNotice === undefined ? {} : { inboxNotice }),
        draft: { agentId, scope, revision, name: draft.name }, workspaceGrantRevision }
    }
    return { status: 'unavailable' }
  }
  ipcMain.handle(getDraftTextChannel, async (event, agentId: unknown, scope: unknown,
    revision: unknown, requestId: unknown): Promise<AgentDraftTextResult> => {
    const result = await readDraftText(event, agentId, scope, revision, requestId)
    if (result.status === 'cancelled') return { status: 'unavailable' }
    if (result.status !== 'ready') return { status: result.status }
    const { purpose, instructions, wallSeconds, toolCalls, inputTokens, outputTokens, readRetries,
      privateMemory, clockAllowed, motionAllowed, manualTrigger, inboxNotice } = result
    return { status: 'ready', purpose, instructions, wallSeconds, toolCalls, inputTokens, outputTokens, readRetries,
      ...(privateMemory === undefined ? {} : { privateMemory }),
      ...(clockAllowed === undefined ? {} : { clockAllowed }),
      ...(motionAllowed === undefined ? {} : { motionAllowed }),
      ...(manualTrigger === undefined ? {} : { manualTrigger }),
      ...(inboxNotice === undefined ? {} : { inboxNotice }) }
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
        expected_revision: draft.revision, workspace_grant_revision: previous.workspaceGrantRevision, field, text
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
        expected_revision: draft.revision, workspace_grant_revision: previous.workspaceGrantRevision, allowed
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
  function registerDraftCapability(channel: string, kind: 'clock' | 'motion', name: string, explanation: string) {
    const field = `${kind}Allowed` as const
    ipcMain.handle(channel, async (event, agentId: unknown, scope: unknown, revision: unknown,
      requestId: unknown, allowed: unknown): Promise<AgentDraftEditResult> => {
      if (!isScope(requestId) || typeof allowed !== 'boolean') return { status: 'unavailable' }
      const previous = await readDraftText(event, agentId, scope, revision, requestId)
      if (previous.status !== 'ready') return { status: previous.status }
      if (typeof previous[field] !== 'boolean') return { status: 'unavailable' }
      const { draft } = previous
      if (previous[field] === allowed) return { status: 'ready', draft }
      return confirmDraftEdit(event, requestId, {
        message: allowed ? `Allow ${name} in this agent draft?` : `Remove ${name} from this agent draft?`,
        detail: `Agent: ${draft.name} (${draft.agentId})\nWorkspace: ${draft.scope}\n\n` +
          `${explanation} Approval and activation are separate steps.`,
        confirmLabel: allowed ? 'Allow in draft' : 'Remove from draft'
      }, async (current) => {
        const result = await writeConfirmedDraft(`--set-agent-draft-${kind}`, {
          action: `set_agent_draft_${kind}`, agent_id: draft.agentId, workspace: draft.scope,
          expected_revision: draft.revision, workspace_grant_revision: previous.workspaceGrantRevision, allowed
        }, current)
        if (!current()) return { status: 'cancelled' }
        if (result.status === 'draft_conflict') return { status: 'conflict' }
        const saved = result.draft as Record<string, unknown> | undefined
        if (result.status === `draft_${kind}_saved` && result[field] === allowed &&
          saved?.agentId === draft.agentId && saved.scope === draft.scope && saved.name === draft.name &&
          typeof saved.revision === 'string' && isRevision(saved.revision) && saved.revision !== draft.revision) {
          return { status: 'ready', draft: { ...draft, revision: saved.revision } }
        }
        return { status: 'unavailable' }
      })
    })
  }
  registerDraftCapability(setClockChannel, 'clock', 'the local clock', 'Tool: Read the current date and time (time_now).')
  registerDraftCapability(setMotionChannel, 'motion', 'paired iPhone motion requests',
    'Ask one paired iPhone for one gyroscope sample. Every request requires a desktop review and separate iPhone consent.')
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
          expected_revision: draft.revision, workspace_grant_revision: previous.workspaceGrantRevision,
          ...tokenField, [limit.argument]: value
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
    const { status, provider, model, digest, workspaceGrantRevision } = result
    if (status === 'cancelled') return { status: 'cancelled' }
    if (status === 'draft_model_unavailable') return { status: 'model_unavailable' }
    if (status === 'draft_conflict') return { status: 'conflict' }
    const draft = result.draft as Record<string, unknown> | undefined
    if (status !== 'draft_model_ready' || draft?.agentId !== agentId || draft.scope !== scope ||
      draft.revision !== revision || !isDraftName(draft.name) || !isDraftText(provider, 48) || !isDraftText(model, 300) ||
      typeof digest !== 'string' || !isRevision(digest) || !isWorkspaceGrantRevision(workspaceGrantRevision)) {
      return { status: 'unavailable' }
    }
    const name = draft.name
    return confirmDraftEdit<AgentDraftEditResult>(event, requestId, {
      message: 'Use this local model for the agent draft?',
      detail: `Agent: ${name}\nWorkspace: ${scope}\nProvider: ${provider}\nModel: ${model}\n\n` +
        'This updates the draft. Validation, approval, and activation are separate steps.',
      confirmLabel: 'Save local model'
    }, async (current) => {
      const saved = await writeConfirmedDraft('--set-agent-draft-model', {
        action: 'set_agent_draft_model', agent_id: agentId, workspace: scope,
        expected_revision: revision, workspace_grant_revision: workspaceGrantRevision, confirmed_model: digest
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
    const { status, draft, storedAutomation } = await runDraftVisit(event, requestId, '--validate-agent', {
      action: 'validate_agent_draft', agent_id: agentId, workspace: scope, expected_revision: revision
    })
    if (status === 'draft_conflict') return { status: 'conflict' }
    if (status === 'draft_validation_blocked') return { status: 'blocked' }
    const saved = draft as Record<string, unknown> | undefined
    if (status === 'draft_validated' && saved?.agentId === agentId && saved.scope === scope &&
      isDraftName(saved.name) && typeof saved.revision === 'string' &&
      isRevision(saved.revision) && saved.revision !== revision) {
      return { status: 'validated', ...(isStoredAutomation(storedAutomation) && { storedAutomation }) }
    }
    return { status: 'unavailable' }
  })
  const confirmAgentChange = async (event: IpcMainInvokeEvent, agentId: unknown, scope: unknown,
    revision: unknown, requestId: unknown, operation: AgentConfirmation): Promise<AgentDraftConfirmationResult> => {
    const unavailable = { status: 'unavailable' } as const
    if (!currentSender(event) || !window.isFocused()) return unavailable
    const target = agentChangeTarget(agentId, scope, revision)
    if (!target || !isScope(requestId) || confirming) return unavailable
    const origin = visit
    let retired = false
    const current = (): boolean => !retired && origin === visit && currentSender(event) && window.isFocused()
    const confirmation = AGENT_CONFIRMATION[operation]
    confirming = true
    draftVisit = { requestId, retire: () => { retired = true; cancelDraftConfirmation?.() } }
    try {
      const previewAction = confirmation.preview
      const preview = await requestVisitBridge('--' + previewAction.replaceAll('_', '-'),
        { action: previewAction, ...target }, current, cancel => {
          cancelDraftConfirmation = () => { retired = true; cancel() }
        })
      cancelDraftConfirmation = undefined
      if (!current()) return { status: 'cancelled' }
      const lifecycle = preview.lifecycle
      const review = reviewAgentChange(operation, target, preview)
      if (review.status !== 'ready') return review
      const automationNotice = operation === 'activate' && isStoredAutomation(preview.storedAutomation)
        ? `\n\n${storedAutomationLabels[preview.storedAutomation]} stay inactive.`
        : ''
      const { response } = await dialog.showMessageBox(window, {
        title: 'AskRex agent lifecycle',
        type: 'question',
        message: confirmation.message,
        detail: `Agent: ${review.name} (${target.agent_id})\nWorkspace: ${target.workspace}\n\n${confirmation.detail}${automationNotice}`,
        buttons: ['Cancel', confirmation.label],
        cancelId: 0,
        defaultId: 0
      })
      await new Promise<void>(resolve => setImmediate(resolve))
      if (response !== 1 || !current()) return { status: 'cancelled' }
      const payload = { action: confirmation.action, ...target, ...review.fields }
      const reply = await writeConfirmedDraft(confirmation.flag, payload, current)
      return projectAgentChange(operation, target, review.name, lifecycle, reply)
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
    requestId: unknown, restriction: unknown) =>
    restriction === 'pause' || restriction === 'revoke' || restriction === 'private_memory'
      ? confirmAgentChange(event, agentId, scope, revision, requestId, restriction)
      : { status: 'unavailable' })
  ipcMain.handle(cancelDraftChannel, (event, requestId: unknown) => {
    if (!currentSender(event) || !isScope(requestId)) return
    if (draftVisit?.requestId === requestId) draftVisit.retire()
    if (monitorVisit?.requestId === requestId) monitorVisit.retire()
    for (const read of permissionReads.values()) if (read.requestId === requestId) read.retire()
    if (noteVisit?.requestId === requestId) {
      noteVisit = undefined
      noteOperation?.abort()
    }
  })
  async function readDraftReferences(event: IpcMainInvokeEvent, agentId: unknown, scope: unknown,
    revision: unknown, requestId: unknown): Promise<
    (Extract<AgentDraftReferenceReview, { status: 'ready' }> & {
      draft?: AgentDraftSummary; unknownAllowanceDigest?: string; obsoleteProcedureDigest?: string
      workspaceGrantRevision?: string
    }) |
    Exclude<AgentDraftReferenceReview, { status: 'ready' }> | { status: 'cancelled' }
  > {
    if (!isScope(agentId) || !isScope(scope) || typeof revision !== 'string' || !isRevision(revision) ||
      !isScope(requestId)) {
      return { status: 'unavailable' }
    }
    const { status, capabilities, skills, model, configuredModel, residentModel, runtimePolicy,
      approvalPolicyBlocked, delegationPolicyBlocked, storedAutomation, workspaceGrantRevision,
      draft: target, removableCapabilities, unknownAllowances, obsoleteProcedures, unsupportedPolicies } =
      await runDraftVisit(event, requestId, '--inspect-agent-draft-references', {
        action: 'inspect_agent_draft_references', agent_id: agentId, workspace: scope, expected_revision: revision
      })
    if (status === 'draft_conflict') return { status: 'conflict' }
    if (status === 'cancelled') return { status: 'cancelled' }
    if ([approvalPolicyBlocked, delegationPolicyBlocked].some(
      blocker => blocker !== undefined && (blocker !== true || runtimePolicy !== 'blocked')
    )) {
      return { status: 'unavailable' }
    }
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
      const result = { status: 'ready', capabilities, skills, model, configuredModel, residentModel, runtimePolicy,
        ...(approvalPolicyBlocked === true && { approvalPolicyBlocked: true as const }),
        ...(delegationPolicyBlocked === true && { delegationPolicyBlocked: true as const }),
        ...(isStoredAutomation(storedAutomation) && { storedAutomation }) } as const
      const hasCapabilityRemoval = removableCapabilities !== undefined || unknownAllowances !== undefined
      const hasRemovals = hasCapabilityRemoval || obsoleteProcedures !== undefined || unsupportedPolicies !== undefined
      if (!hasRemovals && target === undefined) return result
      const draft = target as Record<string, unknown> | null | undefined
      if ((hasCapabilityRemoval && capabilities !== 'resolved' && capabilities !== 'unknown_capability') ||
        draft?.agentId !== agentId || draft.scope !== scope ||
        draft.revision !== revision || !isDraftName(draft.name) ||
        !hasRemovals) {
        return { status: 'unavailable' }
      }
      if (removableCapabilities !== undefined &&
        (!Array.isArray(removableCapabilities) || removableCapabilities.length < 1 || removableCapabilities.length > 32 ||
          !removableCapabilities.every(isScope) || new Set(removableCapabilities).size !== removableCapabilities.length)) {
        return { status: 'unavailable' }
      }
      if (unsupportedPolicies !== undefined && (runtimePolicy !== 'blocked' ||
        !Array.isArray(unsupportedPolicies) || unsupportedPolicies.length < 1 ||
        unsupportedPolicies.length > Object.keys(unsupportedAgentDraftPolicyLabels).length ||
        !unsupportedPolicies.every(isUnsupportedDraftPolicy) ||
        (unsupportedPolicies.includes('delegation') && delegationPolicyBlocked !== true) ||
        new Set(unsupportedPolicies).size !== unsupportedPolicies.length)) {
        return { status: 'unavailable' }
      }
      const review = { ...result, removableCapabilities, draft: { agentId, scope, revision, name: draft.name } }
      const unknown = referenceGroup(unknownAllowances)
      const obsolete = referenceGroup(obsoleteProcedures)
      if ((unknownAllowances !== undefined && (!unknown || capabilities !== 'unknown_capability')) ||
        (obsoleteProcedures !== undefined && (!obsolete || (skills !== 'invalid_reference' && skills !== 'unavailable')))) {
        return { status: 'unavailable' }
      }
      return {
        ...review,
        ...(isWorkspaceGrantRevision(workspaceGrantRevision) && { workspaceGrantRevision }),
        ...(unsupportedPolicies !== undefined && { unsupportedPolicies }),
        ...(unknown && { unknownAllowanceCount: unknown.count, unknownAllowanceDigest: unknown.digest }),
        ...(obsolete && { obsoleteProcedureCount: obsolete.count, obsoleteProcedureDigest: obsolete.digest })
      }
    }
    return { status: 'unavailable' }
  }
  ipcMain.handle(inspectDraftChannel, async (event, agentId: unknown, scope: unknown,
    revision: unknown, requestId: unknown): Promise<AgentDraftReferenceReview> => {
    const result = await readDraftReferences(event, agentId, scope, revision, requestId)
    if (result.status === 'cancelled') return { status: 'unavailable' }
    if (result.status !== 'ready') return result
    const { capabilities, skills, model, configuredModel, residentModel, runtimePolicy,
      approvalPolicyBlocked, delegationPolicyBlocked, storedAutomation,
      removableCapabilities, unknownAllowanceCount, obsoleteProcedureCount, unsupportedPolicies } = result
    return { status: 'ready', capabilities, skills, model, configuredModel, residentModel, runtimePolicy,
      ...(approvalPolicyBlocked === true && { approvalPolicyBlocked }),
      ...(delegationPolicyBlocked === true && { delegationPolicyBlocked }),
      ...(storedAutomation === undefined ? {} : { storedAutomation }),
      ...(unsupportedPolicies === undefined ? {} : { unsupportedPolicies }),
      ...(removableCapabilities === undefined ? {} : { removableCapabilities }),
      ...(unknownAllowanceCount === undefined ? {} : { unknownAllowanceCount }),
      ...(obsoleteProcedureCount === undefined ? {} : { obsoleteProcedureCount }) }
  })
  ipcMain.handle(clearDraftPolicyChannel, async (event, agentId: unknown, scope: unknown,
    revision: unknown, requestId: unknown, policy: unknown): Promise<AgentDraftEditResult> => {
    if (!isScope(requestId) || !isUnsupportedDraftPolicy(policy)) return { status: 'unavailable' }
    const origin = visit
    const previous = await readDraftReferences(event, agentId, scope, revision, requestId)
    if (previous.status !== 'ready') return { status: previous.status }
    const { draft, unsupportedPolicies, workspaceGrantRevision } = previous
    if (!draft || !workspaceGrantRevision || !unsupportedPolicies?.includes(policy)) return { status: 'unavailable' }
    if (origin !== visit || !currentSender(event) || !window.isFocused()) return { status: 'cancelled' }
    const policyEffect: Partial<Record<AgentDraftUnsupportedPolicy, string>> = {
      privateMemory: 'Private memory access will be off. Saved notes will be kept. ',
      delegation: 'This draft will have no delegation targets. '
    }
    return confirmDraftEdit(event, requestId, {
      message: `Remove ${unsupportedAgentDraftPolicyLabels[policy]} from this agent draft?`,
      detail: `Agent: ${draft.name} (${draft.agentId})\nWorkspace: ${draft.scope}\n\n` +
        (policyEffect[policy] ?? '') +
        'Other settings are kept. Validating and approving the edited draft remain separate steps.',
      confirmLabel: 'Remove from draft'
    }, async (current) => {
      const result = await writeConfirmedDraft('--clear-agent-draft-policy', {
        action: 'clear_agent_draft_policy', agent_id: draft.agentId, workspace: draft.scope,
        expected_revision: draft.revision, workspace_grant_revision: workspaceGrantRevision, policy
      }, current)
      if (!current()) return { status: 'cancelled' }
      if (result.status === 'draft_conflict') return { status: 'conflict' }
      const saved = result.draft as Record<string, unknown> | null | undefined
      if (result.status === 'draft_policy_cleared' && result.policy === policy &&
        saved?.agentId === draft.agentId && saved.scope === draft.scope && saved.name === draft.name &&
        typeof saved.revision === 'string' && isRevision(saved.revision) && saved.revision !== draft.revision) {
        return { status: 'ready', draft: { ...draft, revision: saved.revision } }
      }
      return { status: 'unavailable' }
    })
  })
  ipcMain.handle(clearDraftAutomationChannel, async (event, agentId: unknown, scope: unknown,
    revision: unknown, requestId: unknown): Promise<AgentDraftEditResult> => {
    if (!currentSender(event) || !window.isFocused() ||
      !isScope(agentId) || !isScope(scope) || typeof revision !== 'string' || !isRevision(revision) ||
      !isScope(requestId)) return { status: 'unavailable' }
    const origin = visit
    const target = { agent_id: agentId, workspace: scope, expected_revision: revision }
    const { status, draft: previous, storedAutomation, workspaceGrantRevision } = await runDraftVisit(
      event, requestId, '--review-agent-draft-automation', { action: 'review_agent_draft_automation', ...target }
    )
    if (status === 'cancelled' || origin !== visit || !currentSender(event) || !window.isFocused()) {
      return { status: 'cancelled' }
    }
    if (status === 'draft_conflict') return { status: 'conflict' }
    const draft = previous as Record<string, unknown> | undefined
    if (status !== 'draft_automation_ready' || draft?.agentId !== agentId || draft.scope !== scope ||
      draft.revision !== revision || !isDraftName(draft.name) || !isStoredAutomation(storedAutomation) ||
      !isWorkspaceGrantRevision(workspaceGrantRevision)) {
      return { status: 'unavailable' }
    }
    const name = draft.name
    return confirmDraftEdit(event, requestId, {
      message: 'Remove saved automation settings from this draft?',
      detail: `Agent: ${name} (${agentId})\nWorkspace: ${scope}\n\n` +
        `${storedAutomationLabels[storedAutomation]} will be removed from this draft. ` +
        'Live schedules, calendar approvals and Inbox permissions are managed separately in Context & Privacy.',
      confirmLabel: 'Remove from draft'
    }, async (current) => {
      const result = await writeConfirmedDraft('--clear-agent-draft-automation', {
        action: 'clear_agent_draft_automation', ...target, workspace_grant_revision: workspaceGrantRevision
      }, current)
      if (!current()) return { status: 'cancelled' }
      if (result.status === 'draft_conflict') return { status: 'conflict' }
      const saved = result.draft as Record<string, unknown> | undefined
      if (result.status === 'draft_automation_cleared' && saved?.agentId === agentId && saved.scope === scope &&
        saved.name === name && typeof saved.revision === 'string' && isRevision(saved.revision) &&
        saved.revision !== revision) {
        return { status: 'ready', draft: { agentId, scope, name, revision: saved.revision } }
      }
      return { status: 'unavailable' }
    })
  })
  ipcMain.handle(setDraftAutomationChannel, async (event, agentId: unknown, scope: unknown,
    revision: unknown, requestId: unknown, field: unknown, selected: unknown): Promise<AgentDraftEditResult> => {
    if (!isScope(requestId) || (field !== 'manualTrigger' && field !== 'inboxNotice') ||
      typeof selected !== 'boolean') return { status: 'unavailable' }
    const origin = visit
    const previous = await readDraftText(event, agentId, scope, revision, requestId)
    if (previous.status !== 'ready') return { status: previous.status }
    if (origin !== visit || !currentSender(event) || !window.isFocused()) return { status: 'cancelled' }
    const oldSetting = previous[field]
    if (oldSetting === undefined || oldSetting === selected || (oldSetting === null && selected)) {
      return { status: 'unavailable' }
    }
    const { draft } = previous
    const { name, group } = draftAutomationFields[field]
    const setting = oldSetting === null ? `the existing ${group}` : `the ${name}`
    return confirmDraftEdit(event, requestId, {
      message: selected ? `Save ${setting} in this agent draft?` : `Remove ${setting} from this agent draft?`,
      detail: `Agent: ${draft.name} (${draft.agentId})\nWorkspace: ${draft.scope}\n\n` +
        'This changes only the draft. It does not start an agent, create a schedule, or send notifications.',
      confirmLabel: selected ? 'Save in draft' : 'Remove from draft'
    }, async (current) => {
      const result = await writeConfirmedDraft('--set-agent-draft-automation', {
        action: 'set_agent_draft_automation', agent_id: draft.agentId, workspace: draft.scope,
        expected_revision: draft.revision, workspace_grant_revision: previous.workspaceGrantRevision, field, selected
      }, current)
      if (!current()) return { status: 'cancelled' }
      if (result.status === 'draft_conflict') return { status: 'conflict' }
      const saved = result.draft as Record<string, unknown> | undefined
      if (result.status === 'draft_automation_saved' && result[field] === selected &&
        saved?.agentId === draft.agentId && saved.scope === draft.scope && saved.name === draft.name &&
        typeof saved.revision === 'string' && isRevision(saved.revision) && saved.revision !== draft.revision) {
        return { status: 'ready', draft: { ...draft, revision: saved.revision } }
      }
      return { status: 'unavailable' }
    })
  })
  ipcMain.handle(removeObsoleteProceduresChannel, async (event, agentId: unknown, scope: unknown,
    revision: unknown, requestId: unknown): Promise<AgentDraftEditResult> => {
    if (!isScope(requestId)) return { status: 'unavailable' }
    const origin = visit
    const previous = await readDraftReferences(event, agentId, scope, revision, requestId)
    if (previous.status !== 'ready') return { status: previous.status }
    const { draft, obsoleteProcedureCount, obsoleteProcedureDigest, workspaceGrantRevision } = previous
    if (!draft || !workspaceGrantRevision || !obsoleteProcedureDigest) return { status: 'unavailable' }
    if (origin !== visit || !currentSender(event) || !window.isFocused()) return { status: 'cancelled' }
    return confirmDraftEdit(event, requestId, {
      message: 'Remove obsolete procedure references from the agent draft?',
      detail: `Agent: ${draft.name} (${draft.agentId})\nWorkspace: ${draft.scope}\n\n` +
        `Remove the reviewed invalid or missing procedure references (${obsoleteProcedureCount}).`,
      confirmLabel: 'Remove from draft'
    }, async (current) => {
      const result = await writeConfirmedDraft('--remove-obsolete-agent-draft-procedures', {
        action: 'remove_obsolete_agent_draft_procedures', agent_id: draft.agentId, workspace: draft.scope,
        expected_revision: draft.revision, workspace_grant_revision: workspaceGrantRevision,
        reviewed_procedures: obsoleteProcedureDigest
      }, current)
      if (!current()) return { status: 'cancelled' }
      if (result.status === 'draft_conflict' || result.status === 'draft_validation_blocked') return { status: 'conflict' }
      const saved = result.draft as Record<string, unknown> | null | undefined
      if (result.status === 'draft_obsolete_procedures_removed' && result.removedCount === obsoleteProcedureCount &&
        saved?.agentId === draft.agentId && saved.scope === draft.scope && saved.name === draft.name &&
        typeof saved.revision === 'string' && isRevision(saved.revision) && saved.revision !== draft.revision) {
        return { status: 'ready', draft: { ...draft, revision: saved.revision } }
      }
      return { status: 'unavailable' }
    })
  })
  async function reviewDraftProcedureEdit(removing: boolean, event: IpcMainInvokeEvent, agentId: unknown,
    scope: unknown, revision: unknown, requestId: unknown, name: unknown): Promise<AgentDraftEditResult> {
    if (!isScope(agentId) || !isScope(scope) || typeof revision !== 'string' || !isRevision(revision) ||
      !isScope(requestId) || !isDraftText(name, 160)) return { status: 'unavailable' }
    const origin = visit
    const target = { agent_id: agentId, workspace: scope, expected_revision: revision, procedure_name: name }
    const previewAction = removing ? 'get_agent_draft_procedure_removal' : 'get_agent_draft_procedure'
    const result = await runDraftVisit(event, requestId, '--' + previewAction.replaceAll('_', '-'), {
      ...target, action: previewAction
    })
    if (origin !== visit || !currentSender(event) || !window.isFocused() || result.status === 'cancelled') {
      return { status: 'cancelled' }
    }
    if (result.status === 'draft_conflict') return { status: 'conflict' }
    if (result.status === 'draft_procedure_unavailable') return { status: 'procedure_unavailable' }
    const { reviewDigest, procedureVersion, workspaceGrantRevision } = result
    const draft = result.draft as Record<string, unknown> | null | undefined
    const expectedPreview = removing ? 'draft_procedure_removal_ready' : 'draft_procedure_ready'
    if (confirming || result.status !== expectedPreview || typeof reviewDigest !== 'string' ||
      !isRevision(reviewDigest) || !isDraftText(procedureVersion, 80) || draft?.agentId !== agentId ||
      draft.scope !== scope || draft.revision !== revision || !isDraftName(draft.name) ||
      !isWorkspaceGrantRevision(workspaceGrantRevision)) return { status: 'unavailable' }
    const draftName = draft.name
    return confirmDraftEdit(event, requestId, {
      message: removing ? 'Remove this procedure link from the agent draft?' : 'Link this private procedure to the agent draft?',
      detail: `Agent: ${draftName} (${agentId})\nWorkspace: ${scope}\n\nProcedure: ${name}\nVersion: ${procedureVersion}\n\n` +
        (removing ? 'The stored procedure is kept.' : 'The agent stays a draft.'),
      confirmLabel: removing ? 'Remove link' : 'Link to draft'
    }, async (current) => {
      const writeAction = removing ? 'remove_agent_draft_procedure' : 'add_agent_draft_procedure'
      const written = await writeConfirmedDraft('--' + writeAction.replaceAll('_', '-'), {
        ...target, action: writeAction, workspace_grant_revision: workspaceGrantRevision, reviewed_procedure: reviewDigest
      }, current)
      if (!current()) return { status: 'cancelled' }
      if (written.status === 'draft_conflict' || written.status === 'draft_validation_blocked') {
        return { status: 'conflict' }
      }
      const saved = written.draft as Record<string, unknown> | null | undefined
      const expectedWrite = removing ? 'draft_procedure_removed' : 'draft_procedure_added'
      if (written.status === expectedWrite && written.reviewDigest === reviewDigest &&
        saved?.agentId === agentId && saved.scope === scope && saved.name === draftName &&
        typeof saved.revision === 'string' && isRevision(saved.revision) && saved.revision !== revision) {
        return { status: 'ready', draft: { agentId, scope, name: draftName, revision: saved.revision } }
      }
      return { status: 'unavailable' }
    })
  }
  ipcMain.handle(addProcedureChannel, reviewDraftProcedureEdit.bind(null, false))
  ipcMain.handle(removeProcedureChannel, reviewDraftProcedureEdit.bind(null, true))
  ipcMain.handle(removeCapabilityChannel, async (event, agentId: unknown, scope: unknown,
    revision: unknown, requestId: unknown, capabilityId: unknown): Promise<AgentDraftEditResult> => {
    if (!isScope(requestId) || (capabilityId !== null && !isScope(capabilityId))) return { status: 'unavailable' }
    const origin = visit
    const previous = await readDraftReferences(event, agentId, scope, revision, requestId)
    if (previous.status !== 'ready') return { status: previous.status }
    const { draft, removableCapabilities, unknownAllowanceCount, unknownAllowanceDigest, workspaceGrantRevision } = previous
    if (!draft || !workspaceGrantRevision) return { status: 'unavailable' }
    const removeUnknown = capabilityId === null
    if (removeUnknown ? !unknownAllowanceDigest : !removableCapabilities?.includes(capabilityId)) {
      return { status: 'unavailable' }
    }
    if (origin !== visit || !currentSender(event) || !window.isFocused()) return { status: 'cancelled' }
    return confirmDraftEdit(event, requestId, {
      message: removeUnknown ? 'Remove unrecognized allowances from the agent draft?' : 'Remove this capability from the agent draft?',
      detail: `Agent: ${draft.name} (${draft.agentId})\nWorkspace: ${draft.scope}\n\n` +
        (removeUnknown
          ? `Remove all unrecognized allow rules (${unknownAllowanceCount}). Existing denies will be kept.`
          : `Remove every allow rule for ${capabilityId}.`),
      confirmLabel: 'Remove from draft'
    }, async (current) => {
      const target = { agent_id: draft.agentId, workspace: draft.scope, expected_revision: draft.revision,
        workspace_grant_revision: workspaceGrantRevision }
      const result = removeUnknown
        ? await writeConfirmedDraft('--remove-unknown-agent-draft-allowances', {
          ...target, action: 'remove_unknown_agent_draft_allowances', reviewed_allowances: unknownAllowanceDigest
        }, current)
        : await writeConfirmedDraft('--remove-agent-draft-capability', {
          ...target, action: 'remove_agent_draft_capability', capability_id: capabilityId
        }, current)
      if (!current()) return { status: 'cancelled' }
      if (result.status === 'draft_conflict' || (removeUnknown && result.status === 'draft_validation_blocked')) {
        return { status: 'conflict' }
      }
      const saved = result.draft as Record<string, unknown> | undefined
      const verifiedRemoval = removeUnknown
        ? result.status === 'draft_unknown_allowances_removed' && result.removedCount === unknownAllowanceCount
        : result.status === 'draft_capability_removed' && result.capabilityId === capabilityId
      if (verifiedRemoval && saved?.agentId === draft.agentId && saved.scope === draft.scope && saved.name === draft.name &&
        typeof saved.revision === 'string' && isRevision(saved.revision) && saved.revision !== draft.revision) {
        return { status: 'ready', draft: { ...draft, revision: saved.revision } }
      }
      return { status: 'unavailable' }
    })
  })
  ipcMain.handle(listMcpDraftsChannel, async (event, scope: unknown, requestId: unknown): Promise<McpDraftsResult> => {
    if (!currentSender(event) || !window.isFocused() || !isScope(scope) ||
      typeof requestId !== 'number' || !Number.isSafeInteger(requestId) || requestId < 1 ||
      mcpInventoryRequest?.requestId === requestId) return { status: 'unavailable' }
    endMcpVisit()
    const origin = mcpVisit
    const controller = new AbortController()
    const request = { requestId, controller }
    mcpInventoryRequest = request
    try {
      const { status, drafts, workspaceRevision } = await new Promise<Record<string, unknown>>((resolve) => {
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
        status !== 'mcp_drafts_ready' || typeof workspaceRevision !== 'string' ||
        !isRevision(workspaceRevision) || workspaceRevision.length !== 64 ||
        !Array.isArray(drafts) || drafts.length > 64) {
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
      mcpDrafts = { scope, workspaceRevision, ids: seen, revisions }
      return { status: 'ready', visit: origin, drafts: projected }
    } catch {
      return { status: 'unavailable' }
    } finally {
      if (mcpInventoryRequest === request && !mcpDrafts) mcpInventoryRequest = undefined
    }
  })
  ipcMain.handle(reviewMcpCatalogChannel, async (event, scope: unknown, serverId: unknown,
    listedVisit: unknown, requestId: unknown): Promise<McpCatalogReviewResult> => {
    const unavailable = { status: 'unavailable' } as const
    if (!currentSender(event) || !window.isFocused() || confirming || mcpOperation ||
      typeof requestId !== 'number' || !Number.isSafeInteger(requestId) || requestId < 1 ||
      !isScope(scope) || scope !== mcpDrafts?.scope || typeof serverId !== 'string' ||
      listedVisit !== mcpVisit) return unavailable
    const inventory = mcpDrafts
    const revision = inventory.revisions.get(serverId)
    if (!revision) return unavailable
    const origin = mcpVisit
    let cancelled = false
    try {
      return await new Promise<McpCatalogReviewResult>((resolve) => {
        const child = execFile(
          resolvePythonCommand(),
          [resolveBridgePath('rex_agent_workspaces_bridge.py'), '--review-mcp'],
          { ...bridgeSpawnOptions(), timeout: 12_000, maxBuffer: 2 * 1024 * 1024, windowsHide: true },
          (error, stdout) => {
            if (error || cancelled || origin !== mcpVisit || inventory !== mcpDrafts ||
              !currentSender(event) || !window.isFocused()) return resolve(unavailable)
            try {
              const result = JSON.parse(stdout)
              const { status, tools, resources, prompts, rejected } = result
              if (status !== 'mcp_catalog_ready' || result.workspace !== scope ||
                result.serverId !== serverId || result.draftRevision !== revision || !Array.isArray(tools) ||
                (resources !== null && !Array.isArray(resources)) ||
                (prompts !== null && !Array.isArray(prompts)) ||
                !Number.isInteger(rejected) || rejected < 0 ||
                tools.length + (resources?.length ?? 0) + (prompts?.length ?? 0) + rejected > 512 ||
                ![tools, prompts ?? []].every(names =>
                  new Set(names).size === names.length && names.every((name: unknown) =>
                    typeof name === 'string' && name === name.trim() && MCP_TOOL.test(name))) ||
                (resources !== null && !resources.every((name: unknown) =>
                  typeof name === 'string' && name.trim().length > 0 &&
                  Array.from(name).length <= 256 && !MCP_RESOURCE_NON_PRINTABLE.test(name)))) {
                return resolve(unavailable)
              }
              resolve({ status: 'ready', tools, resources, prompts, rejected })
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
    const { workspaceRevision, revisions } = mcpDrafts
    const revision = revisions.get(serverId)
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
        ...(creating ? { workspace_revision: workspaceRevision } : { draft_revision: revision })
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
    if (!currentSender(event)) return
    if (mcpInventoryRequest && mcpInventoryRequest.requestId === requestId) {
      endMcpVisit()
    } else if (mcpOperation?.requestId === requestId) {
      mcpOperation?.cancel()
    }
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
  ipcMain.handle(changeChannel, async (event, scope: unknown, allowed: unknown,
    requestId: unknown): Promise<{ status: 'saved' | 'cancelled' | 'unavailable' }> => {
    if (!currentSender(event) || !window.isFocused() || confirming ||
      !isScope(scope) || typeof allowed !== 'boolean' || typeof requestId !== 'string' || !REQUEST_ID.test(requestId)) {
      return { status: 'unavailable' }
    }
    const decision = allowed ? 'Allow' : 'Remove access'
    return confirmDraftEdit<{ status: 'saved' | 'unavailable' }>(event, requestId, {
      title: 'AskRex agent workspace access',
      message: `${decision} for workspace ${scope}?`,
      detail: allowed
        ? 'Agents still need their own approval and permissions to run in this workspace.'
        : 'Agents lose permission to run in this workspace under your profile.',
      confirmLabel: decision
    }, async current => {
      const result = await writeConfirmedDraft('--set-settings-workspace-access', {
        action: 'set_settings_workspace_access', workspace: scope, allowed
      }, current)
      if (current() && result.status === 'workspace_access_saved' && result.scope === scope &&
        result.allowed === allowed) return { status: 'saved' }
      return { status: 'unavailable' }
    })
  })

  type MonitorRequest = (flag: string, payload: Record<string, unknown>, maxBuffer?: number) => Promise<Record<string, unknown>>
  async function withMonitorConfirmation<Result>(event: IpcMainInvokeEvent, requestId: unknown,
    complete: (listing: WorkspacePreview | null, current: () => boolean, request: MonitorRequest) => Promise<Result>
  ): Promise<Result | 'unavailable' | 'cancelled'> {
    if (!currentSender(event) || !window.isFocused() ||
      typeof requestId !== 'string' || !REQUEST_ID.test(requestId) || confirming) return 'unavailable'
    let retired = false
    let cancelPipe: (() => void) | undefined
    const current = (): boolean => !retired && currentSender(event) && window.isFocused()
    const request = (flag: string, payload: Record<string, unknown>, maxBuffer?: number) =>
      requestVisitBridge(flag, payload, current, cancel => { cancelPipe = cancel }, maxBuffer)
    monitorVisit = { requestId, retire: () => { retired = true; cancelPipe?.() } }
    confirming = true
    try {
      const listing = await request('--list-settings-workspaces', { action: 'list_settings_workspaces' }, 1024 * 1024)
      if (!current()) return 'cancelled'
      return await complete(parseWorkspaces(listing), current, request)
    } catch {
      return 'unavailable'
    } finally {
      monitorVisit = undefined
      confirming = false
    }
  }

  ipcMain.handle(monitorChannel, async (event, agentId: unknown, resume: unknown,
    requestId: unknown, selectedDaily: unknown): Promise<AgentMonitorRegistrationResult> => {
    if (!isScope(agentId) || typeof resume !== 'boolean') return 'unavailable'
    const daily = selectedDaily === undefined ? undefined : selectedDailyMonitor(selectedDaily)
    if (daily === null || (resume && daily)) return 'unavailable'
    return withMonitorConfirmation(event, requestId, async (listing, current, request) => {
      const selection = monitorSelection(listing, agentId, resume, daily)
      if (!selection) return 'unavailable'
      const { preview, schedule, label } = selection
      const { response } = await dialog.showMessageBox(window, monitorPrompt(preview, resume, label))
      await new Promise<void>((resolve) => setImmediate(resolve))
      if (response !== 1 || !current()) return 'cancelled'
      const reply = await request(resume ? '--resume-monitor' : '--register-monitor', {
        action: resume ? 'resume_monitor' : 'register_monitor',
        ...(resume ? { confirmed_schedule: preview.resume } : {}),
        agent_id: preview.agentId,
        workspace: preview.scope,
        confirmed_digest: preview.digest,
        interval_seconds: preview.intervalSeconds,
        ...(label ? { daily_schedule: schedule } : {})
      })
      if (!current()) return 'unavailable'
      const expected = resume ? 'resumed' : 'scheduled'
      return reply.status === expected ? expected : 'unavailable'
    })
  })

  ipcMain.handle(monitorInboxChannel, async (event, jobId: unknown, allowed: unknown,
    requestId: unknown): Promise<MonitorInboxResult> => {
    if (typeof jobId !== 'string' || !REQUEST_ID.test(jobId) || typeof allowed !== 'boolean') return 'unavailable'
    return withMonitorConfirmation(event, requestId, async (listing, current, request) => {
      const preview = listing?.monitorInbox?.find(row => row.jobId === jobId)
      if (!preview || (preview.expiresAt !== null) === allowed) return 'unavailable'
      const { response } = await dialog.showMessageBox(window, {
        title: 'Scheduled monitor Inbox notices',
        type: 'question',
        message: allowed ? `Allow Inbox notices for ${preview.name}?` : `Turn off Inbox notices for ${preview.name}?`,
        detail: `Agent ${preview.agentId} in workspace ${preview.scope} is scheduled ${preview.scheduleLabel ?? 'every hour'}. ` +
          (allowed
            ? 'For 24 hours, a completed run can post its status to your shared Inbox in desktop Notifications and on your paired phones with notification read access.'
            : 'Existing notices stay in your Inbox. The schedule keeps its current monitoring permissions.'),
        buttons: ['Cancel', allowed ? 'Allow for 24 hours' : 'Turn off notices'],
        defaultId: 0,
        cancelId: 0
      })
      await new Promise<void>((resolve) => setImmediate(resolve))
      if (response !== 1 || !current()) return 'cancelled'
      const reply = await request('--set-monitor-inbox-consent', {
        action: 'set_monitor_inbox_consent', job_id: preview.jobId, confirmed_digest: preview.digest, allowed
      })
      const expected = allowed ? 'inbox_allowed' : 'inbox_revoked'
      return current() && reply.status === expected ? expected : 'unavailable'
    })
  })

  ipcMain.handle(getMonitoringChannel, (event, requestId: unknown): Promise<ScheduledMonitoringResult> =>
    readPermissionVisit(event, requestId, '--get-scheduled-monitoring', 'get_scheduled_monitoring', projectMonitoring)
  )

  ipcMain.handle(setMonitoringChannel, async (event, allowed: unknown, requestId: unknown): Promise<ScheduledMonitoringResult> => {
    if (!currentSender(event) || !window.isFocused() || typeof allowed !== 'boolean' || confirming ||
      typeof requestId !== 'string' || !REQUEST_ID.test(requestId)) return { status: 'unavailable' }
    const origin = visit
    const preview = await runDraftVisit(event, requestId, '--get-scheduled-monitoring', { action: 'get_scheduled_monitoring' })
    if (preview.status === 'cancelled' || origin !== visit || !currentSender(event) || !window.isFocused()) {
      return { status: 'cancelled' }
    }
    const existing = projectMonitoring(preview)
    if (existing.status !== 'ready' || (allowed && existing.paused)) return { status: 'unavailable' }
    if ((existing.expiresAt !== null) === allowed) return existing
    return confirmDraftEdit<ScheduledMonitoringResult>(event, requestId, {
      title: 'AskRex scheduled monitoring permission',
      message: allowed ? 'Allow scheduled monitoring for 24 hours?' : 'Revoke scheduled monitoring?',
      detail: allowed
        ? 'Existing schedules may run under their current read-only permissions. Notifications and actions keep their separate permissions.'
        : 'All your scheduled agent checks will wait for monitoring permission again.',
      confirmLabel: allowed ? 'Allow for 24 hours' : 'Revoke monitoring'
    }, async current => {
      const result = await writeConfirmedDraft('--set-scheduled-monitoring', {
        action: 'set_scheduled_monitoring', allowed
      }, current)
      const saved = projectMonitoring(result)
      return current() && saved.status === 'ready' && (saved.expiresAt !== null) === allowed
        ? saved : { status: 'unavailable' }
    })
  })
}
