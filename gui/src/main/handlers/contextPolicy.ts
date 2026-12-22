import { spawn } from 'child_process'
import { ipcMain, type BrowserWindow, type IpcMainInvokeEvent } from 'electron'
import type { ContextPrivacyResponse } from '../../types/ipc'
import { bridgeSpawnOptions, resolveBridgePath, resolvePythonCommand } from '../bridgeResolver'
import { privateSessionPayload, type ElectronSessionIdentity } from '../sessionIdentity'
import { isTrustedRendererUrl } from '../window'

export function callContextPolicyBridge(
  session: ElectronSessionIdentity,
  payload: Record<string, unknown>
): Promise<ContextPrivacyResponse> {
  return new Promise((resolve) => {
    const scriptPath = resolveBridgePath('rex_context_policy_bridge.py')
    const py = spawn(resolvePythonCommand(), [scriptPath], {
      ...bridgeSpawnOptions(),
      stdio: ['pipe', 'pipe', 'pipe']
    })

    let stdout = ''
    py.stdout.on('data', (chunk: Buffer) => {
      stdout += chunk.toString()
    })

    py.on('close', (code) => {
      try {
        const parsed = JSON.parse(stdout.trim()) as ContextPrivacyResponse
        resolve(code === 0 ? parsed : { ok: false, error: parsed.error ?? 'Privacy request failed' })
      } catch {
        resolve({ ok: false, error: 'Privacy service returned an invalid response.' })
      }
    })

    py.on('error', () => {
      resolve({ ok: false, error: 'Privacy service is unavailable.' })
    })

    const trustedPayload = privateSessionPayload(session, payload)
    trustedPayload.selection_epoch = session.selectionEpoch
    py.stdin.write(JSON.stringify(trustedPayload))
    py.stdin.end()
  })
}

export function registerContextPolicyHandlers(window: BrowserWindow, session: ElectronSessionIdentity): void {
  const contents = window.webContents
  let visit = 0
  const retire = (): void => { visit += 1 }
  contents.on('did-start-navigation', (details) => { if (details.isMainFrame) retire() })
  contents.on('render-process-gone', retire)
  window.on('close', retire)
  let reviewVisit = 0
  window.on('blur', () => { reviewVisit += 1 })
  const currentSender = (event: IpcMainInvokeEvent): boolean =>
    !window.isDestroyed() && !contents.isDestroyed() && event.sender === contents &&
    !!event.senderFrame && event.senderFrame === contents.mainFrame && isTrustedRendererUrl(event.senderFrame.url)
  const unavailable = { ok: false, error: 'Privacy settings require the current AskRex window.' }

  ipcMain.handle('rex:getContextPrivacy', async (event) => {
    if (!currentSender(event)) return unavailable
    const admitted = visit
    const result = await callContextPolicyBridge(session, { command: 'get_state' })
    return admitted === visit && currentSender(event) ? result : unavailable
  })
  ipcMain.handle('rex:reviewDreamingConflicts', async (event) => {
    if (!currentSender(event) || !window.isFocused()) return unavailable
    const admitted = visit
    const focused = reviewVisit
    const result = await callContextPolicyBridge(session, { command: 'review_dreaming_conflicts' })
    return admitted === visit && focused === reviewVisit && currentSender(event) && window.isFocused()
      ? result : unavailable
  })
  ipcMain.handle(
    'rex:updateContextPrivacy',
    async (event, command: string, payload: Record<string, unknown>) => {
      if (command === 'review_dreaming_conflicts' || !currentSender(event) || !window.isFocused()) {
        return unavailable
      }
      const admitted = visit
      const result = await callContextPolicyBridge(session, { ...payload, command })
      return admitted === visit && currentSender(event) ? result : unavailable
    }
  )
}
