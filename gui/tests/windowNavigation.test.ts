import { EventEmitter } from 'node:events'
import { join } from 'node:path'
import { pathToFileURL } from 'node:url'
import { beforeEach, expect, it, vi } from 'vitest'

const { openExternal, browserWindow } = vi.hoisted(() => ({
  openExternal: vi.fn(),
  browserWindow: vi.fn()
}))

vi.mock('electron', () => ({
  app: { isPackaged: false },
  shell: { openExternal },
  BrowserWindow: browserWindow
}))
vi.mock('@electron-toolkit/utils', () => ({ is: { dev: false } }))

import { createWindow, guardMainWindowNavigation, isSafeExternalUrl, isTrustedRendererUrl } from '../src/main/window'

type OpenHandler = (details: { url: string }) => { action: string }

function guardedContents() {
  const contents = Object.assign(new EventEmitter(), {
    openHandler: undefined as OpenHandler | undefined,
    setWindowOpenHandler(handler: OpenHandler) { this.openHandler = handler }
  })
  guardMainWindowNavigation(contents as unknown as Electron.WebContents)
  return contents
}

function navigate(contents: EventEmitter, url: string): boolean {
  let prevented = false
  contents.emit('will-navigate', { url, preventDefault: () => { prevented = true } })
  return prevented
}

beforeEach(() => openExternal.mockReset())

it('creates the desktop window with a sandboxed, isolated renderer', () => {
  browserWindow.mockImplementationOnce(function () {
    return {
      webContents: guardedContents(),
      on: vi.fn(),
      loadFile: vi.fn()
    }
  })

  createWindow()

  expect(browserWindow).toHaveBeenLastCalledWith(expect.objectContaining({
    webPreferences: expect.objectContaining({
      sandbox: true,
      contextIsolation: true,
      nodeIntegration: false
    })
  }))
})

it('accepts only plain https external links', () => {
  expect(isSafeExternalUrl('https://console.twilio.com')).toBe(true)
  for (const url of [
    'http://example.com', 'file:///C:/Windows/System32/calc.exe', 'ms-msdt:/id', 'javascript:alert(1)',
    'data:text/html,hi', 'https://user:secret@example.com/', 'smb://host/share', 'not a url', ''
  ]) {
    expect(isSafeExternalUrl(url)).toBe(false)
  }
})

it('denies every new window and opens only safe links externally', () => {
  const contents = guardedContents()
  expect(contents.openHandler!({ url: 'https://console.cloud.google.com/apis/credentials' })).toEqual({ action: 'deny' })
  expect(openExternal).toHaveBeenCalledTimes(1)
  expect(contents.openHandler!({ url: 'file:///C:/Windows/System32/calc.exe' })).toEqual({ action: 'deny' })
  expect(contents.openHandler!({ url: 'ms-msdt:/id PCWDiagnostic' })).toEqual({ action: 'deny' })
  expect(openExternal).toHaveBeenCalledTimes(1)
})

it('keeps the main window on the AskRex renderer', () => {
  const contents = guardedContents()
  // window.ts resolves its bundled renderer relative to its own directory.
  const renderer = pathToFileURL(join(__dirname, '../src/renderer/index.html')).href
  expect(isTrustedRendererUrl(`${renderer}#/notifications`)).toBe(true)
  expect(navigate(contents, `${renderer}#/home`)).toBe(false)
  expect(navigate(contents, 'https://attacker.example/')).toBe(true)
  expect(openExternal).toHaveBeenCalledWith('https://attacker.example/')
  expect(navigate(contents, 'file:///C:/Users/someone/evil.html')).toBe(true)
  expect(navigate(contents, 'http://127.0.0.1:8765/')).toBe(true)
  expect(openExternal).toHaveBeenCalledTimes(1)
})
