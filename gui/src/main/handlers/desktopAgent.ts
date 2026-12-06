import { execFile } from 'node:child_process'
import { app, dialog, ipcMain, type BrowserWindow, type IpcMainInvokeEvent } from 'electron'
import { bridgeSpawnOptions, resolveBridgePath, resolvePythonCommand } from '../bridgeResolver'
import { privateSessionPayload, type ElectronSessionIdentity } from '../sessionIdentity'
import { isTrustedRendererUrl } from '../window'
import type {
  DesktopAgentResult, DesktopSuggestionReview, TurnDiagnosticExport, TurnDiagnosticPreview, TurnDiagnosticTrace
} from '../../types/ipc'
import { exportDocument, projectCorePreview, writeVerified } from './turnDiagnostics'

const RUN_CHANNEL = 'rex:runDesktopAgent'
const PLAN_CHANNEL = 'rex:runDesktopTypedPlan'
const CANCEL_PLAN_CHANNEL = 'rex:cancelDesktopTypedPlan'
const MOTION_CHANNEL = 'rex:requestDesktopAgentMotion'
const CANCEL_CHANNEL = 'rex:cancelDesktopAgent'
const REVIEW_CHANNEL = 'rex:reviewDesktopSuggestions'
const CANCEL_REVIEW_CHANNEL = 'rex:cancelDesktopSuggestionReview'
const PREVIEW_CHANNEL = 'rex:previewTurnDiagnostics'
const EXPORT_CHANNEL = 'rex:exportTurnDiagnostics'
const CANCEL_DIAGNOSTICS_CHANNEL = 'rex:cancelTurnDiagnostics'
const BRIDGE_COMMANDS: Record<string, string> = {
  [REVIEW_CHANNEL]: '--review-suggestions',
  [PREVIEW_CHANNEL]: '--preview-flight-recorder'
}
/** How long the main process keeps a previewed diagnostic for an export from the same visit. */
const DIAGNOSTIC_HOLD_MS = 10 * 60_000
/** How long the window may take to regain focus after a native dialog closes. */
const FOCUS_RETURN_GRACE_MS = 750
const MAX_MOTION_PHONES = 8
const UUID = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/
const IDENTIFIER = /^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$/
const UNAVAILABLE = { status: 'unavailable' } as const

export function registerDesktopAgentHandlers(window: BrowserWindow, session: ElectronSessionIdentity): void {
  const contents = window.webContents
  let active: { id: string; channel: string; controller: AbortController; reviewing?: boolean } | undefined
  // The previewed diagnostic lives only in the main process and only for the visit that read it.
  // When the hold ends the trace is discarded but its id stays, so a late save says "expired".
  let held: { id: string; trace?: TurnDiagnosticTrace; expiresAt: number; timer: ReturnType<typeof setTimeout> } |
    undefined
  // The trusted visible main frame, without the focus requirement a native dialog temporarily breaks.
  const visitAlive = (event: IpcMainInvokeEvent): boolean =>
    !window.isDestroyed() && window.isVisible() && !contents.isDestroyed() &&
    event.sender === contents && event.senderFrame === contents.mainFrame &&
    !!event.senderFrame && isTrustedRendererUrl(event.senderFrame.url)
  const currentSender = (event: IpcMainInvokeEvent): boolean => visitAlive(event) && window.isFocused()
  const dropHeld = (): void => {
    if (held) clearTimeout(held.timer)
    held = undefined
  }
  const hold = (id: string, trace: TurnDiagnosticTrace): void => {
    dropHeld()
    const timer = setTimeout(() => {
      if (held?.timer === timer) held = { id: held.id, expiresAt: held.expiresAt, timer }
    }, DIAGNOSTIC_HOLD_MS)
    held = { id, trace, expiresAt: Date.now() + DIAGNOSTIC_HOLD_MS, timer }
  }
  const retire = (): void => {
    dropHeld()
    active?.controller.abort()
  }

  window.on('blur', () => { if (!active?.reviewing) retire() })
  window.on('hide', retire)
  window.on('close', retire)
  contents.on('did-start-navigation', (details) => { if (details.isMainFrame) retire() })
  contents.on('render-process-gone', retire)
  app.on('before-quit', retire)
  window.once('closed', () => {
    retire()
    app.removeListener('before-quit', retire)
    ipcMain.removeHandler(RUN_CHANNEL)
    ipcMain.removeHandler(PLAN_CHANNEL)
    ipcMain.removeHandler(CANCEL_PLAN_CHANNEL)
    ipcMain.removeHandler(MOTION_CHANNEL)
    ipcMain.removeHandler(CANCEL_CHANNEL)
    ipcMain.removeHandler(REVIEW_CHANNEL)
    ipcMain.removeHandler(CANCEL_REVIEW_CHANNEL)
    ipcMain.removeHandler(PREVIEW_CHANNEL)
    ipcMain.removeHandler(EXPORT_CHANNEL)
    ipcMain.removeHandler(CANCEL_DIAGNOSTICS_CHANNEL)
  })

  async function request<T>(
    event: IpcMainInvokeEvent, id: string, channel: string, payload: Record<string, unknown>,
    project: (result: Record<string, unknown>) => T | typeof UNAVAILABLE
  ): Promise<T | typeof UNAVAILABLE> {
    const controller = new AbortController()
    active = { id, channel, controller }
    try {
      const result = await invokeBridge(
        privateSessionPayload(session, payload), controller.signal, BRIDGE_COMMANDS[channel]
      )
      return result && !controller.signal.aborted && currentSender(event) ? project(result) : UNAVAILABLE
    } catch {
      return UNAVAILABLE
    } finally {
      active = undefined
    }
  }

  ipcMain.handle(RUN_CHANNEL, async (
    event, id: unknown, agent: unknown, workspace: unknown, text: unknown
  ): Promise<DesktopAgentResult> => {
    if (active || !currentSender(event) || typeof id !== 'string' || !UUID.test(id) ||
      typeof agent !== 'string' || agent !== agent.trim() || !IDENTIFIER.test(agent) ||
      typeof workspace !== 'string' || workspace !== workspace.trim() || !IDENTIFIER.test(workspace) ||
      typeof text !== 'string' || text.length > 4096 || !text.trim()) return UNAVAILABLE

    return request<DesktopAgentResult>(event, id, RUN_CHANNEL, { agent_id: agent, workspace, transcript: text },
      (result) => result.status === 'ready' && typeof result.reply === 'string' && result.reply.length <= 8192
        ? { status: 'ready', reply: result.reply } : UNAVAILABLE)
  })
  ipcMain.handle(PLAN_CHANNEL, async (event, id: unknown, objective: unknown): Promise<DesktopAgentResult> => {
    if (active || !currentSender(event) || typeof id !== 'string' || !UUID.test(id) ||
      !session.selectionEpoch || typeof objective !== 'string' || objective.length > 1024 ||
      Array.from(objective).length > 512 || !objective.trim() ||
      /[\p{Cc}\p{Cs}]/u.test(objective.replace(/[\t\n]/g, ''))) return UNAVAILABLE

    const controller = new AbortController()
    const visit = { id, channel: PLAN_CHANNEL, controller, reviewing: false }
    active = visit
    try {
      const reply = await invokePlanBridge(privateSessionPayload(session, {
        objective, selection_epoch: session.selectionEpoch
      }), controller.signal, async ({ message, detail }) => {
        if (!currentSender(event) || controller.signal.aborted) return false
        visit.reviewing = true
        try {
          const { response } = await dialog.showMessageBox(window, {
            type: 'question', title: 'Review Rex plan', message,
            detail, buttons: ['Cancel', 'Allow step'], defaultId: 0, cancelId: 0,
            noLink: true, signal: controller.signal
          })
          return response === 1 && visitAlive(event) && !controller.signal.aborted
        } finally {
          visit.reviewing = false
        }
      })
      return reply && currentSender(event) && !controller.signal.aborted ? { status: 'ready', reply } : UNAVAILABLE
    } catch {
      return UNAVAILABLE
    } finally {
      controller.abort()
      active = undefined
    }
  })
  ipcMain.handle(MOTION_CHANNEL, async (event, id: unknown, agent: unknown, workspace: unknown): Promise<DesktopAgentResult> => {
    if (active || !currentSender(event) || typeof id !== 'string' || !UUID.test(id) ||
      typeof agent !== 'string' || !IDENTIFIER.test(agent) || typeof workspace !== 'string' || !IDENTIFIER.test(workspace)) {
      return UNAVAILABLE
    }
    const controller = new AbortController()
    const visit = { id, channel: MOTION_CHANNEL, controller, reviewing: false }
    active = visit
    try {
      const reply = await invokeMotionBridge(privateSessionPayload(session, { agent_id: agent, workspace }),
        controller.signal, async (phones) => {
          if (!currentSender(event) || controller.signal.aborted) return undefined
          const onePhone = phones.length === 1
          visit.reviewing = true
          try {
            const { response } = await dialog.showMessageBox(window, {
              type: 'question', title: 'Request iPhone motion',
              message: onePhone
                ? `Ask ${phones[0]} for one gyroscope reading?`
                : 'Which iPhone should Rex ask for one gyroscope reading?',
              detail: `Agent: ${agent}\nWorkspace: ${workspace}\n\n` +
                (onePhone ? '' : 'Phones are listed in pairing order.\n\n') +
                'Open Privacy & Capabilities on the iPhone and tap Check for requests from Rex. The iPhone asks separately before sharing. Keep this window open while you wait.',
              buttons: ['Cancel', ...(onePhone ? ['Request reading'] : phones.map((phone, index) =>
                `${index + 1}. ${process.platform === 'win32' ? phone.replaceAll('&', '&&') : phone}`
              ))],
              defaultId: 0, cancelId: 0, noLink: onePhone,
              signal: controller.signal
            })
            return Number.isInteger(response) && response > 0 && response <= phones.length &&
              visitAlive(event) && !controller.signal.aborted ? response - 1 : undefined
          } finally {
            visit.reviewing = false
          }
        })
      return reply && currentSender(event) && !controller.signal.aborted ? { status: 'ready', reply } : UNAVAILABLE
    } catch {
      return UNAVAILABLE
    } finally {
      controller.abort()
      active = undefined
    }
  })
  ipcMain.handle(REVIEW_CHANNEL, async (event, id: unknown): Promise<DesktopSuggestionReview> => {
    if (active || !currentSender(event) || typeof id !== 'string' || !UUID.test(id)) return UNAVAILABLE
    return request<DesktopSuggestionReview>(event, id, REVIEW_CHANNEL, {}, (result) => {
      const items: unknown = result.items
      if (result.status !== 'ready' || !Array.isArray(items) || items.length > 5 ||
        !items.every((item): item is string => typeof item === 'string' && item.length > 0 && item.length <= 1024)) {
        return UNAVAILABLE
      }
      return { status: 'ready', items }
    })
  })
  ipcMain.handle(PREVIEW_CHANNEL, async (event, id: unknown): Promise<TurnDiagnosticPreview> => {
    if (active || !currentSender(event) || typeof id !== 'string' || !UUID.test(id)) return UNAVAILABLE
    dropHeld()
    return request<TurnDiagnosticPreview>(event, id, PREVIEW_CHANNEL, {}, (result) => {
      const preview = result.status === 'ready' ? projectCorePreview(result.preview) : undefined
      if (!preview) return UNAVAILABLE
      if (preview.trace) hold(id, preview.trace)
      return { status: 'ready', enabled: preview.enabled, trace: preview.trace }
    })
  })
  ipcMain.handle(EXPORT_CHANNEL, async (event, id: unknown): Promise<TurnDiagnosticExport> => {
    if (active || !currentSender(event) || typeof id !== 'string' || !UUID.test(id)) return UNAVAILABLE
    const current = held
    if (!current || current.id !== id) return UNAVAILABLE
    const trace = current.trace
    if (!trace || Date.now() > current.expiresAt) {
      dropHeld()
      return { status: 'expired' }
    }
    const controller = new AbortController()
    active = { id, channel: EXPORT_CHANNEL, controller, reviewing: true }
    // Hide, close, navigation and cancel abort the review; a dialog's own blur does not.
    const stillCurrent = (): boolean => visitAlive(event) && !controller.signal.aborted && held === current
    try {
      const { response } = await dialog.showMessageBox(window, {
        type: 'question', title: 'Save turn diagnostic',
        message: 'Save this turn diagnostic to a file?',
        detail: `Outcome: ${trace.outcome}\n` +
          `Stage where it was observed: ${trace.failingStage ?? 'none'}\n` +
          `Events: ${trace.events.length}${trace.truncated ? ' (timeline truncated)' : ''}\n\n` +
          'The file holds stage names, timings and outcome codes from the in-memory turn recorder in Rex. ' +
          'It contains no messages, transcripts, replies, names or account details. You choose where it is saved.',
        buttons: ['Cancel', 'Choose where to save'], defaultId: 0, cancelId: 0, noLink: true,
        signal: controller.signal
      })
      if (!stillCurrent()) return UNAVAILABLE
      if (response !== 1) return { status: 'cancelled' }
      const stamp = new Date().toISOString().slice(0, 19).replace(/[-:]/g, '').replace('T', '-')
      const chosen = await dialog.showSaveDialog(window, {
        title: 'Save turn diagnostic', defaultPath: `askrex-turn-diagnostic-${stamp}.json`,
        filters: [{ name: 'JSON', extensions: ['json'] }],
        properties: ['showOverwriteConfirmation', 'createDirectory']
      })
      if (!stillCurrent()) return UNAVAILABLE
      if (chosen.canceled || !chosen.filePath) return { status: 'cancelled' }
      // The owner approved both dialogs, so a completed write is reported truthfully even if
      // the window changes while it runs; a renderer that has left ignores the result.
      const written = await writeVerified(chosen.filePath, exportDocument(trace, new Date()))
      if (!written) return UNAVAILABLE
      if (written.status === 'saved' && held === current) dropHeld()
      return written
    } catch {
      return UNAVAILABLE
    } finally {
      controller.abort()
      active = undefined
      // Blur was deferred while the dialogs were open. If focus does not return, end the visit.
      setTimeout(() => {
        if (!active && !window.isDestroyed() && !window.isFocused()) retire()
      }, FOCUS_RETURN_GRACE_MS)
    }
  })
  ipcMain.handle(CANCEL_DIAGNOSTICS_CHANNEL, (event, id: unknown): void => {
    // Cancelling only discards state, so an unfocused main frame may still retire its own visit.
    if (event.sender !== contents || event.senderFrame !== contents.mainFrame) return
    if (held?.id === id) dropHeld()
    if (active && [PREVIEW_CHANNEL, EXPORT_CHANNEL].includes(active.channel) && active.id === id) retire()
  })
  ipcMain.handle(CANCEL_CHANNEL, (event, id: unknown): void => {
    if (currentSender(event) && active && [RUN_CHANNEL, MOTION_CHANNEL].includes(active.channel) && active.id === id) retire()
  })
  ipcMain.handle(CANCEL_PLAN_CHANNEL, (event, id: unknown): void => {
    // A frame may retire its own request while switching away or showing the native dialog.
    if (visitAlive(event) && active?.channel === PLAN_CHANNEL && active.id === id) retire()
  })
  ipcMain.handle(CANCEL_REVIEW_CHANNEL, (event, id: unknown): void => {
    if (currentSender(event) && active?.channel === REVIEW_CHANNEL && active.id === id) retire()
  })
}

type PlanPreview = { message: string; detail: string }

function planPreview(value: unknown): PlanPreview | undefined {
  if (typeof value !== 'string' || !value || Array.from(value).length > 2048 ||
    /[\p{Cc}\p{Cf}\p{Cs}\p{Zl}\p{Zp}]/u.test(value)) return undefined
  const parsed = JSON.parse(value)
  if (!parsed || typeof parsed !== 'object' ||
    !parsed.arguments || typeof parsed.arguments !== 'object' || Array.isArray(parsed.arguments) ||
    !['read', 'mutation'].includes(parsed.operation) ||
    typeof parsed.step !== 'string' || !/^[a-z][a-z0-9_]{0,31}$/.test(parsed.step) ||
    typeof parsed.tool !== 'string' || !parsed.tool || parsed.tool.length > 128) return undefined
  // Keep the exact serialized values, including integers outside JavaScript's safe range.
  const level = parsed.arguments.level
  if (parsed.tool !== 'set_volume') {
    if (Object.keys(parsed).length !== 4) return undefined
    return { message: 'Allow this exact plan step?', detail: value }
  }
  const success = parsed.success
  if (Object.keys(parsed).length !== 5 || parsed.operation !== 'mutation' ||
    Object.keys(parsed.arguments).length !== 1 || !Number.isInteger(level) || level < 0 || level > 100 ||
    !success || typeof success !== 'object' || Array.isArray(success) || Object.keys(success).length !== 4 ||
    success.target !== 'windows_default_audio_output' || success.expected_percent !== level ||
    success.evidence !== 'independent_windows_readback' || success.readback_timeout_seconds !== 10) return undefined
  return {
    message: `Set the default Windows audio output to ${level}%?`,
    detail: `A separate Windows read must report ${level}% within ${success.readback_timeout_seconds} seconds for Rex to verify it.\n\n${value}`
  }
}

function invokePlanBridge(
  payload: Record<string, unknown>, signal: AbortSignal, confirm: (preview: PlanPreview) => Promise<boolean>
): Promise<string | undefined> {
  return new Promise((resolve) => {
    let state: 'initial' | 'reviewing' | 'decided' | 'terminal' = 'initial'
    let buffer = ''
    let reply: string | undefined
    let killTimer: ReturnType<typeof setTimeout> | undefined
    let finished = false
    const child = execFile(resolvePythonCommand(), [resolveBridgePath('rex_desktop_agent_bridge.py'), '--typed-plan'], {
      ...bridgeSpawnOptions(), timeout: 440_000, windowsHide: true, maxBuffer: 32 * 1024
    }, (error) => {
      finished = true
      signal.removeEventListener('abort', stop)
      clearTimeout(killTimer)
      resolve(!error && !signal.aborted && !killTimer && state === 'terminal' && !buffer ? reply : undefined)
    })
    const stop = (): void => {
      if (finished || killTimer) return
      child.stdin?.end()
      killTimer = setTimeout(() => child.kill(), 2000)
    }
    const input = child.stdin
    if (!input || !child.stdout) {
      child.kill()
      return
    }
    input.on('error', stop)
    child.stdout.setEncoding('utf8').on('data', (chunk: string) => {
      if (killTimer || finished || signal.aborted) return
      buffer += chunk
      if (state === 'reviewing' || state === 'terminal' || buffer.length > 16 * 1024) { stop(); return }
      const newline = buffer.indexOf('\n')
      if (newline < 0) return
      try {
        const frame = JSON.parse(buffer.slice(0, newline))
        buffer = buffer.slice(newline + 1)
        if (buffer || !frame || typeof frame !== 'object' || Object.keys(frame).length !== 2) { stop(); return }
        if (frame.status === 'ready' && typeof frame.reply === 'string' &&
          frame.reply.length > 0 && frame.reply.length <= 8192) {
          state = 'terminal'
          reply = frame.reply
          return
        }
        const preview = state === 'initial' && frame.status === 'preview' ? planPreview(frame.preview) : undefined
        if (!preview) { stop(); return }
        state = 'reviewing'
        void confirm(preview).then((allowed) => {
          if (finished || signal.aborted || killTimer) return
          state = 'decided'
          input.write(allowed === true ? 'confirm\n' : 'decline\n')
        }, stop)
      } catch {
        stop()
      }
    })
    signal.addEventListener('abort', stop, { once: true })
    if (signal.aborted) stop()
    else input.write(JSON.stringify(payload) + '\n')
  })
}

function invokeMotionBridge(
  payload: Record<string, unknown>, signal: AbortSignal, choose: (phones: string[]) => Promise<number | undefined>
): Promise<string | undefined> {
  return new Promise((resolve) => {
    let state: 'preview' | 'reviewing' | 'confirmed' = 'preview'
    let buffer = ''
    const child = execFile(resolvePythonCommand(), [resolveBridgePath('rex_desktop_agent_bridge.py'), '--request-motion'], {
      ...bridgeSpawnOptions(), timeout: 260_000, windowsHide: true, maxBuffer: 32 * 1024
    }, (error, stdout) => {
      signal.removeEventListener('abort', stop)
      clearTimeout(killTimer)
      if (!error && !signal.aborted && state === 'confirmed') {
        try {
          const lines = stdout.trimEnd().split('\n')
          const result = lines.length === 2 ? JSON.parse(lines[1]) as Record<string, unknown> : undefined
          if (result?.status === 'ready' && typeof result.reply === 'string' && result.reply.length <= 4096) {
            resolve(result.reply)
            return
          }
        } catch {
          // Keep private responses out of diagnostics.
        }
      }
      resolve(undefined)
    })
    let killTimer: ReturnType<typeof setTimeout> | undefined
    const stop = (): void => {
      child.stdin?.end()
      killTimer ??= setTimeout(() => child.kill(), 2000)
    }
    const input = child.stdin
    if (!input || !child.stdout) {
      child.kill()
      return
    }
    input.on('error', stop)
    child.stdout.setEncoding('utf8').on('data', (chunk: string) => {
      if (state === 'confirmed') return
      if (state !== 'preview') { stop(); return }
      buffer += chunk
      if (buffer.length > 4096) { stop(); return }
      if (!buffer.includes('\n')) return
      state = 'reviewing'
      try {
        const frame = JSON.parse(buffer)
        const phones: unknown = frame?.preview?.phones
        if (frame?.status !== 'preview' || !Array.isArray(phones) || phones.length === 0 ||
          phones.length > MAX_MOTION_PHONES || !phones.every((phone): phone is string =>
            typeof phone === 'string' && phone.length > 0 && phone.length <= 288 &&
            !/[\p{Cc}\p{Cf}\p{Zl}\p{Zp}]/u.test(phone))) { stop(); return }
        void choose(phones).then((index) => {
          if (index === undefined || signal.aborted || killTimer) { stop(); return }
          state = 'confirmed'
          input.write(`${index}\n`)
        }, stop)
      } catch {
        stop()
      }
    })
    signal.addEventListener('abort', stop, { once: true })
    if (signal.aborted) stop()
    else input.write(JSON.stringify(payload) + '\n')
  })
}

function invokeBridge(
  payload: Record<string, unknown>, signal: AbortSignal, command: string | undefined
): Promise<Record<string, unknown> | undefined> {
  return new Promise((resolve) => {
    let killTimer: ReturnType<typeof setTimeout> | undefined
    const args = [resolveBridgePath('rex_desktop_agent_bridge.py')]
    if (command) args.push(command)
    const child = execFile(resolvePythonCommand(), args, {
      ...bridgeSpawnOptions(), timeout: command ? 18_000 : 196_000, windowsHide: true, maxBuffer: 32 * 1024
    }, (error, stdout) => {
      signal.removeEventListener('abort', stop)
      clearTimeout(killTimer)
      if (!error && !signal.aborted) {
        try {
          const response = JSON.parse(stdout)
          if (response && typeof response === 'object' && !Array.isArray(response)) {
            resolve(response)
            return
          }
        } catch {
          // Keep private bridge output out of diagnostics.
        }
      }
      resolve(undefined)
    })
    const stop = (): void => {
      child.stdin?.end()
      killTimer = setTimeout(() => child.kill(), 2000)
    }
    const input = child.stdin
    if (!input) {
      child.kill()
      return
    }
    input.on('error', () => child.kill())
    signal.addEventListener('abort', stop, { once: true })
    if (signal.aborted) stop()
    else input.write(JSON.stringify(payload) + '\n')
  })
}
