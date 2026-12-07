import { dialog, ipcMain, type BrowserWindow, type IpcMainInvokeEvent } from 'electron'
import { spawn } from 'child_process'
import type { Memory, MemoryUpdateInput, Procedure } from '../../types/ipc'
import { bridgeSpawnOptions, resolveBridgePath, resolvePythonCommand } from '../bridgeResolver'
import { privateSessionPayload, type ElectronSessionIdentity } from '../sessionIdentity'
import { isTrustedRendererUrl } from '../window'

/**
 * Call rex_memories_bridge.py with a JSON payload via stdin and resolve the
 * parsed JSON response from stdout.
 */
function callMemoriesBridge(payload: Record<string, unknown>): Promise<Record<string, unknown>> {
  return new Promise((resolve, reject) => {
    const scriptPath = resolveBridgePath('rex_memories_bridge.py')

    const py = spawn(resolvePythonCommand(), [scriptPath], {
      ...bridgeSpawnOptions(),
      stdio: ['pipe', 'pipe', 'ignore']
    })

    let stdout = ''

    py.stdout.on('data', (chunk: Buffer) => {
      stdout += chunk.toString()
    })

    py.on('close', (code) => {
      if (code !== 0) {
        reject(new Error(`Memories bridge exited with code ${code}.`))
        return
      }
      try {
        const result = JSON.parse(stdout.trim()) as Record<string, unknown>
        resolve(result)
      } catch {
        reject(new Error('Failed to parse memories bridge response.'))
      }
    })

    py.on('error', (err) => {
      reject(new Error(`Failed to spawn Python memories bridge: ${err.message}`))
    })

    py.stdin.write(JSON.stringify(payload))
    py.stdin.end()
  })
}

async function getMemories(session: ElectronSessionIdentity): Promise<Memory[]> {
  const result = await callMemoriesBridge(privateSessionPayload(session, { command: 'list' }))
  if (!result.ok) {
    throw new Error((result.error as string | undefined) ?? 'Failed to list memories')
  }
  return (result.memories as Memory[]) ?? []
}

async function addMemory(session: ElectronSessionIdentity, data: MemoryUpdateInput): Promise<Memory> {
  const result = await callMemoriesBridge(privateSessionPayload(session, { command: 'add', data }))
  if (!result.ok) {
    throw new Error((result.error as string | undefined) ?? 'Failed to add memory')
  }
  return result.memory as Memory
}

async function updateMemory(session: ElectronSessionIdentity, id: string, data: MemoryUpdateInput): Promise<Memory> {
  const result = await callMemoriesBridge(privateSessionPayload(session, { command: 'update', id, data }))
  if (!result.ok) {
    throw new Error((result.error as string | undefined) ?? 'Failed to update memory')
  }
  return result.memory as Memory
}

async function deleteMemory(session: ElectronSessionIdentity, id: string): Promise<void> {
  const result = await callMemoriesBridge(privateSessionPayload(session, { command: 'delete', id }))
  if (!result.ok) {
    throw new Error((result.error as string | undefined) ?? 'Failed to delete memory')
  }
}

async function getProcedures(session: ElectronSessionIdentity): Promise<Procedure[]> {
  const result = await callMemoriesBridge(
    privateSessionPayload(session, { command: 'procedures-list' })
  )
  if (!result.ok) {
    throw new Error((result.error as string | undefined) ?? 'Failed to list learned procedures')
  }
  return (result.procedures as Procedure[]) ?? []
}

async function mutateProcedure(
  session: ElectronSessionIdentity,
  id: string,
  command: 'procedures-disable' | 'procedures-revoke'
): Promise<Procedure> {
  const result = await callMemoriesBridge(
    privateSessionPayload(session, { command, id })
  )
  if (!result.ok) {
    throw new Error((result.error as string | undefined) ?? 'Failed to update learned procedure')
  }
  return result.procedure as Procedure
}

async function deleteProcedure(session: ElectronSessionIdentity, id: string): Promise<void> {
  const result = await callMemoriesBridge(
    privateSessionPayload(session, { command: 'procedures-delete', id })
  )
  if (!result.ok) {
    throw new Error((result.error as string | undefined) ?? 'Failed to delete learned procedure')
  }
}

export function registerMemoriesHandlers(
  session: ElectronSessionIdentity, window: BrowserWindow | null
): void {
  let confirmation: AbortController | null = null
  const retireApproval = (): void => { confirmation?.abort() }
  window?.on('hide', retireApproval)
  window?.on('close', retireApproval)
  window?.webContents.on('render-process-gone', retireApproval)
  window?.webContents.on('did-start-navigation', (details) => {
    if (details.isMainFrame) retireApproval()
  })

  ipcMain.handle('rex:getMemories', async (): Promise<Memory[]> => {
    return getMemories(session)
  })

  ipcMain.handle('rex:addMemory', async (_event, data: MemoryUpdateInput): Promise<Memory> => {
    return addMemory(session, data)
  })

  ipcMain.handle('rex:updateMemory', async (_event, id: string, data: MemoryUpdateInput): Promise<Memory> => {
    return updateMemory(session, id, data)
  })

  ipcMain.handle('rex:deleteMemory', async (_event, id: string): Promise<void> => {
    return deleteMemory(session, id)
  })

  ipcMain.handle('rex:getProcedures', async (): Promise<Procedure[]> => {
    return getProcedures(session)
  })

  ipcMain.handle('rex:approveProcedure', async (event: IpcMainInvokeEvent, id: unknown): Promise<Procedure> => {
    const currentWindow = (): boolean => {
      const frame = event.senderFrame
      return !!window && !window.isDestroyed() && window.isVisible() &&
        !window.webContents.isDestroyed() && event.sender === window.webContents &&
        !!frame && frame === window.webContents.mainFrame && isTrustedRendererUrl(frame.url)
    }
    if (!window || confirmation || !currentWindow() || typeof id !== 'string' ||
      !/^proc_[a-f0-9]{24}$/.test(id)) {
      throw new Error('A current desktop procedure review is required.')
    }
    const request = new AbortController()
    confirmation = request
    try {
      const pending = await callMemoriesBridge(privateSessionPayload(session, {
        command: 'procedures-review', id
      }))
      const procedure = pending.procedure as Partial<Procedure> | undefined
      const { revision, steps, reviewedLight } = pending
      if (request.signal.aborted || !currentWindow() || pending.ok !== true ||
        procedure?.id !== id || procedure.ownerId !== session.userId ||
        procedure.status !== 'pending_approval' ||
        typeof procedure.name !== 'string' || !procedure.name.trim() || procedure.name.length > 160 ||
        /[\p{Cc}\p{Cf}\p{Zl}\p{Zp}]/u.test(procedure.name) ||
        typeof revision !== 'string' || !/^[a-f0-9]{64}$/.test(revision) ||
        !Array.isArray(steps) || steps.length === 0 || steps.length > 12 ||
        !steps.every((step) => typeof step === 'string' && /^[a-zA-Z0-9_.:-]{1,120}$/.test(step)) ||
        (reviewedLight !== undefined && (
          typeof reviewedLight !== 'string' ||
          !/^Turn (on|off) light\.[a-z0-9_]{1,122}$/.test(reviewedLight) ||
          /[\r\n]/.test(reviewedLight)
        ))) {
        throw new Error('Procedure review unavailable.')
      }
      const response = await dialog.showMessageBox(window, {
        type: 'warning',
        title: 'Approve learned procedure?',
        message: procedure.name,
        detail: `${reviewedLight ?? `Steps: ${steps.join(', ')}`}\n\nApproval saves this procedure for future use. Each execution still requires current permissions and safety checks.`,
        buttons: ['Cancel', 'Approve'],
        defaultId: 0,
        cancelId: 0,
        noLink: true,
        signal: request.signal
      })
      if (response.response === 1 && !request.signal.aborted && currentWindow()) {
        const result = await callMemoriesBridge(privateSessionPayload(session, {
          command: 'procedures-approve', id, confirmed: true, expected_revision: revision
        }))
        const approved = result.procedure as Procedure | undefined
        if (!request.signal.aborted && currentWindow() && result.ok === true &&
          approved?.id === id && approved.status === 'active' && approved.ownerId === session.userId) {
          return approved
        }
        throw new Error('Procedure approval unconfirmed.')
      }
    } catch {
      throw new Error('Could not confirm procedure approval.')
    } finally {
      confirmation = null
    }
    throw new Error('Procedure approval cancelled')
  })

  ipcMain.handle('rex:disableProcedure', async (_event, id: string): Promise<Procedure> => {
    return mutateProcedure(session, id, 'procedures-disable')
  })

  ipcMain.handle('rex:revokeProcedure', async (_event, id: string): Promise<Procedure> => {
    return mutateProcedure(session, id, 'procedures-revoke')
  })

  ipcMain.handle('rex:deleteProcedure', async (_event, id: string): Promise<void> => {
    return deleteProcedure(session, id)
  })
}
