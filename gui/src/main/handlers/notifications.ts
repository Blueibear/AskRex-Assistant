import { ipcMain } from 'electron'
import type { BrowserWindow, IpcMainInvokeEvent } from 'electron'
import { spawn } from 'child_process'
import type { GuiNotification } from '../../types/ipc'
import { bridgeSpawnOptions, resolveBridgePath, resolvePythonCommand } from '../bridgeResolver'
import { privateSessionPayload, type ElectronSessionIdentity } from '../sessionIdentity'
import { isTrustedRendererUrl } from '../window'

/**
 * Desktop notification inbox.
 *
 * Every read and write goes to the canonical owner-scoped NotificationStore
 * through rex_notifications_bridge.py, using the authenticated Electron
 * session user. There is no sample, seeded or in-memory inbox: a failed read
 * rejects so the page can show that notifications are unavailable instead of
 * an empty or invented list. Records carry no action URLs because no
 * notification action protocol exists yet.
 */

const BRIDGE_TIMEOUT_MS = 15_000
const UNAVAILABLE = 'Notifications are unavailable.'
const WRONG_WINDOW = 'Notifications require the current AskRex window.'

type BridgeResponse = Record<string, unknown> & { ok?: unknown; error?: unknown; code?: unknown }

export function callNotificationsBridge(
  session: ElectronSessionIdentity,
  payload: Record<string, unknown>
): Promise<BridgeResponse> {
  return new Promise((resolve) => {
    const py = spawn(resolvePythonCommand(), [resolveBridgePath('rex_notifications_bridge.py')], {
      ...bridgeSpawnOptions(),
      stdio: ['pipe', 'pipe', 'pipe'],
      windowsHide: true
    })
    let stdout = ''
    let settled = false
    const finish = (value: BridgeResponse): void => {
      if (settled) return
      settled = true
      clearTimeout(timer)
      resolve(value)
    }
    const timer = setTimeout(() => {
      py.kill()
      finish({ ok: false, code: 'unavailable', error: UNAVAILABLE })
    }, BRIDGE_TIMEOUT_MS)
    py.stdout.on('data', (chunk: Buffer) => {
      stdout += chunk.toString()
    })
    // stderr is drained but never forwarded: it is diagnostic only.
    py.stderr.on('data', () => undefined)
    py.on('error', () => finish({ ok: false, code: 'unavailable', error: UNAVAILABLE }))
    py.on('close', () => {
      try {
        const parsed = JSON.parse(stdout.trim()) as unknown
        if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
          finish(parsed as BridgeResponse)
          return
        }
      } catch {
        // fall through to the content-free failure below
      }
      finish({ ok: false, code: 'unavailable', error: UNAVAILABLE })
    })
    py.stdin.write(JSON.stringify(privateSessionPayload(session, payload)))
    py.stdin.end()
  })
}

const PRIORITIES = new Set(['low', 'medium', 'high', 'critical'])
const CHANNELS = new Set(['desktop', 'digest', 'sms', 'email', 'inbox'])
const OPTIONAL_TIMES = ['delivered_at', 'read_at', 'escalation_due_at'] as const

/** Accept only the canonical inbox fields; anything malformed is rejected. */
export function parseNotification(raw: unknown): GuiNotification | null {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null
  const value = raw as Record<string, unknown>
  const text = (key: string): string | null => (typeof value[key] === 'string' ? (value[key] as string) : null)
  const id = text('id')
  const title = text('title')
  const body = text('body')
  const source = text('source')
  const priority = text('priority')
  const channel = text('channel')
  const createdAt = text('created_at')
  if (
    !id || title === null || body === null || source === null || !createdAt ||
    !priority || !PRIORITIES.has(priority) || !channel || !CHANNELS.has(channel) ||
    typeof value.digest_eligible !== 'boolean' || typeof value.quiet_hours_exempt !== 'boolean' ||
    Number.isNaN(Date.parse(createdAt))
  ) {
    return null
  }
  const parsed: GuiNotification = {
    id,
    title,
    body,
    source,
    priority: priority as GuiNotification['priority'],
    channel: channel as GuiNotification['channel'],
    digest_eligible: value.digest_eligible,
    quiet_hours_exempt: value.quiet_hours_exempt,
    created_at: createdAt
  }
  for (const key of OPTIONAL_TIMES) {
    const time = value[key]
    if (time === undefined) continue
    if (typeof time !== 'string' || Number.isNaN(Date.parse(time))) return null
    parsed[key] = time
  }
  return parsed
}

function failure(result: BridgeResponse): Error {
  return new Error(typeof result.error === 'string' ? result.error : UNAVAILABLE)
}

export function registerNotificationHandlers(
  mainWindow: BrowserWindow | null,
  session: ElectronSessionIdentity
): void {
  let documentRevision = 0
  const contents = mainWindow?.webContents
  contents?.on('did-start-navigation', (details) => {
    if (details.isMainFrame && !details.isSameDocument) documentRevision += 1
  })
  contents?.on('render-process-gone', () => { documentRevision += 1 })

  const currentSender = (event: IpcMainInvokeEvent): boolean => {
    if (!mainWindow || mainWindow.isDestroyed() || !contents || contents.isDestroyed()) return false
    const frame = event.senderFrame
    return event.sender === contents && !!frame && frame === contents.mainFrame &&
      isTrustedRendererUrl(frame.url)
  }

  function handle<Args extends unknown[], Result>(
    channel: string,
    run: (...args: Args) => Promise<Result>
  ): void {
    ipcMain.handle(channel, async (event, ...args: Args): Promise<Result> => {
      const origin = documentRevision
      const requireCurrentDocument = (): void => {
        if (origin !== documentRevision || !currentSender(event)) throw new Error(WRONG_WINDOW)
      }
      requireCurrentDocument()
      let result: Result
      try {
        result = await run(...args)
      } catch (error) {
        requireCurrentDocument()
        throw error
      }
      requireCurrentDocument()
      return result
    })
  }

  handle('rex:getNotifications', async (): Promise<GuiNotification[]> => {
    const result = await callNotificationsBridge(session, { command: 'list' })
    if (result.ok !== true || !Array.isArray(result.notifications)) throw failure(result)
    const items = result.notifications.map(parseNotification)
    if (items.some((item) => item === null)) throw new Error(UNAVAILABLE)
    return items as GuiNotification[]
  })

  const markRead = async (id: unknown): Promise<GuiNotification> => {
    if (typeof id !== 'string' || id.length === 0 || id.length > 128) {
      throw new Error('Notification not found.')
    }
    const result = await callNotificationsBridge(session, { command: 'mark_read', id })
    const notification = result.ok === true ? parseNotification(result.notification) : null
    if (!notification || notification.id !== id || !notification.read_at) throw failure(result)
    return notification
  }

  // Both return the stored record after readback. The canonical inbox has no
  // separate dismissed state, so dismissing records the owner's read.
  handle('rex:markNotificationRead', markRead)
  handle('rex:dismissNotification', markRead)

  // One bridge process marks a bounded set; only read-back records return.
  handle('rex:markNotificationsRead', async (ids: unknown): Promise<GuiNotification[]> => {
    if (!Array.isArray(ids) || ids.length === 0 || ids.length > 200 ||
      ids.some((id) => typeof id !== 'string' || id.length === 0 || id.length > 128) ||
      new Set(ids).size !== ids.length) {
      throw new Error('Choose up to 200 notifications.')
    }
    const result = await callNotificationsBridge(session, { command: 'mark_read_many', ids })
    if (result.ok !== true || !Array.isArray(result.notifications)) throw failure(result)
    const requested = new Set(ids as string[])
    const confirmed = result.notifications.map(parseNotification)
    if (confirmed.some((item) => !item || !item.read_at || !requested.has(item.id))) {
      throw new Error(UNAVAILABLE)
    }
    return confirmed as GuiNotification[]
  })

  handle('rex:getUnreadNotificationCount', async (): Promise<number> => {
    const result = await callNotificationsBridge(session, { command: 'unread_count' })
    const count = result.count
    if (result.ok !== true || typeof count !== 'number' || !Number.isInteger(count) || count < 0) {
      throw failure(result)
    }
    return count
  })
}
