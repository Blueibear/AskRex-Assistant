import { app, shell, BrowserWindow } from 'electron'
import { join } from 'path'
import { pathToFileURL } from 'node:url'
import { is } from '@electron-toolkit/utils'

const rendererFile = join(__dirname, '../renderer/index.html')

function devRendererUrl(): string | undefined {
  return is.dev ? process.env['ELECTRON_RENDERER_URL'] : undefined
}

export function isTrustedRendererUrl(url: string): boolean {
  try {
    const actual = new URL(url)
    const expected = new URL(devRendererUrl() ?? pathToFileURL(rendererFile))
    actual.hash = ''
    expected.hash = ''
    return actual.href === expected.href
  } catch {
    return false
  }
}

/**
 * Only plain https links may leave the app for the default browser. Other
 * schemes (file:, custom protocol handlers, javascript:, data:) and URLs with
 * embedded credentials are refused.
 */
export function isSafeExternalUrl(url: string): boolean {
  try {
    const parsed = new URL(url)
    return parsed.protocol === 'https:' && parsed.hostname.length > 0 &&
      parsed.username === '' && parsed.password === ''
  } catch {
    return false
  }
}

function openExternalIfSafe(url: string): void {
  if (isSafeExternalUrl(url)) void shell.openExternal(url)
}

/**
 * Keep the main window on the AskRex renderer. The preload API is exposed to
 * whatever page this window shows, so any other top-level navigation is
 * cancelled; a safe https link opens in the default browser instead.
 */
export function guardMainWindowNavigation(contents: Electron.WebContents): void {
  contents.setWindowOpenHandler((details) => {
    openExternalIfSafe(details.url)
    return { action: 'deny' }
  })
  contents.on('will-navigate', (event) => {
    if (isTrustedRendererUrl(event.url)) return
    event.preventDefault()
    openExternalIfSafe(event.url)
  })
}

export function createWindow(): BrowserWindow {
  const appIconPath = app.isPackaged
    ? join(process.resourcesPath, 'assets', 'brand', 'icon.ico')
    : join(__dirname, '../../../assets', 'brand', 'icon.ico')

  const mainWindow = new BrowserWindow({
    width: 1200,
    height: 800,
    show: false,
    title: 'AskRex Assistant',
    icon: appIconPath,
    autoHideMenuBar: true,
    webPreferences: {
      preload: join(__dirname, '../preload/index.js'),
      sandbox: true,
      contextIsolation: true,
      nodeIntegration: false
    }
  })

  mainWindow.on('ready-to-show', () => {
    mainWindow.show()
  })

  guardMainWindowNavigation(mainWindow.webContents)

  const devUrl = devRendererUrl()
  if (devUrl) {
    mainWindow.loadURL(devUrl)
  } else {
    mainWindow.loadFile(rendererFile)
  }

  return mainWindow
}
