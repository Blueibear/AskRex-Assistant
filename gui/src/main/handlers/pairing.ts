import { BrowserWindow, dialog, ipcMain, type IpcMainInvokeEvent } from 'electron'
import { spawnSync } from 'child_process'
import { bridgeSpawnOptions, resolveBridgePath, resolvePythonCommand } from '../bridgeResolver'
import { privateSessionPayload, type ElectronSessionIdentity } from '../sessionIdentity'
import type { PendingPresenceEnrollment } from '../../types/ipc'

interface PairingBridgeResponse {
  ok: boolean
  error?: string
  error_code?: string
  challenge?: Record<string, unknown>
  requests?: Array<Record<string, unknown>>
  devices?: Array<Record<string, unknown>>
  enrollments?: PendingPresenceEnrollment[]
  desktop_id?: string
  grant?: Record<string, unknown>
  revoked?: boolean
}

function callPairingBridge(
  session: ElectronSessionIdentity,
  payload: Record<string, unknown>
): PairingBridgeResponse {
  try {
    const result = spawnSync(
      resolvePythonCommand(),
      [resolveBridgePath('rex_pairing_bridge.py')],
      {
        ...bridgeSpawnOptions(),
        input: JSON.stringify(
          privateSessionPayload(session, {
            ...payload,
            approver: session.userId
          })
        ),
        encoding: 'utf8',
        timeout: 10_000,
        windowsHide: true
      }
    )
    if (result.status !== 0) {
      return { ok: false, error: 'Pairing service could not complete the request.' }
    }
    const parsed = JSON.parse((result.stdout || '').trim()) as PairingBridgeResponse
    if (!parsed.ok) {
      return {
        ok: false,
        error: parsed.error_code === 'gateway_setup_required'
          ? 'Set up and start the private mobile gateway on this desktop, then try again.'
          : 'Pairing operation failed.'
      }
    }
    return parsed
  } catch {
    return { ok: false, error: 'Pairing service is unavailable.' }
  }
}

export function registerPairingHandlers(session: ElectronSessionIdentity): void {
  ipcMain.handle('rex:createPairingChallenge', (_event, scopes: string[]) =>
    callPairingBridge(session, { action: 'create_challenge', scopes })
  )
  ipcMain.handle('rex:listPendingPairings', () =>
    callPairingBridge(session, { action: 'list_pending' })
  )
  ipcMain.handle('rex:approvePairing', (_event, requestId: string) =>
    callPairingBridge(session, { action: 'approve', request_id: requestId })
  )
  ipcMain.handle('rex:denyPairing', (_event, requestId: string) =>
    callPairingBridge(session, { action: 'deny', request_id: requestId })
  )
  ipcMain.handle('rex:listPairedDevices', () =>
    callPairingBridge(session, { action: 'list_devices' })
  )
  ipcMain.handle('rex:revokePairedDevice', (_event, deviceId: string) =>
    callPairingBridge(session, { action: 'revoke', device_id: deviceId })
  )

  let presenceDialogOpen = false
  const decidePresence = async (
    event: IpcMainInvokeEvent,
    enrollmentId: unknown,
    approve: boolean
  ): Promise<PairingBridgeResponse> => {
    const window = BrowserWindow.fromWebContents(event.sender)
    if (!window || !event.senderFrame || event.senderFrame !== event.sender.mainFrame ||
        typeof enrollmentId !== 'string' || presenceDialogOpen) {
      return { ok: false, error: 'This approval request cannot be reviewed.' }
    }
    const pending = callPairingBridge(session, { action: 'list_presence_enrollments' })
    const enrollment = pending.enrollments?.find((item) => item.enrollment_id === enrollmentId)
    if (!pending.ok || !enrollment || !/^[0-9a-f]{64}$/.test(enrollment.presence_key_id)) {
      return { ok: false, error: 'This approval request is no longer available.' }
    }

    presenceDialogOpen = true
    try {
      const decision = approve ? 'Approve' : 'Deny'
      const code = enrollment.presence_key_id.slice(0, 12)
      const { response } = await dialog.showMessageBox(window, {
        type: 'question',
        title: 'AskRex mobile approvals',
        message: `${decision} mobile approval setup?`,
        detail: approve
          ? `Only approve if you requested setup on your iPhone and its code matches ${code}.`
          : `This will deny the setup request with code ${code}.`,
        buttons: ['Cancel', decision],
        defaultId: 0,
        cancelId: 0
      })
      if (response !== 1 || window.isDestroyed()) return { ok: true }
      return callPairingBridge(session, {
        action: approve ? 'approve_presence_enrollment' : 'deny_presence_enrollment',
        enrollment_id: enrollmentId
      })
    } catch {
      return { ok: false, error: 'The desktop could not confirm the approval decision.' }
    } finally {
      presenceDialogOpen = false
    }
  }
  ipcMain.handle('rex:approvePresenceEnrollment', (event, enrollmentId: unknown) =>
    decidePresence(event, enrollmentId, true)
  )
  ipcMain.handle('rex:denyPresenceEnrollment', (event, enrollmentId: unknown) =>
    decidePresence(event, enrollmentId, false)
  )
}
