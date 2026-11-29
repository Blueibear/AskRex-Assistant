import { execFile } from 'node:child_process'
import { app, ipcMain, type BrowserWindow, type IpcMainInvokeEvent } from 'electron'
import { bridgeSpawnOptions, resolveBridgePath, resolvePythonCommand } from '../bridgeResolver'
import { privateSessionPayload, type ElectronSessionIdentity } from '../sessionIdentity'
import { isTrustedRendererUrl } from '../window'
import type { DesktopAgentResult, DesktopSuggestionReview } from '../../types/ipc'

const RUN_CHANNEL = 'rex:runDesktopAgent'
const CANCEL_CHANNEL = 'rex:cancelDesktopAgent'
const REVIEW_CHANNEL = 'rex:reviewDesktopSuggestions'
const CANCEL_REVIEW_CHANNEL = 'rex:cancelDesktopSuggestionReview'
const UUID = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/
const IDENTIFIER = /^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$/
const UNAVAILABLE = { status: 'unavailable' } as const

export function registerDesktopAgentHandlers(window: BrowserWindow, session: ElectronSessionIdentity): void {
  const contents = window.webContents
  let active: { id: string; channel: string; controller: AbortController } | undefined
  const currentSender = (event: IpcMainInvokeEvent): boolean =>
    !window.isDestroyed() && window.isVisible() && window.isFocused() && !contents.isDestroyed() &&
    event.sender === contents && event.senderFrame === contents.mainFrame &&
    !!event.senderFrame && isTrustedRendererUrl(event.senderFrame.url)
  const retire = (): void => { active?.controller.abort() }

  window.on('blur', retire)
  window.on('hide', retire)
  window.on('close', retire)
  contents.on('did-start-navigation', (details) => { if (details.isMainFrame) retire() })
  contents.on('render-process-gone', retire)
  app.on('before-quit', retire)
  window.once('closed', () => {
    retire()
    app.removeListener('before-quit', retire)
    ipcMain.removeHandler(RUN_CHANNEL)
    ipcMain.removeHandler(CANCEL_CHANNEL)
    ipcMain.removeHandler(REVIEW_CHANNEL)
    ipcMain.removeHandler(CANCEL_REVIEW_CHANNEL)
  })

  async function request<T>(
    event: IpcMainInvokeEvent, id: string, channel: string, payload: Record<string, unknown>,
    project: (result: Record<string, unknown>) => T | typeof UNAVAILABLE
  ): Promise<T | typeof UNAVAILABLE> {
    const controller = new AbortController()
    active = { id, channel, controller }
    try {
      const result = await invokeBridge(
        privateSessionPayload(session, payload), controller.signal, channel === REVIEW_CHANNEL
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
  ipcMain.handle(CANCEL_CHANNEL, (event, id: unknown): void => {
    if (currentSender(event) && active?.channel === RUN_CHANNEL && active.id === id) retire()
  })
  ipcMain.handle(CANCEL_REVIEW_CHANNEL, (event, id: unknown): void => {
    if (currentSender(event) && active?.channel === REVIEW_CHANNEL && active.id === id) retire()
  })
}

function invokeBridge(
  payload: Record<string, unknown>, signal: AbortSignal, review: boolean
): Promise<Record<string, unknown> | undefined> {
  return new Promise((resolve) => {
    let killTimer: ReturnType<typeof setTimeout> | undefined
    const args = [resolveBridgePath('rex_desktop_agent_bridge.py')]
    if (review) args.push('--review-suggestions')
    const child = execFile(resolvePythonCommand(), args, {
      ...bridgeSpawnOptions(), timeout: review ? 18_000 : 196_000, windowsHide: true, maxBuffer: 32 * 1024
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
