import { app, dialog, ipcMain, shell, type BrowserWindow, type IpcMainInvokeEvent } from 'electron'
import { spawn } from 'node:child_process'
import { TextDecoder } from 'node:util'
import { bridgeSpawnOptions, resolveBridgePath, resolvePythonCommand } from '../bridgeResolver'
import { privateSessionPayload, type ElectronSessionIdentity } from '../sessionIdentity'
import { isTrustedRendererUrl } from '../window'
import { CHATGPT_PLAN_REVIEW_LIMIT } from '../../types/ipc'
import type { ChatGptPlanAction, ChatGptPlanResult, ChatGptPlanStatus } from '../../types/ipc'

const AUTHORIZE_URL = 'https://auth.openai.com/api/accounts/authorize'
const MAX_OUTPUT = 1024 * 1024
const MAX_REPLY_BYTES = 64 * 1024
const REQUEST_ID = /^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$/
const ACCOUNT_ID = /^[a-f0-9]{64}$/
const MODEL_SLUG = /^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$/
const browserResults = ['failed', 'cancelled', 'connected', 'permission_required', 'declined', 'timed_out']
const connectionResults = ['failed', 'signed_out', 'expired', 'connected', 'permission_required']
const RESULTS: Record<ChatGptPlanAction, string[]> = {
  connect: browserResults,
  add: browserResults,
  status: connectionResults,
  select: connectionResults,
  sign_out: ['failed', 'signed_out', 'revocation_unconfirmed'],
  catalog: ['failed', 'catalog_ready'],
  choose_model: ['failed', 'model_saved', 'model_unavailable'],
  review_text: ['failed', 'cancelled', 'reviewed_locally', 'review_incomplete'],
  submit_text: ['failed', 'cancelled', 'review_incomplete', 'submission_unavailable', 'completed']
}

function readResult(action: ChatGptPlanAction, message: Record<string, unknown>, requestId?: string): ChatGptPlanResult {
  const status = message.status as ChatGptPlanStatus
  if (!RESULTS[action].includes(status)) throw new Error('Unexpected ChatGPT status')
  if (status === 'completed') {
    const { request_id: receivedId, reply } = message
    if (!requestId || receivedId !== requestId || Object.keys(message).length !== 4 ||
      typeof reply !== 'string' || !reply.trim() || /[\uD800-\uDFFF]/u.test(reply) ||
      Buffer.byteLength(reply) > MAX_REPLY_BYTES) throw new Error('Invalid ChatGPT reply')
    return { status, reply }
  }
  if (status === 'failed' || status === 'model_unavailable') return { status }
  if (action === 'status' || action === 'select') {
    const { accounts, selected } = message
    if (!Array.isArray(accounts) || accounts.length > 16) throw new Error('Invalid account list')
    const choices = accounts.map((account) => {
      if (!account || typeof account.id !== 'string' || !ACCOUNT_ID.test(account.id) ||
        typeof account.label !== 'string' || account.label.length < 1 || account.label.length > 508) {
        throw new Error('Invalid account')
      }
      return { id: account.id as string, label: account.label as string }
    })
    if (new Set(choices.map(({ id }) => id)).size !== choices.length ||
      (choices.length ? !choices.some(({ id }) => id === selected) : selected !== null)) {
      throw new Error('Invalid selected account')
    }
    return { status, accounts: choices, selected: selected as string | null }
  }
  if (action === 'catalog' || action === 'choose_model') {
    const { models, saved_model: savedModel } = message
    if (!Array.isArray(models) || models.length > 512) throw new Error('Invalid model list')
    if (savedModel !== null && (typeof savedModel !== 'string' || !MODEL_SLUG.test(savedModel))) {
      throw new Error('Invalid saved model')
    }
    const choices = models.map((model) => {
      if (!model || typeof model.slug !== 'string' || !MODEL_SLUG.test(model.slug) ||
        typeof model.name !== 'string' || model.name.length < 1 || model.name.length > 256) {
        throw new Error('Invalid model')
      }
      return { slug: model.slug as string, name: model.name as string }
    })
    if (new Set(choices.map(({ slug }) => slug)).size !== choices.length ||
      (status === 'model_saved' && !choices.some(({ slug }) => slug === savedModel))) {
      throw new Error('Invalid model selection')
    }
    return { status, savedModel, models: choices }
  }
  return { status }
}

function openAuthorizationUrl(value: unknown): Promise<void> {
  if (typeof value !== 'string') throw new Error('Invalid authorization URL')
  const url = new URL(value)
  if (!url.search || url.hash || value !== `${AUTHORIZE_URL}${url.search}`) {
    throw new Error('Invalid authorization URL')
  }
  return shell.openExternal(value)
}

function runPlanBridge(
  session: ElectronSessionIdentity,
  action: ChatGptPlanAction,
  accountId: string | undefined,
  modelSlug: string | undefined,
  review: { text: string; turnId: string; confirm: (signal: AbortSignal) => Promise<boolean> } | undefined,
  signal: AbortSignal
): Promise<ChatGptPlanResult> {
  const child = spawn(resolvePythonCommand(), [resolveBridgePath('rex_chatgpt_subscription_bridge.py')], {
    ...bridgeSpawnOptions(),
    stdio: ['pipe', 'pipe', 'ignore'],
    windowsHide: true
  })
  return new Promise((resolve) => {
    const decoder = new TextDecoder('utf-8', { fatal: true, ignoreBOM: true })
    const browserAction = action === 'connect' || action === 'add'
    const submit = action === 'submit_text'
    let pending = ''
    let receivedBytes = 0
    let openRequested = false
    let reviewRequested = false
    let reviewAccepted = false
    let result: ChatGptPlanResult | undefined
    let stopping = false
    let killTimer: ReturnType<typeof setTimeout> | undefined
    const dialogController = new AbortController()

    const stop = (): void => {
      if (stopping) return
      stopping = true
      dialogController.abort()
      child.stdin.end()
      killTimer = setTimeout(() => child.kill(), 2000)
    }
    const timeout = setTimeout(stop, browserAction ? 330_000 : submit ? 95_000 : 45_000)
    signal.addEventListener('abort', stop, { once: true })
    child.stdin.on('error', stop)
    child.on('error', stop)
    child.on('close', (code) => {
      dialogController.abort()
      clearTimeout(timeout)
      clearTimeout(killTimer)
      signal.removeEventListener('abort', stop)
      try {
        pending += decoder.decode()
      } catch {
        result = undefined
      }
      resolve(signal.aborted ? { status: 'cancelled' } :
        code === 0 && !stopping && !pending ? result ?? { status: 'failed' } : { status: 'failed' })
    })

    child.stdout.on('data', (chunk: Buffer) => {
      if (stopping) return
      receivedBytes += chunk.length
      if (receivedBytes > MAX_OUTPUT) return stop()
      try {
        pending += decoder.decode(chunk, { stream: true })
      } catch {
        return stop()
      }
      let lineEnd = pending.indexOf('\n')
      while (lineEnd !== -1) {
        const line = pending.slice(0, lineEnd)
        pending = pending.slice(lineEnd + 1)
        try {
          const message = JSON.parse(line)
          if (result !== undefined) return stop()
          if (browserAction && message.kind === 'open' && !openRequested) {
            openRequested = true
            void openAuthorizationUrl(message.url).then(
              () => { if (!stopping) child.stdin.write('opened\n') },
              () => { if (!stopping) child.stdin.write('failed\n') }
            )
          } else if (review && !reviewRequested &&
            (submit
              ? message.kind === 'confirm_send' && message.request_id === review.turnId && Object.keys(message).length === 2
              : message.kind === 'review' && Object.keys(message).length === 1)) {
            reviewRequested = true
            void review.confirm(dialogController.signal).then(
              (accepted) => {
                if (!stopping && !dialogController.signal.aborted) {
                  reviewAccepted = accepted
                  child.stdin.write(accepted ? (submit ? 'send\n' : 'reviewed\n') : 'declined\n')
                }
              },
              stop
            )
          } else if (message.kind === 'result' &&
            (!browserAction || openRequested || message.status === 'failed' || message.status === 'cancelled')) {
            result = readResult(action, message, review?.turnId)
            if ((result.status === 'reviewed_locally' || result.status === 'completed') && !reviewAccepted) return stop()
            if (action === 'select' && result.status !== 'failed' && result.selected !== accountId) return stop()
            if (result.status === 'model_saved' && result.savedModel !== modelSlug) return stop()
          } else {
            return stop()
          }
        } catch {
          return stop()
        }
        lineEnd = pending.indexOf('\n')
      }
    })
    if (signal.aborted) stop()
    else child.stdin.write(`${JSON.stringify(privateSessionPayload(session, {
      action, account_id: accountId, model_slug: modelSlug, text: review?.text, turn_id: review?.turnId
    }))}\n`)
  })
}

export function registerChatGptPlanHandlers(window: BrowserWindow, session: ElectronSessionIdentity): void {
  const contents = window.webContents
  let active: { action: ChatGptPlanAction; requestId: string; controller: AbortController } | undefined
  const currentSender = (event: IpcMainInvokeEvent): boolean =>
    !window.isDestroyed() && window.isVisible() && !contents.isDestroyed() &&
    event.sender === contents && event.senderFrame === contents.mainFrame &&
    !!event.senderFrame && isTrustedRendererUrl(event.senderFrame.url)

  const cancel = (): void => {
    // Once explicitly requested, let the owner-scoped sign-out finish clearing credentials.
    if (active?.action !== 'sign_out') active?.controller.abort()
  }
  window.on('close', cancel)
  window.on('hide', cancel)
  contents.on('did-start-navigation', (details) => { if (details.isMainFrame) cancel() })
  contents.on('render-process-gone', cancel)
  app.on('before-quit', cancel)
  window.once('closed', () => {
    cancel()
    app.removeListener('before-quit', cancel)
    ipcMain.removeHandler('rex:chatGptPlan')
    ipcMain.removeHandler('rex:cancelChatGptPlan')
  })

  ipcMain.handle('rex:chatGptPlan', async (event, action: ChatGptPlanAction, requestId: unknown, accountId: unknown, modelSlug: unknown, text: unknown): Promise<ChatGptPlanResult> => {
    if (!currentSender(event) || typeof requestId !== 'string' || !REQUEST_ID.test(requestId) ||
      typeof action !== 'string' || !Object.hasOwn(RESULTS, action)) return { status: 'failed' }
    const submit = action === 'submit_text'
    const textAction = action === 'review_text' || submit
    const needsModel = action === 'choose_model' || textAction
    const needsAccount = action === 'sign_out' || action === 'select' || action === 'catalog' || needsModel
    if ((needsAccount || (action === 'connect' && accountId !== undefined))
      ? typeof accountId !== 'string' || !ACCOUNT_ID.test(accountId) : accountId !== undefined) {
      return { status: 'failed' }
    }
    if (needsModel ? typeof modelSlug !== 'string' || !MODEL_SLUG.test(modelSlug) : modelSlug !== undefined) {
      return { status: 'failed' }
    }
    if (textAction ? typeof text !== 'string' || !text.trim() ||
      text.length > CHATGPT_PLAN_REVIEW_LIMIT || /[\uD800-\uDFFF]/u.test(text) : text !== undefined) {
      return { status: 'failed' }
    }
    if (active) return { status: 'busy' }
    const controller = new AbortController()
    active = { requestId, action, controller }
    try {
      const review = textAction && typeof text === 'string' && typeof accountId === 'string'
        ? {
          text,
          turnId: requestId,
          confirm: async (signal: AbortSignal) => {
            if (signal.aborted || !currentSender(event)) return false
            // Keep control and invisible characters from changing the native prompt.
            const display = JSON.stringify(text).replace(
              /[\p{Cc}\p{Default_Ignorable_Code_Point}\p{Zl}\p{Zp}&]/gu,
              (character) => `\\u{${character.codePointAt(0)!.toString(16)}}`
            )
            if (display.length > 720) throw new Error('ChatGPT review display is too long')
            const { response } = await dialog.showMessageBox(window, {
              type: 'question',
              title: 'ChatGPT Plan message review',
              message: submit ? 'Send this message to ChatGPT?' : 'Review this message locally',
              detail: `Account ${accountId.slice(0, 8)} / Model ${modelSlug}\n\n${display}\n\n${submit
                ? 'ChatGPT will receive this exact message through your selected plan.'
                : 'AskRex will keep this review local because included usage has not been verified.'}`,
              buttons: ['Cancel', submit ? 'Send to ChatGPT' : 'Finish review'],
              defaultId: 0,
              cancelId: 0,
              signal
            })
            return response === 1 && !signal.aborted && currentSender(event)
          }
        }
        : undefined
      const result = await runPlanBridge(
        session, action, typeof accountId === 'string' ? accountId : undefined,
        typeof modelSlug === 'string' ? modelSlug : undefined, review, controller.signal
      )
      if (action !== 'sign_out' && (controller.signal.aborted || !currentSender(event))) {
        return { status: 'cancelled' }
      }
      return result
    } catch {
      return { status: 'failed' }
    } finally {
      active = undefined
    }
  })
  ipcMain.handle('rex:cancelChatGptPlan', (event, requestId: unknown): void => {
    if (currentSender(event) && active?.requestId === requestId) cancel()
  })
}
