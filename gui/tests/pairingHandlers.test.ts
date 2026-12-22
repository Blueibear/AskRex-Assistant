import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { ElectronSessionIdentity } from '../src/main/sessionIdentity'

const { registeredHandlers, mockHandle } = vi.hoisted(() => {
  const registeredHandlers = new Map<string, (...args: unknown[]) => unknown>()
  const mockHandle = vi.fn((channel: string, fn: (...args: unknown[]) => unknown) => {
    registeredHandlers.set(channel, fn)
  })
  return { registeredHandlers, mockHandle }
})

const { mockSpawnSync, showMessageBox, fromWebContents } = vi.hoisted(() => ({
  mockSpawnSync: vi.fn(),
  showMessageBox: vi.fn(),
  fromWebContents: vi.fn()
}))
vi.mock('electron', () => ({
  ipcMain: { handle: mockHandle },
  BrowserWindow: { fromWebContents },
  dialog: { showMessageBox }
}))
vi.mock('child_process', () => ({ spawnSync: mockSpawnSync }))
vi.mock('../src/main/bridgeResolver', () => ({
  resolvePythonCommand: () => 'python',
  resolveBridgePath: (name: string) => `/bridge/${name}`,
  bridgeSpawnOptions: () => ({ cwd: '/runtime', env: { SAFE: '1' } })
}))

import { registerPairingHandlers } from '../src/main/handlers/pairing'

const session: ElectronSessionIdentity = {
  userId: 'alice',
  sessionId: 'session-1',
  authentication: 'local-os-session'
}

async function invoke(channel: string, ...args: unknown[]): Promise<unknown> {
  const handler = registeredHandlers.get(channel)
  if (!handler) throw new Error(`No handler registered for ${channel}`)
  return handler({ sender: { mainFrame: frame }, senderFrame: frame }, ...args)
}

const frame = {}
const enrollment = { enrollment_id: 'enrollment-1', presence_key_id: 'a'.repeat(64) }

describe('desktop pairing IPC authority', () => {
  beforeEach(() => {
    registeredHandlers.clear()
    mockSpawnSync.mockReset().mockReturnValue({
      status: 0,
      stdout: JSON.stringify({ ok: true, requests: [] }),
      stderr: ''
    })
    showMessageBox.mockReset().mockResolvedValue({ response: 0 })
    fromWebContents.mockReset().mockReturnValue({ isDestroyed: () => false })
    registerPairingHandlers(session)
  })

  it('registers only desktop authority operations', () => {
    expect([...registeredHandlers.keys()].sort()).toEqual([
      'rex:approvePairing',
      'rex:approvePresenceEnrollment',
      'rex:createPairingChallenge',
      'rex:denyPairing',
      'rex:denyPresenceEnrollment',
      'rex:listPairedDevices',
      'rex:listPendingPairings',
      'rex:revokePairedDevice'
    ])
  })

  it('binds challenge creation to the private AskRex session and approver identity', async () => {
    await invoke('rex:createPairingChallenge', ['chat.send', 'voice.use', 'audit.read'])
    expect(mockSpawnSync).toHaveBeenCalledTimes(1)
    const [python, args, options] = mockSpawnSync.mock.calls[0]
    expect(python).toBe('python')
    expect(args).toEqual(['/bridge/rex_pairing_bridge.py'])
    const payload = JSON.parse(options.input)
    expect(payload).toMatchObject({
      action: 'create_challenge',
      scopes: ['chat.send', 'voice.use', 'audit.read'],
      user: 'alice',
      session_id: 'session-1',
      data_scope: 'private',
      approver: 'alice'
    })
  })

  it('never forwards bridge stderr or raw exceptions to the renderer', async () => {
    mockSpawnSync.mockReturnValueOnce({
      status: 1,
      stdout: '',
      stderr: 'C:\\Users\\alice\\vault.db token=secret-internal-marker'
    })
    const failed = await invoke('rex:listPendingPairings') as { error?: string }
    expect(failed).toEqual({
      ok: false,
      error: 'Pairing service could not complete the request.'
    })
    expect(JSON.stringify(failed)).not.toContain('secret-internal-marker')

    mockSpawnSync.mockImplementationOnce(() => {
      throw new Error('private-path-marker')
    })
    const unavailable = await invoke('rex:listPairedDevices') as { error?: string }
    expect(unavailable).toEqual({ ok: false, error: 'Pairing service is unavailable.' })
    expect(JSON.stringify(unavailable)).not.toContain('private-path-marker')
  })

  it('shows a fixed setup action when the gateway cannot issue a pairing code', async () => {
    mockSpawnSync.mockReturnValueOnce({
      status: 0,
      stdout: JSON.stringify({
        ok: false,
        error_code: 'gateway_setup_required',
        error: 'private-configuration-marker'
      })
    })
    expect(await invoke('rex:createPairingChallenge', ['chat.send'])).toEqual({
      ok: false,
      error: 'Set up and start the private mobile gateway on this desktop, then try again.'
    })
  })

  it('uses explicit revoke and approval identifiers without accepting client authority fields', async () => {
    await invoke('rex:approvePairing', 'request-1')
    let payload = JSON.parse(mockSpawnSync.mock.calls[0][2].input)
    expect(payload).toMatchObject({ action: 'approve', request_id: 'request-1' })

    await invoke('rex:revokePairedDevice', 'device-1')
    payload = JSON.parse(mockSpawnSync.mock.calls[1][2].input)
    expect(payload).toMatchObject({ action: 'revoke', device_id: 'device-1' })
  })

  it.each([
    ['approvePresenceEnrollment', 'approve_presence_enrollment'],
    ['denyPresenceEnrollment', 'deny_presence_enrollment']
  ])('confirms %s in the native dialog before sending a private decision', async (channel, action) => {
    mockSpawnSync.mockReturnValueOnce({
      status: 0,
      stdout: JSON.stringify({ ok: true, enrollments: [enrollment] })
    })
    showMessageBox.mockImplementationOnce(async (_window, options) => {
      expect(mockSpawnSync).toHaveBeenCalledTimes(1)
      expect(options).toMatchObject({ defaultId: 0, cancelId: 0 })
      expect(options.detail).toContain('aaaaaaaaaaaa')
      return { response: 1 }
    })

    await invoke(`rex:${channel}`, enrollment.enrollment_id, { user: 'other' })
    expect(JSON.parse(mockSpawnSync.mock.calls[1][2].input)).toMatchObject({
      action,
      enrollment_id: enrollment.enrollment_id,
      user: session.userId,
      approver: session.userId,
      session_id: session.sessionId,
      data_scope: 'private'
    })
  })

  it('does not write a decision when the request cannot be found or the owner cancels', async () => {
    await invoke('rex:approvePresenceEnrollment', enrollment.enrollment_id)
    expect(showMessageBox).not.toHaveBeenCalled()

    mockSpawnSync.mockClear().mockReturnValueOnce({
      status: 0,
      stdout: JSON.stringify({ ok: true, enrollments: [enrollment] })
    })
    await invoke('rex:approvePresenceEnrollment', enrollment.enrollment_id)
    expect(showMessageBox).toHaveBeenCalledTimes(1)
    expect(mockSpawnSync).toHaveBeenCalledTimes(1)
  })
})
