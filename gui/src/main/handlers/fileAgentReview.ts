import { dialog, type BrowserWindow } from 'electron'
import type { FileAgentConsentResult } from '../../types/ipc'

export const FILE_AGENT_REVIEW_MS = 60_000

type ReviewBridge = (action: 'review_file_agent_folder' | 'review_file_agent' | 'save_file_agent_consent',
  fields: Record<string, unknown>) => Promise<Record<string, unknown>>

function reviewDigest(result: Record<string, unknown>, status: string, expiresAt: unknown): string | null {
  return result?.status === status && result.expiresAt === expiresAt && typeof result.digest === 'string' &&
    /^[0-9a-f]{64}$/.test(result.digest) ? result.digest : null
}

export async function reviewFileAgentInDialogs(window: BrowserWindow, agent: string, scope: string,
  current: () => boolean, signal: AbortSignal, request: ReviewBridge): Promise<FileAgentConsentResult> {
  const cancelled = { status: 'cancelled' } as const
  const unavailable = { status: 'unavailable' } as const
  async function pick(kind: 'openDirectory' | 'openFile', folder?: string): Promise<string | null> {
    const { canceled, filePaths } = await dialog.showOpenDialog(window, {
      title: kind === 'openDirectory' ? 'Choose your private workspace folder' : 'Choose one file in the reviewed folder',
      ...(folder ? { defaultPath: folder } : {}),
      properties: [kind, 'dontAddToRecent']
    })
    await new Promise<void>(resolve => setImmediate(resolve))
    if (canceled || filePaths.length !== 1) return null
    const path = filePaths[0]
    return /^[a-z]:\\/i.test(path) && !/[\p{C}\p{Zl}\p{Zp}]/u.test(path) ? path : null
  }
  async function confirm(message: string, path: string, label: string): Promise<boolean> {
    const { response } = await dialog.showMessageBox(window, {
      title: 'AskRex file review', type: 'question', message,
      detail: `Agent: ${agent}\nWorkspace: ${scope}\n\n${path}`,
      buttons: ['Cancel', label], cancelId: 0, defaultId: 0, noLink: true, signal
    })
    await new Promise<void>(resolve => setImmediate(resolve))
    return response === 1 && current()
  }

  const folder = await pick('openDirectory')
  if (!current() || !folder) return cancelled
  const folderReview = await request('review_file_agent_folder', { folder })
  if (!current()) return cancelled
  const expiresAt = folderReview?.expiresAt
  const now = Date.now()
  if (typeof expiresAt !== 'number' || !Number.isSafeInteger(expiresAt) ||
    expiresAt <= now || expiresAt > now + FILE_AGENT_REVIEW_MS) return unavailable
  const folderDigest = reviewDigest(folderReview, 'file_agent_folder_review_ready', expiresAt)
  if (!folderDigest) return unavailable
  const reviewCurrent = (): boolean => current() && Date.now() < expiresAt
  if (!await confirm('Review this private workspace folder?', folder, 'Choose a file') || !reviewCurrent()) return cancelled
  const file = await pick('openFile', folder)
  if (!reviewCurrent() || !file) return cancelled

  const fields = { folder, file, folder_digest: folderDigest, expires_at: expiresAt }
  const fileReview = await request('review_file_agent', fields)
  if (!reviewCurrent()) return cancelled
  const fileDigest = reviewDigest(fileReview, 'file_agent_review_ready', expiresAt)
  if (!fileDigest) return unavailable
  if (!await confirm('Allow changes to this file to start read-only agent runs for one hour?', file, 'Allow for one hour') ||
    !reviewCurrent()) return cancelled
  const readback = await request('save_file_agent_consent', { ...fields, confirmed_digest: fileDigest })
  if (!reviewCurrent()) return cancelled
  const savedExpiry = readback.expiresAt
  return readback.status === 'file_agent_consent_saved' && typeof savedExpiry === 'string' &&
    Date.parse(savedExpiry) > Date.now() && Date.parse(savedExpiry) <= Date.now() + 3_600_000
    ? { status: 'saved', expiresAt: savedExpiry } : unavailable
}
