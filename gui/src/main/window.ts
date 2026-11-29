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
      sandbox: false
    }
  })

  mainWindow.on('ready-to-show', () => {
    mainWindow.show()
  })

  mainWindow.webContents.setWindowOpenHandler((details) => {
    shell.openExternal(details.url)
    return { action: 'deny' }
  })

  const devUrl = devRendererUrl()
  if (devUrl) {
    mainWindow.loadURL(devUrl)
  } else {
    mainWindow.loadFile(rendererFile)
  }

  return mainWindow
}
