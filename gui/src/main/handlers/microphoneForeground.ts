import { spawn } from 'child_process'
import { randomUUID } from 'crypto'
import { ipcMain, type BrowserWindow, type IpcMainInvokeEvent } from 'electron'
import { createInterface } from 'readline'
import { bridgeSpawnOptions, resolveBridgePath, resolvePythonCommand } from '../bridgeResolver'
import { isTrustedRendererUrl } from '../window'

export function registerMicrophoneForegroundHandlers(window: BrowserWindow): void {
  const contents = window.webContents
  let active: { id: string; release: (complete: boolean) => void } | null = null
  contents.on('did-start-navigation', (details) => {
    if (details.isMainFrame && !details.isSameDocument) active?.release(false)
  })
  contents.on('render-process-gone', () => active?.release(true))
  window.on('closed', () => active?.release(true))

  const currentSender = (event: IpcMainInvokeEvent): boolean =>
    !window.isDestroyed() && !contents.isDestroyed() && event.sender === contents &&
    !!event.senderFrame && event.senderFrame === contents.mainFrame && isTrustedRendererUrl(event.senderFrame.url)

  ipcMain.handle('rex:beginMicrophoneCapture', async (event): Promise<{ ok: boolean; id?: string }> => {
    if (!currentSender(event) || !window.isFocused()) return { ok: false }
    if (process.env.ASKREX_TRACK_FOREGROUND !== '1') return { ok: true }
    if (active) return { ok: false }
    try {
      const id = randomUUID()
      const python = resolvePythonCommand()
      const bridge = resolveBridgePath('rex_microphone_foreground_bridge.py')
      const child = spawn(python, [bridge, '--observe', id], {
        ...bridgeSpawnOptions(), stdio: ['pipe', 'pipe', 'ignore']
      })
      return await new Promise((resolve) => {
        const output = createInterface({ input: child.stdout })
        let ready = false
        let exited = false
        let failed = false
        let confirmed = false
        const recover = (): void => {
          try {
            spawn(python, [bridge, '--confirm', id], {
              ...bridgeSpawnOptions(), stdio: 'ignore'
            }).once('error', () => {
              // Core still sees the marker and defers idle work.
            })
          } catch {
            // Core still sees the marker and defers idle work.
          }
        }
        const release = (complete: boolean): void => {
          if (active?.id !== id) return
          active = null
          confirmed = complete && ready
          clearTimeout(deadline)
          output.close()
          if (exited) {
            if (confirmed) recover()
          } else {
            child.stdin.end(confirmed ? '1' : undefined)
            if (!ready && child.exitCode === null) child.kill()
          }
          resolve({ ok: false })
        }
        const abandon = (): void => release(false)
        const deadline = setTimeout(abandon, 5000)
        active = { id, release }
        const observerError = (): void => {
          failed = true
          if (!ready) abandon()
        }
        child.stdin.on('error', observerError)
        child.once('error', observerError)
        child.once('exit', (code) => {
          exited = true
          if (!ready) abandon()
          else if (confirmed && (failed || code !== 0)) recover()
        })
        output.once('line', (line) => {
          if (line !== 'ready' || !currentSender(event) || !window.isFocused()) {
            abandon()
            return
          }
          clearTimeout(deadline)
          ready = true
          resolve({ ok: true, id })
        })
      })
    } catch {
      return { ok: false }
    }
  })

  ipcMain.handle('rex:endMicrophoneCapture', (event, id: string) => {
    if (currentSender(event) && active?.id === id) active.release(true)
  })
}
