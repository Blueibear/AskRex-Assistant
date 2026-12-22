import { app, BrowserWindow, dialog } from 'electron'
import { electronApp, optimizer } from '@electron-toolkit/utils'
import { createTray, destroyTray } from './tray'
import { appendElectronLog, writeElectronSessionStart } from './handlers/logs'
import { registerSetupHandlers, readSetupStatus } from './handlers/setup'
import {
  registerSetupPreviewHandlers,
  unregisterSetupPreviewHandlers
} from './handlers/setupPreview'
import { validateBridges } from './bridgeResolver'
import { applyBackgroundVoicePreference, ensureBackgroundRuntime } from './backgroundRuntime'
import { planElectronStartup } from './firstRunStartup'
import { registerAuthenticatedIpcHandlers } from './ipc'
import {
  AmbiguousElectronIdentityError,
  type ElectronSessionIdentity,
  resolveElectronSessionIdentity,
  selectElectronSessionUser
} from './sessionIdentity'
import { createWindow } from './window'
import { runInstalledArtifactSmoke, runInstalledFirstRunSmoke } from './artifactSmoke'

const artifactSmokeRuntimeRoot = process.env['ASKREX_ARTIFACT_SMOKE_RUNTIME_ROOT']
if (process.env['ASKREX_ARTIFACT_SMOKE'] === '1' && artifactSmokeRuntimeRoot) {
  app.setPath('userData', artifactSmokeRuntimeRoot)
}

// Existing user-selection flow for a normal relaunch when identity state is
// missing/stale and more than one desktop user is discoverable. Never guesses
// a user; returns null when the person cancels instead of picking one.
function promptForActiveUser(knownUserIds: string[]): string | null {
  if (knownUserIds.length === 0) return null
  const cancelId = knownUserIds.length
  const choice = dialog.showMessageBoxSync({
    type: 'question',
    title: 'Select AskRex user',
    message: 'AskRex could not automatically determine the active user.',
    detail: 'Choose the account to open:',
    buttons: [...knownUserIds, 'Cancel'],
    defaultId: 0,
    cancelId
  })
  if (choice < 0 || choice >= knownUserIds.length) return null
  return knownUserIds[choice]
}

app.whenReady().then(async () => {
  electronApp.setAppUserModelId('com.askrex.app')

  const { missingScripts, managedPythonMissing } = validateBridges()
  const requiredStartupFilesMissing = managedPythonMissing || missingScripts.includes('rex_setup_bridge')
  const bridgeFileDetails = {
    event: 'bridge_validation',
    missing_scripts: missingScripts,
    managed_python_missing: managedPythonMissing
  }
  if (app.isPackaged && requiredStartupFilesMissing) {
    try {
      appendElectronLog('ERROR', 'Required AskRex startup files are missing', bridgeFileDetails)
    } catch {
      console.error('AskRex could not record the missing startup files.')
    }
    dialog.showErrorBox(
      'AskRex cannot start',
      'Required AskRex files are missing. Reinstall AskRex to restore them.'
    )
    app.quit()
    return
  }

  const bridgeFilesMissing = missingScripts.length > 0
  writeElectronSessionStart()
  appendElectronLog(
    bridgeFilesMissing ? 'WARNING' : 'INFO',
    bridgeFilesMissing ? 'Some AskRex bridge files are missing' : 'AskRex startup files are present',
    bridgeFileDetails
  )

  app.on('browser-window-created', (_, window) => {
    optimizer.watchWindowShortcuts(window)
  })

  let initialSetupStatus
  try {
    // Settings saves already update the runtime config. Replaying the GUI
    // preferences here can overwrite a more recent runtime settings change.
    initialSetupStatus = await readSetupStatus()
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error)
    appendElectronLog('ERROR', 'Electron setup status could not be established', {
      event: 'electron_setup_status_failed',
      error: message
    })
    dialog.showErrorBox('AskRex setup is unavailable', message)
    app.quit()
    return
  }

  const startupPlan = planElectronStartup({
    needsSetup: initialSetupStatus.needs_setup,
    backgroundVoiceEnabled: initialSetupStatus.background_voice_enabled
  })

  let mainWindow: BrowserWindow | null = null
  let authenticatedBootstrapped = false
  let authenticatedBootstrap: Promise<BrowserWindow | null> | undefined

  function resolveStartupIdentity(): ElectronSessionIdentity | null {
    try {
      return resolveElectronSessionIdentity()
    } catch (error) {
      if (error instanceof AmbiguousElectronIdentityError) {
        const chosenUserId = promptForActiveUser(error.knownUserIds)
        if (!chosenUserId) {
          appendElectronLog('WARNING', 'Electron user selection was cancelled', {
            event: 'electron_identity_selection_cancelled'
          })
          return null
        }
        try {
          return selectElectronSessionUser(chosenUserId)
        } catch (selectionError) {
          const message =
            selectionError instanceof Error ? selectionError.message : String(selectionError)
          appendElectronLog('ERROR', 'Electron user selection could not be saved', {
            event: 'electron_identity_selection_failed',
            error: message
          })
          dialog.showErrorBox('AskRex needs an active user', message)
          return null
        }
      } else {
        const message = error instanceof Error ? error.message : String(error)
        appendElectronLog('ERROR', 'Electron user session could not be established', {
          event: 'electron_identity_failed',
          error: message
        })
        dialog.showErrorBox('AskRex needs an active user', message)
        return null
      }
    }
  }

  function reconcileBackgroundVoice(sessionIdentity: ElectronSessionIdentity, backgroundVoiceEnabled: boolean | undefined): void {
    if (backgroundVoiceEnabled) {
      try {
        const background = ensureBackgroundRuntime(sessionIdentity)
        appendElectronLog(
          background.registrationOk ? 'INFO' : 'WARNING',
          'Background Rex runtime bootstrap completed',
          {
            event: 'background_runtime_bootstrap',
            attempted: background.attempted,
            registration_ok: background.registrationOk,
            launched: background.launched
          }
        )
      } catch {
        appendElectronLog('WARNING', 'Background Rex runtime bootstrap degraded', {
          event: 'background_runtime_bootstrap_failed',
          detail_code: 'background_runtime_bootstrap_failed'
        })
      }
    } else if (backgroundVoiceEnabled === false) {
      const disabled = applyBackgroundVoicePreference(sessionIdentity, false)
      appendElectronLog(
        disabled.ok ? 'INFO' : 'WARNING',
        disabled.ok
          ? 'Background Rex runtime remains disabled by user choice'
          : 'Background Rex runtime disable reconciliation degraded',
        {
          event: disabled.ok
            ? 'background_runtime_disabled_by_user'
            : 'background_runtime_disable_reconcile_failed'
        }
      )
    }
  }

  const startAuthenticatedRuntime = async (
    forceArtifactBackground: boolean
  ): Promise<BrowserWindow | null> => {
    if (authenticatedBootstrapped) return mainWindow

    const sessionIdentity = resolveStartupIdentity()
    if (!sessionIdentity) return null

    let backgroundVoiceEnabled: boolean | undefined
    try {
      // Profile selection can outlast the initial setup snapshot.
      const currentStatus = await readSetupStatus()
      if (currentStatus.needs_setup) return null
      backgroundVoiceEnabled = currentStatus.background_voice_enabled || forceArtifactBackground
    } catch {
      appendElectronLog('WARNING', 'Background listening preference could not be checked', {
        event: 'background_runtime_preference_unavailable'
      })
      if (startupPlan.mode === 'setup') return null
    }
    if (mainWindow?.isDestroyed()) return null

    reconcileBackgroundVoice(sessionIdentity, backgroundVoiceEnabled)

    // The authenticated renderer can call private IPC as soon as it loads.
    mainWindow ??= createWindow()
    unregisterSetupPreviewHandlers()
    registerAuthenticatedIpcHandlers(mainWindow, sessionIdentity)
    authenticatedBootstrapped = true

    appendElectronLog('INFO', 'Electron user session established', {
      event: 'electron_identity_established',
      user_id: sessionIdentity.userId,
      authentication: sessionIdentity.authentication
    })
    return mainWindow
  }

  const bootstrapAuthenticatedRuntime = (
    forceArtifactBackground = false
  ): Promise<BrowserWindow | null> => {
    authenticatedBootstrap ??= startAuthenticatedRuntime(forceArtifactBackground).finally(() => {
      authenticatedBootstrap = undefined
    })
    return authenticatedBootstrap
  }

  registerSetupPreviewHandlers()
  registerSetupHandlers(async () => {
    const window = await bootstrapAuthenticatedRuntime()
    if (!window) {
      throw new Error('Setup was saved, but the authenticated Rex runtime could not start.')
    }
    createTray(window)
  })

  if (startupPlan.mode === 'setup') {
    mainWindow = createWindow()
    appendElectronLog('INFO', 'Electron started in first-run setup mode', {
      event: 'electron_first_run_setup'
    })
    if (process.env['ASKREX_ARTIFACT_SMOKE_FIRST_RUN'] === '1') {
      runInstalledFirstRunSmoke(mainWindow)
    }
  } else {
    const forceArtifactBackground =
      process.env['ASKREX_ARTIFACT_SMOKE'] === '1' &&
      process.env['ASKREX_ARTIFACT_SMOKE_FORCE_BACKGROUND'] === '1'
    const window = await bootstrapAuthenticatedRuntime(forceArtifactBackground)
    if (!window) {
      app.quit()
      return
    }
    const runningArtifactSmoke = runInstalledArtifactSmoke(window)
    if (!runningArtifactSmoke) {
      createTray(window)
    }
  }

  appendElectronLog('INFO', 'Electron GUI main window created', {
    event: 'window_created'
  })

  app.on('activate', function () {
    if (BrowserWindow.getAllWindows().length === 0) createWindow()
  })
})

app.on('window-all-closed', () => {
  destroyTray()
  if (process.platform !== 'darwin') {
    app.quit()
  }
})
