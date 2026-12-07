import { dialog, ipcMain, type BrowserWindow, type IpcMainInvokeEvent } from 'electron'
import { spawn } from 'child_process'
import type {
  Task, TaskInput, TaskRun, WorkflowLightRun, WorkflowLightSchedule, WorkflowReviewDecision,
  WorkflowReviewPage, WorkflowStepPreview
} from '../../types/ipc'
import { bridgeSpawnOptions, resolveBridgePath, resolvePythonCommand } from '../bridgeResolver'
import { privateSessionPayload, type ElectronSessionIdentity } from '../sessionIdentity'
import { isTrustedRendererUrl } from '../window'

/**
 * Call rex_tasks_bridge.py with a JSON payload via stdin and resolve the
 * parsed JSON response from stdout.
 */
function callTasksBridge(payload: Record<string, unknown>): Promise<Record<string, unknown>> {
  return new Promise((resolve, reject) => {
    const scriptPath = resolveBridgePath('rex_tasks_bridge.py')

    const py = spawn(resolvePythonCommand(), [scriptPath], {
      ...bridgeSpawnOptions(),
      stdio: ['pipe', 'pipe', 'pipe']
    })

    const stdout: Buffer[] = []

    py.stdout.on('data', (chunk: Buffer) => {
      stdout.push(chunk)
    })

    py.stderr.resume()

    py.on('close', (code) => {
      if (code !== 0) {
        reject(new Error(`Tasks bridge exited with code ${code}`))
        return
      }
      try {
        const result = JSON.parse(Buffer.concat(stdout).toString('utf8').trim()) as Record<string, unknown>
        resolve(result)
      } catch {
        reject(new Error('Failed to parse tasks bridge response'))
      }
    })

    py.on('error', (err) => {
      reject(new Error(`Failed to spawn Python tasks bridge: ${err.message}`))
    })
    py.stdin.on('error', reject)

    py.stdin.write(JSON.stringify(payload))
    py.stdin.end()
  })
}

async function getTasks(session: ElectronSessionIdentity): Promise<Task[]> {
  const result = await callTasksBridge(privateSessionPayload(session, { command: 'list' }))
  if (!result.ok) {
    throw new Error((result.error as string | undefined) ?? 'Failed to list tasks')
  }
  return (result.tasks as Task[]) ?? []
}

async function saveTask(session: ElectronSessionIdentity, task: TaskInput): Promise<Task> {
  const result = await callTasksBridge(privateSessionPayload(session, { command: 'save', task }))
  if (!result.ok) {
    throw new Error((result.error as string | undefined) ?? 'Failed to save task')
  }
  return result.task as Task
}

async function deleteTask(session: ElectronSessionIdentity, taskId: string): Promise<void> {
  const result = await callTasksBridge(privateSessionPayload(session, { command: 'delete', id: taskId }))
  if (!result.ok) {
    throw new Error((result.error as string | undefined) ?? 'Failed to delete task')
  }
}

async function setTaskEnabled(session: ElectronSessionIdentity, taskId: string, enabled: boolean): Promise<Task> {
  const result = await callTasksBridge(
    privateSessionPayload(session, {
      command: 'set_enabled',
      id: taskId,
      enabled
    })
  )
  if (!result.ok) {
    throw new Error((result.error as string | undefined) ?? 'Failed to update task')
  }
  return result.task as Task
}

async function getTaskHistory(session: ElectronSessionIdentity, taskId: string): Promise<TaskRun[]> {
  const result = await callTasksBridge(privateSessionPayload(session, { command: 'history', id: taskId }))
  if (!result.ok) {
    throw new Error((result.error as string | undefined) ?? 'Failed to load task history')
  }
  return (result.runs as TaskRun[]) ?? []
}

function isReviewId(value: unknown): value is string {
  return typeof value === 'string' && value.length === 36 && /^apr_[a-f0-9]{32}$/.test(value)
}

function isDigest(value: unknown): value is string {
  return typeof value === 'string' && value.length === 64 && /^[a-f0-9]{64}$/.test(value)
}

async function listWorkflowReviews(session: ElectronSessionIdentity, after: string, approved: boolean): Promise<WorkflowReviewPage> {
  try {
    const command = approved ? 'list_approved_workflow_reviews' : 'list_workflow_reviews'
    const result = await callTasksBridge(privateSessionPayload(session, { command, after }))
    const { reviews, next } = result
    if (result.ok === true && Array.isArray(reviews) && reviews.length <= 20) {
      const page: WorkflowReviewPage['reviews'] = []
      let previous = after
      for (const item of reviews) {
        const { approvalId, digest, title, description } = item ?? {}
        if (!isReviewId(approvalId) || approvalId <= previous || !isDigest(digest) ||
          typeof title !== 'string' || !title.trim() || typeof description !== 'string' || !description.trim()) {
          throw new Error('Invalid workflow review page.')
        }
        page.push({ approvalId, digest, title, description })
        previous = approvalId
      }
      if (next === null || (page.length === 20 && next === previous)) return { reviews: page, next }
    }
  } catch {
    // Keep bridge details in the main process.
  }
  throw new Error('Could not load workflow reviews.')
}

type LightWorkerResult = {
  status: WorkflowLightRun
  actionId?: string
}

function runLightWorker(
  payload: Record<string, unknown>, isCurrent: () => boolean,
  mode: 'workflow' | 'learn' | 'learned',
  confirmLearned?: (description: string) => Promise<boolean>
): Promise<LightWorkerResult> {
  // Run once checks the claim, then both sides of the dispatch and delivery
  // review reads. Each of up to four observations adds four more checks.
  const maxOwnerChecks = { workflow: 21, learn: 11, learned: 256 }[mode]
  return new Promise((resolve) => {
    const command = mode === 'learned' ? '--run-learned-light' :
      mode === 'learn' ? '--learn-approved-light' : '--run-approved-light'
    const child = spawn(resolvePythonCommand(), [resolveBridgePath('rex_ha_mutation_bridge.py'), command], {
      ...bridgeSpawnOptions(), stdio: ['pipe', 'pipe', 'pipe']
    })
    let buffer = ''
    let checks = 0
    let learnedReview: 'new' | 'pending' | 'accepted' | 'declined' = 'new'
    let checksAtReview = 0
    let result: LightWorkerResult | undefined
    let invalid = false
    const cancel = (): void => {
      invalid = true
      child.stdin.end()
    }
    const timeout = setTimeout(() => {
      cancel()
      child.kill()
      resolve({ status: 'unknown' })
    }, 35_000)
    child.stderr.resume()
    child.stdin.on('error', () => { invalid = true })
    child.on('error', () => {
      clearTimeout(timeout)
      invalid = true
      resolve({ status: 'unknown' })
    })
    child.on('close', (code) => {
      clearTimeout(timeout)
      resolve(code === 0 && !invalid && !buffer && result ? result : { status: 'unknown' })
      invalid = true
    })
    child.stdout.on('data', (chunk: Buffer) => {
      if (invalid) return
      buffer += chunk.toString('utf8')
      if (buffer.length > 1024) return cancel()
      let newline = buffer.indexOf('\n')
      while (newline >= 0) {
        const line = buffer.slice(0, newline).trimEnd()
        buffer = buffer.slice(newline + 1)
        if (result) return cancel()
        if (line === 'check-owner') {
          if (learnedReview === 'pending') return cancel()
          if (++checks > maxOwnerChecks || !isCurrent()) return cancel()
          child.stdin.write('authorized\n')
        } else {
          try {
            const { status, action_id, confirm } = JSON.parse(line) as {
              status?: unknown; action_id?: unknown; confirm?: unknown
            }
            const completeChecks = checks >= 5 && checks % 4 === 1
            if (confirm !== undefined) {
              if (mode !== 'learned' || !confirmLearned || learnedReview !== 'new' || checks === 0 ||
                status !== undefined || typeof confirm !== 'string' ||
                !/^Turn (on|off) light\.[a-z0-9_]{1,122}$/.test(confirm) ||
                /[\r\n]/.test(confirm) || !isCurrent()) return cancel()
              checksAtReview = checks
              learnedReview = 'pending'
              void confirmLearned(confirm).then((accepted) => {
                if (invalid || !isCurrent()) return cancel()
                learnedReview = accepted ? 'accepted' : 'declined'
                child.stdin.write(accepted ? 'confirm\n' : 'decline\n')
              }, cancel)
            } else if (learnedReview === 'pending') {
              return cancel()
            } else if (status === 'unknown' || status === 'failed') {
              result = { status: 'unknown' }
            } else if (mode === 'learned') {
              if ((status === 'verified' || status === 'attempted_unverified') &&
                learnedReview === 'accepted' && checks > checksAtReview) {
                if (status === 'verified' && (typeof action_id !== 'string' ||
                  !/^learned-light:[0-9a-f]{32}$/.test(action_id))) return cancel()
                result = { status }
              } else if (status === 'cancelled' && learnedReview === 'declined') {
                result = { status }
              } else if (status === 'not_run' && learnedReview !== 'declined') {
                result = { status }
              } else return cancel()
            } else if (mode === 'learn') {
              if (status !== 'learning_pending' || checks === 0) return cancel()
              result = { status }
            } else if (completeChecks && status === 'verified' && checks >= 9) {
              if (typeof action_id !== 'string' || action_id.length !== 41 ||
                !/^workflow:[0-9a-f]{32}$/.test(action_id)) return cancel()
              result = { status, actionId: action_id }
            } else if (completeChecks && status === 'attempted_unverified') {
              result = { status }
            } else if (status === 'denied') {
              result = { status: 'not_run' }
            } else if (status === 'schedule_conflict' && checks === 1) {
              result = { status }
            } else return cancel()
            if (result) child.stdin.end()
          } catch {
            return cancel()
          }
        }
        newline = buffer.indexOf('\n')
      }
    })
    child.stdin.write(`${JSON.stringify(payload)}\n`)
  })
}

type LightSchedulePreview = {
  description: string
  connection: string
  tlsVerified: boolean
  firstRun: string
  intervalSeconds: 3600
}

function isLightSchedulePreview(value: unknown): value is LightSchedulePreview {
  if (!value || typeof value !== 'object') return false
  const { description, connection, tlsVerified, firstRun, intervalSeconds } = value as Record<string, unknown>
  return Object.keys(value).length === 5 &&
    typeof description === 'string' && /^Turn (on|off) light\.[a-z0-9_]{1,122}$/.test(description) &&
    typeof connection === 'string' && connection.length <= 512 &&
    /^https?:\/\/[!-~]+$/.test(connection) &&
    typeof tlsVerified === 'boolean' && intervalSeconds === 3600 &&
    typeof firstRun === 'string' && /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:00\+00:00$/.test(firstRun) &&
    Number.isFinite(Date.parse(firstRun))
}

function scheduleApprovedLight(
  payload: Record<string, unknown>,
  confirmation: AbortController,
  confirm: (preview: LightSchedulePreview) => Promise<boolean>
): Promise<WorkflowLightSchedule> {
  return new Promise((resolve) => {
    const child = spawn(resolvePythonCommand(), [resolveBridgePath('rex_desktop_agent_bridge.py'), '--schedule-light'], {
      ...bridgeSpawnOptions(), stdio: ['pipe', 'pipe', 'pipe']
    })
    let buffer = ''
    let state: 'awaiting_preview' | 'reviewing' | 'confirmed' | 'saved' = 'awaiting_preview'
    let finished = false
    const finish = (result: WorkflowLightSchedule): void => {
      if (finished) return
      finished = true
      clearTimeout(timeout)
      confirmation.signal.removeEventListener('abort', abort)
      confirmation.abort()
      child.stdin.end()
      resolve(result)
    }
    const abort = (): void => {
      finish('schedule_unknown')
      child.kill()
    }
    const timeout = setTimeout(abort, 80_000)
    confirmation.signal.addEventListener('abort', abort, { once: true })
    child.stderr.resume()
    child.stdin.on('error', abort)
    child.on('error', abort)
    child.on('close', (code) => finish(code === 0 && !buffer && state === 'saved'
      ? 'scheduled' : 'schedule_unknown'))
    child.stdout.on('data', (chunk: Buffer) => {
      if (finished) return
      buffer += chunk.toString('utf8')
      if (buffer.length > 4096) return abort()
      const newline = buffer.indexOf('\n')
      if (newline < 0) return
      const line = buffer.slice(0, newline)
      buffer = buffer.slice(newline + 1)
      if (buffer) return abort()
      try {
        const frame = JSON.parse(line)
        if (state === 'awaiting_preview' && frame.status === 'preview' && isLightSchedulePreview(frame.preview)) {
          state = 'reviewing'
          void confirm(frame.preview).then((approved) => {
            if (finished) return
            if (!approved) {
              finish('cancelled')
              return
            }
            state = 'confirmed'
            child.stdin.write('confirm\n')
          }, abort)
        } else if (state === 'confirmed' && frame.status === 'ready' && frame.reply === 'scheduled') {
          state = 'saved'
        } else abort()
      } catch {
        abort()
      }
    })
    child.stdin.write(JSON.stringify(payload) + '\n')
  })
}

export function registerTaskHandlers(session: ElectronSessionIdentity, window?: BrowserWindow | null): void {
  const learnedLightPilot = process.env.ASKREX_LEARNED_LIGHT_PILOT === '1'
  let visit = 0
  let reviewConfirmation: AbortController | null = null
  const endVisit = (): void => {
    visit += 1
    reviewConfirmation?.abort()
  }
  window?.on('hide', endVisit)
  window?.on('close', endVisit)
  window?.webContents.on('render-process-gone', endVisit)
  window?.webContents.on('did-start-navigation', (details) => {
    if (details.isMainFrame) endVisit()
  })

  function requireVisit(event: IpcMainInvokeEvent, origin: number): void {
    const frame = event.senderFrame
    if (origin !== visit || !window || window.isDestroyed() || !window.isVisible() ||
      window.webContents.isDestroyed() || event.sender !== window.webContents ||
      !frame || frame !== window.webContents.mainFrame || !isTrustedRendererUrl(frame.url)) {
      throw new Error('A current desktop Tasks window is required.')
    }
  }

  function handle<Args extends unknown[], Result>(
    channel: string,
    run: (...args: Args) => Promise<Result>
  ): void {
    ipcMain.handle(channel, async (event, ...args: Args): Promise<Result> => {
      const origin = visit
      requireVisit(event, origin)
      try {
        return await run(...args)
      } finally {
        requireVisit(event, origin)
      }
    })
  }

  handle('rex:getTasks', () => getTasks(session))
  handle('rex:saveTask', (task: TaskInput) => saveTask(session, task))
  handle('rex:deleteTask', (taskId: string) => deleteTask(session, taskId))
  handle('rex:setTaskEnabled', async (taskId: string, enabled: boolean) => {
    if (typeof enabled !== 'boolean') throw new Error('Invalid task status.')
    return setTaskEnabled(session, taskId, enabled)
  })
  handle('rex:getTaskHistory', (taskId: string) => getTaskHistory(session, taskId))
  handle('rex:isLearnedLightPilotEnabled', async () => learnedLightPilot)

  ipcMain.handle('rex:runLearnedLight', async (event, query: unknown): Promise<WorkflowLightRun> => {
    const origin = visit
    const requireTasksVisit = (): void => {
      requireVisit(event, origin)
      if (new URL(event.senderFrame!.url).hash !== '#/tasks') {
        throw new Error('A current desktop Tasks window is required.')
      }
    }
    requireTasksVisit()
    if (!learnedLightPilot || !window || reviewConfirmation || typeof query !== 'string' ||
      query.length > 160 || !/^[\x20-\x7e]+$/.test(query) || /[\r\n]/.test(query)) return 'not_run'
    const confirmation = new AbortController()
    reviewConfirmation = confirmation
    const isCurrent = (): boolean => {
      try { requireTasksVisit(); return !confirmation.signal.aborted } catch { return false }
    }
    try {
      const result = await runLightWorker(privateSessionPayload(session, { query }), isCurrent,
        'learned', async (description) => {
          const [, power, entity] = description.split(' ')
          const requested = query.trim().toLowerCase()
          if (requested !== description.toLowerCase() && requested !== `turn ${entity} ${power}`) {
            throw new Error('The learned light action changed.')
          }
          const { response } = await dialog.showMessageBox(window, {
            title: 'Run learned light step', type: 'question', message: description,
            detail: 'Run this learned step once now.', buttons: ['Cancel', 'Run once'],
            defaultId: 0, cancelId: 0, noLink: true, signal: confirmation.signal
          })
          return response === 1 && isCurrent()
        })
      return result.status
    } finally {
      confirmation.abort()
      reviewConfirmation = null
      requireTasksVisit()
    }
  })

  handle('rex:saveWorkflowDraft', async (title: unknown, plannedStep: unknown): Promise<void> => {
    if (typeof title !== 'string' || !title.trim() || title.length > 256 ||
      typeof plannedStep !== 'string' || !plannedStep.trim() || plannedStep.length > 2000) {
      throw new Error('Enter a draft title and a planned step.')
    }
    try {
      const result = await callTasksBridge(privateSessionPayload(session, {
        command: 'save_workflow_draft',
        title,
        planned_step: plannedStep
      }))
      if (result.ok === true) return
    } catch {
      // Bridge details can contain local paths and private draft data.
    }
    throw new Error('Could not confirm that the draft was saved.')
  })

  handle('rex:saveLightPowerDraft', async (title: unknown, entityId: unknown, power: unknown): Promise<WorkflowStepPreview> => {
    if (typeof title !== 'string' || !title.trim() || title.length > 256 ||
      typeof entityId !== 'string' || entityId !== entityId.trim() ||
      !/^light\.[a-z0-9_]{1,122}$/.test(entityId) ||
      (power !== 'on' && power !== 'off')) {
      throw new Error('Enter a draft title and an exact Home Assistant light entity ID.')
    }
    try {
      const result = await callTasksBridge(privateSessionPayload(session, {
        command: 'save_light_power_draft', title, entity_id: entityId, power
      }))
      const preview = result.preview as Partial<WorkflowStepPreview> | undefined
      if (result.ok === true && preview &&
        typeof preview.workflowId === 'string' && typeof preview.stepId === 'string' &&
        typeof preview.digest === 'string' && /^[a-f0-9]{64}$/.test(preview.digest) &&
        preview.title === title.trim() && preview.description === `Turn ${power} ${entityId}`) {
        const { workflowId, stepId, digest, title: savedTitle, description } = preview
        return { workflowId, stepId, digest, title: savedTitle, description }
      }
    } catch {
      // Private bridge details stay in the main process.
    }
    throw new Error('Could not confirm that the draft was saved.')
  })

  handle('rex:requestWorkflowReview', async (workflowId: unknown, stepId: unknown, digest: unknown): Promise<void> => {
    if (typeof workflowId !== 'string' || workflowId.length > 128 ||
      typeof stepId !== 'string' || stepId.length > 128 ||
      !isDigest(digest)) {
      throw new Error('A current workflow preview is required.')
    }
    try {
      const result = await callTasksBridge(privateSessionPayload(session, {
        command: 'request_workflow_review', workflow_id: workflowId, step_id: stepId, digest
      }))
      if (result.ok === true) return
    } catch {
      // Private bridge details stay in the main process.
    }
    throw new Error('Could not confirm the review request.')
  })

  handle('rex:listWorkflowReviews', (after: unknown, approved: unknown = false) => {
    if ((after !== '' && !isReviewId(after)) || typeof approved !== 'boolean') {
      throw new Error('Invalid workflow review page.')
    }
    return listWorkflowReviews(session, after, approved)
  })

  ipcMain.handle('rex:confirmWorkflowReview', async (
    event, approvalId: unknown, digest: unknown
  ): Promise<WorkflowReviewDecision> => {
    const origin = visit
    requireVisit(event, origin)
    if (!window || !isReviewId(approvalId) || !isDigest(digest) || reviewConfirmation) {
      throw new Error('A current workflow review is required.')
    }
    const confirmation = new AbortController()
    reviewConfirmation = confirmation
    const review = { approval_id: approvalId, digest }
    try {
      const pending = await callTasksBridge(privateSessionPayload(session, {
        command: 'get_workflow_review', ...review
      }))
      requireVisit(event, origin)
      if (pending.ok !== true || typeof pending.description !== 'string' ||
        !/^Turn (on|off) light\.[a-z0-9_]{1,122}$/.test(pending.description)) {
        throw new Error('Workflow review unavailable.')
      }
      const { response } = await dialog.showMessageBox(window, {
        title: 'AskRex workflow review',
        type: 'question',
        message: pending.description,
        detail: 'Save a decision for this draft step. The draft stays unscheduled.',
        buttons: ['Cancel', 'Deny step', 'Approve step'],
        defaultId: 0,
        cancelId: 0,
        noLink: true,
        signal: confirmation.signal
      })
      requireVisit(event, origin)
      if (response !== 1 && response !== 2) return 'cancelled'
      const decision = response === 2 ? 'approved' : 'denied'
      const result = await callTasksBridge(privateSessionPayload(session, {
        command: 'decide_workflow_review', ...review, decision
      }))
      if (result.ok === true && result.decision === decision) return decision
    } catch {
      // Keep bridge details and draft contents out of renderer errors.
    } finally {
      reviewConfirmation = null
      requireVisit(event, origin)
    }
    throw new Error('Could not confirm the workflow decision.')
  })

  ipcMain.handle('rex:runApprovedWorkflow', async (
    event, approvalId: unknown, digest: unknown
  ): Promise<WorkflowLightRun> => {
    const origin = visit
    requireVisit(event, origin)
    if (!window || !isReviewId(approvalId) || !isDigest(digest) || reviewConfirmation) {
      throw new Error('A current approved workflow review is required.')
    }
    const confirmation = new AbortController()
    reviewConfirmation = confirmation
    const review = { approval_id: approvalId, digest }
    try {
      const preview = await callTasksBridge(privateSessionPayload(session, {
        command: 'get_approved_light_review', ...review
      }))
      requireVisit(event, origin)
      if (preview.ok !== true || typeof preview.description !== 'string' ||
        !/^Turn (on|off) light\.[a-z0-9_]{1,122}$/.test(preview.description) ||
        !isDigest(preview.connection_digest)) return 'not_run'
      const connectionDigest = preview.connection_digest
      const { response } = await dialog.showMessageBox(window, {
        title: 'Run approved light step',
        type: 'question',
        message: preview.description,
        detail: 'Run this step once now. The draft stays unscheduled.',
        buttons: ['Cancel', 'Run once'],
        defaultId: 0,
        cancelId: 0,
        noLink: true,
        signal: confirmation.signal
      })
      requireVisit(event, origin)
      if (response !== 1) return 'cancelled'
      const isCurrent = (): boolean => {
        try { requireVisit(event, origin); return true } catch { return false }
      }
      const binding = { ...review, connection_digest: connectionDigest }
      const result = await runLightWorker(privateSessionPayload(session, binding), isCurrent, 'workflow')
      if (result.status !== 'verified' || !result.actionId) return result.status
      requireVisit(event, origin)
      let learningAccepted = false
      try {
        const { response: learningResponse } = await dialog.showMessageBox(window, {
          title: 'Learn from this verified light step?',
          type: 'question',
          message: preview.description,
          detail: 'Save a private procedure for later review. This leaves the light as it is.',
          buttons: ['Skip', 'Save for review'],
          defaultId: 0,
          cancelId: 0,
          noLink: true,
          signal: confirmation.signal
        })
        if (learningResponse !== 1 || !isCurrent() || confirmation.signal.aborted) return 'verified'
        learningAccepted = true
        const learned = await runLightWorker(privateSessionPayload(session, {
          ...binding, action_id: result.actionId
        }), isCurrent, 'learn')
        return learned.status === 'learning_pending' ? 'learning_pending' : 'learning_unknown'
      } catch {
        return learningAccepted ? 'learning_unknown' : 'verified'
      }
    } catch {
      return 'unknown'
    } finally {
      reviewConfirmation = null
      requireVisit(event, origin)
    }
  })

  ipcMain.handle('rex:scheduleApprovedWorkflow', async (
    event, approvalId: unknown, digest: unknown
  ): Promise<WorkflowLightSchedule> => {
    const origin = visit
    requireVisit(event, origin)
    if (!window || !isReviewId(approvalId) || !isDigest(digest) || reviewConfirmation) {
      throw new Error('A current approved workflow review is required.')
    }
    const confirmation = new AbortController()
    reviewConfirmation = confirmation
    try {
      return await scheduleApprovedLight(privateSessionPayload(session, { approval_id: approvalId, digest }),
        confirmation, async (preview) => {
          requireVisit(event, origin)
          const firstRun = new Date(preview.firstRun)
          const firstRunLabel = firstRun.toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' })
          const { response } = await dialog.showMessageBox(window, {
            title: 'Schedule approved light step',
            type: preview.tlsVerified ? 'question' : 'warning',
            message: preview.description,
            detail: `Home Assistant: ${preview.connection}\n` +
              (preview.tlsVerified ? '' : 'This connection does not verify TLS.\n') +
              `First run: ${firstRunLabel} (local time). Repeats every hour.\n` +
              'Permission expires 24 hours after confirmation. Quiet hours and current permissions still apply.',
            buttons: ['Cancel', 'Schedule'],
            defaultId: 0,
            cancelId: 0,
            noLink: true,
            signal: confirmation.signal
          })
          requireVisit(event, origin)
          return response === 1 && !confirmation.signal.aborted
        })
    } finally {
      reviewConfirmation = null
      requireVisit(event, origin)
    }
  })
}
