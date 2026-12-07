import { EventEmitter } from 'node:events'
import { PassThrough } from 'node:stream'
import type { BrowserWindow } from 'electron'
import { beforeEach, describe, expect, it, vi } from 'vitest'

const { app, handlers, openExternal, showMessageBox, spawn } = vi.hoisted(() => ({
  app: { on: vi.fn(), removeListener: vi.fn() },
  handlers: new Map<string, (...args: unknown[]) => Promise<unknown> | void>(),
  openExternal: vi.fn(),
  showMessageBox: vi.fn(),
  spawn: vi.fn()
}))

vi.mock('electron', () => ({
  app,
  ipcMain: { handle: handlers.set.bind(handlers), removeHandler: handlers.delete.bind(handlers) },
  dialog: { showMessageBox },
  shell: { openExternal }
}))
vi.mock('node:child_process', () => ({ spawn }))
vi.mock('../src/main/bridgeResolver', () => ({
  bridgeSpawnOptions: () => ({}),
  resolvePythonCommand: () => 'python',
  resolveBridgePath: (name: string) => name
}))
vi.mock('../src/main/window', () => ({
  isTrustedRendererUrl: (url: string) => url === 'file:///AskRex/index.html'
}))

import { registerChatGptPlanHandlers } from '../src/main/handlers/chatGptPlan'

const session = {
  userId: 'owner-a', sessionId: '8993fab2-df86-4ab3-9552-1984b125c89a', authentication: 'local-os-session'
} as const
const id = '69c7fa19-de16-4065-a668-71a54f2bd12d'
const otherId = '2fc2ed35-f5fc-4fd5-b931-043346a56fb0'
const accountId = 'a'.repeat(64)
const authorize = 'https://auth.openai.com/api/accounts/authorize?state=synthetic'

function setup() {
  const frame = { url: 'file:///AskRex/index.html' }
  const contents = Object.assign(new EventEmitter(), { mainFrame: frame, isDestroyed: () => false })
  const window = Object.assign(new EventEmitter(), {
    webContents: contents, isDestroyed: () => false, isVisible: () => true
  })
  const child = Object.assign(new EventEmitter(), {
    stdout: new PassThrough(), stdin: new PassThrough(), kill: vi.fn()
  })
  const input: string[] = []
  child.stdin.on('data', (buffer: Buffer) => input.push(buffer.toString()))
  spawn.mockReturnValue(child)
  registerChatGptPlanHandlers(window as unknown as BrowserWindow, session)
  const sender = { sender: contents, senderFrame: frame }
  return {
    child, contents, window, frame, sender, input,
    request: handlers.get('rex:chatGptPlan')!,
    connect: (event: unknown, requestId: string) => handlers.get('rex:chatGptPlan')!(event, 'connect', requestId),
    cancel: handlers.get('rex:cancelChatGptPlan')!
  }
}

beforeEach(() => {
  vi.resetAllMocks()
  handlers.clear()
  openExternal.mockResolvedValue(undefined)
})

describe('desktop ChatGPT sign-in handoff', () => {
  it('opens only the issuer browser and gives the worker the exact authenticated owner visit', async () => {
    const { child, sender, input, request } = setup()
    await expect(request(sender, 'connect', id, { user: 'owner-b' })).resolves.toEqual({ status: 'failed' })
    expect(spawn).not.toHaveBeenCalled()
    const result = request(sender, 'connect', id)
    expect(JSON.parse(input[0])).toEqual({ user: session.userId, session_id: session.sessionId, data_scope: 'private', action: 'connect' })
    child.stdout.write(JSON.stringify({ kind: 'open', url: authorize }).slice(0, 14))
    child.stdout.write(`${JSON.stringify({ kind: 'open', url: authorize }).slice(14)}\n`)
    await Promise.resolve()
    expect(openExternal).toHaveBeenCalledExactlyOnceWith(authorize)
    expect(input[1]).toBe('opened\n')
    child.stdout.write('{"kind":"result","status":"connected"}\n')
    child.emit('close', 0)
    await expect(result).resolves.toEqual({ status: 'connected' })
  })

  it('refuses another window, untrusted URL and child frame before starting a worker', async () => {
    const { sender, frame, connect } = setup()
    await expect(connect({ ...sender, sender: {} }, id)).resolves.toEqual({ status: 'failed' })
    await expect(connect({ ...sender, senderFrame: { ...frame } }, id)).resolves.toEqual({ status: 'failed' })
    frame.url = 'https://example.invalid/index.html'
    await expect(connect(sender, id)).resolves.toEqual({ status: 'failed' })
    expect(spawn).not.toHaveBeenCalled()
  })

  it('rejects an unexpected destination without handing it to the system browser', async () => {
    const { child, sender, connect } = setup()
    const result = connect(sender, id)
    child.stdout.write('{"kind":"open","url":"https://example.invalid/sign-in?x=1"}\n')
    expect(child.stdin.writableEnded).toBe(true)
    expect(openExternal).not.toHaveBeenCalled()
    child.emit('close', 0)
    await expect(result).resolves.toEqual({ status: 'failed' })
  })

  it('cancels on the owner visit exit and ignores a late browser acknowledgement', async () => {
    const { child, contents, sender, input, connect, cancel } = setup()
    const result = connect(sender, id)
    await expect(connect(sender, otherId)).resolves.toEqual({ status: 'busy' })
    cancel(sender, otherId)
    expect(child.stdin.writableEnded).toBe(false)
    child.stdout.write(`${JSON.stringify({ kind: 'open', url: authorize })}\n`)
    contents.emit('did-start-navigation', { isMainFrame: false })
    expect(child.stdin.writableEnded).toBe(false)
    contents.emit('did-start-navigation', { isMainFrame: true })
    await Promise.resolve()
    expect(child.stdin.writableEnded).toBe(true)
    expect(input).toHaveLength(1)
    child.stdout.write('{"kind":"result","status":"connected"}\n')
    child.emit('close', 0)
    await expect(result).resolves.toEqual({ status: 'cancelled' })
  })

  it.each(['hide', 'close'])('ends the attempt when the window emits %s', async (name) => {
    const { child, window, sender, connect } = setup()
    const result = connect(sender, id)
    window.emit(name)
    expect(child.stdin.writableEnded).toBe(true)
    child.emit('close', 0)
    await expect(result).resolves.toEqual({ status: 'cancelled' })
  })

  it('allows an owner-initiated sign-out to finish locally after the window closes', async () => {
    const { child, window, sender, request, input } = setup()
    const result = request(sender, 'sign_out', id, accountId)
    expect(JSON.parse(input[0]).action).toBe('sign_out')
    expect(JSON.parse(input[0]).account_id).toBe(accountId)
    window.emit('close')
    expect(child.stdin.writableEnded).toBe(false)
    child.stdout.write('{"kind":"result","status":"revocation_unconfirmed"}\n')
    child.emit('close', 0)
    await expect(result).resolves.toEqual({ status: 'revocation_unconfirmed' })
    expect(openExternal).not.toHaveBeenCalled()
  })

  it('rejects sensitive or unknown worker outcomes for a status check', async () => {
    const { child, sender, request } = setup()
    await expect(request(sender, 'unknown', id)).resolves.toEqual({ status: 'failed' })
    expect(spawn).not.toHaveBeenCalled()
    const result = request(sender, 'status', id)
    child.stdout.write('{"kind":"result","status":"synthetic-private-value"}\n')
    child.emit('close', 0)
    await expect(result).resolves.toEqual({ status: 'failed' })
  })

  it.each(['declined', 'timed_out'])('returns the sanitized browser outcome %s', async (status) => {
    const { child, sender, connect } = setup()
    const result = connect(sender, id)
    child.stdout.write(`${JSON.stringify({ kind: 'open', url: authorize })}\n`)
    await Promise.resolve()
    child.stdout.write(`${JSON.stringify({ kind: 'result', status, description: 'synthetic-private-value' })}\n`)
    child.emit('close', 0)
    await expect(result).resolves.toEqual({ status })
  })

  it('returns only the account choices and selected status to the owner window', async () => {
    const { child, sender, request, input } = setup()
    const result = request(sender, 'select', id, accountId)
    expect(JSON.parse(input[0])).toMatchObject({ user: session.userId, account_id: accountId })
    child.stdout.write(`${JSON.stringify({ kind: 'result', status: 'connected', selected: accountId,
      accounts: [{ id: accountId, label: 'Owner', subject: 'synthetic-private-subject' }],
      access_token: 'fake-access'
    })}\n`)
    child.emit('close', 0)
    await expect(result).resolves.toEqual({ status: 'connected', selected: accountId,
      accounts: [{ id: accountId, label: 'Owner' }]
    })
  })

  it('drops a catalog result when the requesting window navigates away', async () => {
    const { child, contents, sender, request } = setup()
    const result = request(sender, 'catalog', id, accountId)
    contents.emit('did-start-navigation', { isMainFrame: true })
    child.stdout.write('{"kind":"result","status":"catalog_ready","models":[]}\n')
    child.emit('close', 0)
    await expect(result).resolves.toEqual({ status: 'cancelled' })
  })

  it('withholds a selection receipt for a different saved account', async () => {
    const { child, sender, request } = setup()
    const result = request(sender, 'select', id, accountId)
    const otherAccount = 'b'.repeat(64)
    child.stdout.write(`${JSON.stringify({ kind: 'result', status: 'connected', selected: otherAccount,
      accounts: [{ id: accountId, label: 'Requested' }, { id: otherAccount, label: 'Different' }]
    })}\n`)
    child.emit('close', 0)
    await expect(result).resolves.toEqual({ status: 'failed' })
  })

  it('withholds account data when the visit ends after the worker exits', async () => {
    const { child, window, sender, request } = setup()
    const result = request(sender, 'status', id)
    child.stdout.write(`${JSON.stringify({ kind: 'result', status: 'connected', selected: accountId,
      accounts: [{ id: accountId, label: 'Fixture owner' }]
    })}\n`)
    child.emit('close', 0)
    window.emit('hide')
    await expect(result).resolves.toEqual({ status: 'cancelled' })
  })

  it('checks the worker confirmed the requested model and projects only catalog metadata', async () => {
    const { child, sender, request, input } = setup()
    const result = request(sender, 'choose_model', id, accountId, 'fixture-model')
    expect(JSON.parse(input[0])).toMatchObject({ account_id: accountId, model_slug: 'fixture-model' })
    child.stdout.write(`${JSON.stringify({ kind: 'result', status: 'model_saved', saved_model: 'fixture-model',
      models: [{ slug: 'fixture-model', name: 'Fixture Model', extra: 'synthetic-private-value' }]
    })}\n`)
    child.emit('close', 0)
    await expect(result).resolves.toEqual({ status: 'model_saved', savedModel: 'fixture-model',
      models: [{ slug: 'fixture-model', name: 'Fixture Model' }]
    })
  })

  it('reviews only the exact original text through the authenticated desktop dialog', async () => {
    const { child, sender, input, request, window } = setup()
    const text = 'Fixture & quote "\n\u202e example'
    showMessageBox.mockResolvedValue({ response: 1 })
    const result = request(sender, 'review_text', id, accountId, 'fixture-model', text)
    expect(JSON.parse(input[0])).toEqual({
      user: session.userId, session_id: session.sessionId, data_scope: 'private',
      action: 'review_text', account_id: accountId, model_slug: 'fixture-model', turn_id: id, text
    })
    child.stdout.write('{"kind":"review"}\n')
    await vi.waitFor(() => expect(input[1]).toBe('reviewed\n'))
    expect(showMessageBox).toHaveBeenCalledExactlyOnceWith(window, expect.objectContaining({
      defaultId: 0,
      cancelId: 0,
      detail: expect.stringContaining('Fixture \\u{26} quote \\"\\n\\u{202e} example')
    }))
    child.stdout.write('{"kind":"result","status":"reviewed_locally","approval":"synthetic-private"}\n')
    child.emit('close', 0)
    await expect(result).resolves.toEqual({ status: 'reviewed_locally' })
    expect(openExternal).not.toHaveBeenCalled()
  })

  it('cannot report success before a native approval', async () => {
    const { child, sender, request } = setup()
    const result = request(sender, 'review_text', id, accountId, 'fixture-model', 'Draft')
    child.stdout.write('{"kind":"result","status":"reviewed_locally"}\n')
    expect(child.stdin.writableEnded).toBe(true)
    child.emit('close', 0)
    await expect(result).resolves.toEqual({ status: 'failed' })
    expect(showMessageBox).not.toHaveBeenCalled()
  })

  it('returns explicit cancellation of a local review without opening ChatGPT', async () => {
    const { child, sender, input, request } = setup()
    showMessageBox.mockResolvedValue({ response: 0 })
    const result = request(sender, 'review_text', id, accountId, 'fixture-model', 'Draft')
    child.stdout.write('{"kind":"review"}\n')
    await vi.waitFor(() => expect(input[1]).toBe('declined\n'))
    child.stdout.write('{"kind":"result","status":"cancelled"}\n')
    child.emit('close', 0)
    await expect(result).resolves.toEqual({ status: 'cancelled' })
    expect(openExternal).not.toHaveBeenCalled()
  })

  it('reports failure when the exact draft cannot fit in the native review', async () => {
    const { child, sender, input, request } = setup()
    const text = '\u202e'.repeat(120)
    const result = request(sender, 'review_text', id, accountId, 'fixture-model', text)
    child.stdout.write('{"kind":"review"}\n')
    await vi.waitFor(() => expect(child.stdin.writableEnded).toBe(true))
    child.emit('close', 0)
    await expect(result).resolves.toEqual({ status: 'failed' })
    expect(showMessageBox).not.toHaveBeenCalled()
    expect(input).toHaveLength(1)
  })

  it('cancels a native review and ignores completion after the window hides', async () => {
    const { child, sender, input, request, window } = setup()
    let finish!: (decision: { response: number }) => void
    showMessageBox.mockReturnValue(new Promise((resolve) => { finish = resolve }))
    const result = request(sender, 'review_text', id, accountId, 'fixture-model', 'Draft')
    child.stdout.write('{"kind":"review"}\n')
    window.emit('hide')
    expect(showMessageBox.mock.calls[0][1].signal.aborted).toBe(true)
    finish({ response: 1 })
    await Promise.resolve()
    expect(input).toHaveLength(1)
    child.emit('close', 0)
    await expect(result).resolves.toEqual({ status: 'cancelled' })
  })

  it('rejects malformed text and text smuggled into account operations', async () => {
    const { sender, request } = setup()
    for (const text of [' ', 'a'.repeat(481), '\uD800', { owner: 'other' }]) {
      await expect(request(sender, 'review_text', id, accountId, 'fixture-model', text))
        .resolves.toEqual({ status: 'failed' })
    }
    await expect(request(sender, 'status', id, undefined, undefined, 'Draft'))
      .resolves.toEqual({ status: 'failed' })
    expect(spawn).not.toHaveBeenCalled()
  })

  it('reports the closed included-usage gate without prompting or delivering text', async () => {
    const { child, sender, request } = setup()
    const result = request(sender, 'submit_text', id, accountId, 'fixture-model', 'Draft')
    child.stdout.write('{"kind":"result","status":"submission_unavailable"}\n')
    child.emit('close', 0)
    await expect(result).resolves.toEqual({ status: 'submission_unavailable' })
    expect(showMessageBox).not.toHaveBeenCalled()
  })

  it('delivers a bounded worker reply after the native confirmation for the same request', async () => {
    const { child, sender, input, request, window } = setup()
    showMessageBox.mockResolvedValue({ response: 1 })
    const result = request(sender, 'submit_text', id, accountId, 'fixture-model', 'Exact draft')
    expect(JSON.parse(input[0])).toMatchObject({ action: 'submit_text', turn_id: id, text: 'Exact draft' })
    child.stdout.write(`${JSON.stringify({ kind: 'confirm_send', request_id: id })}\n`)
    await vi.waitFor(() => expect(input[1]).toBe('send\n'))
    expect(showMessageBox).toHaveBeenCalledExactlyOnceWith(window, expect.objectContaining({
      defaultId: 0, cancelId: 0, detail: expect.stringContaining('Exact draft'),
      buttons: ['Cancel', 'Send to ChatGPT']
    }))
    const reply = 'Fixture reply \u{1F4AC}'
    const bytes = Buffer.from(`${JSON.stringify({ kind: 'result', status: 'completed', request_id: id, reply })}\n`)
    const split = bytes.indexOf(0xf0) + 1
    child.stdout.write(bytes.subarray(0, split))
    child.stdout.write(bytes.subarray(split))
    child.emit('close', 0)
    await expect(result).resolves.toEqual({ status: 'completed', reply })
  })

  it.each(['inside the reply', 'after the result'] as const)(
    'rejects malformed UTF-8 %s', async (position) => {
      const { child, sender, input, request } = setup()
      showMessageBox.mockResolvedValue({ response: 1 })
      const result = request(sender, 'submit_text', id, accountId, 'fixture-model', 'Exact draft')
      child.stdout.write(`${JSON.stringify({ kind: 'confirm_send', request_id: id })}\n`)
      await vi.waitFor(() => expect(input[1]).toBe('send\n'))

      const bytes = Buffer.from(`${JSON.stringify({ kind: 'result', status: 'completed', request_id: id, reply: 'Fixture reply' })}\n`)
      if (position === 'inside the reply') bytes[bytes.indexOf('Fixture reply')] = 0xff
      child.stdout.write(bytes)
      if (position === 'after the result') child.stdout.write(Buffer.from([0xf0]))
      child.emit('close', 0)

      await expect(result).resolves.toEqual({ status: 'failed' })
    }
  )


  it.each(['early', 'declined', 'wrong request', 'oversized', 'retired'] as const)(
    'withholds a private reply when the submission is %s', async (scenario) => {
      const { child, sender, input, request, window } = setup()
      const result = request(sender, 'submit_text', id, accountId, 'fixture-model', 'Exact draft')
      if (scenario !== 'early') {
        showMessageBox.mockResolvedValue({ response: scenario === 'declined' ? 0 : 1 })
        child.stdout.write(`${JSON.stringify({ kind: 'confirm_send', request_id: id })}\n`)
        await vi.waitFor(() => expect(input[1]).toBe(scenario === 'declined' ? 'declined\n' : 'send\n'))
      }
      child.stdout.write(`${JSON.stringify({
        kind: 'result', status: 'completed', request_id: scenario === 'wrong request' ? otherId : id,
        reply: scenario === 'oversized' ? 'é'.repeat(33000) : 'Fixture reply'
      })}\n`)
      child.emit('close', 0)
      if (scenario === 'retired') window.emit('hide')
      await expect(result).resolves.toEqual({ status: scenario === 'retired' ? 'cancelled' : 'failed' })
    }
  )
})
