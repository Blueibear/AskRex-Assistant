import { ipcMain } from 'electron'
import { spawn } from 'child_process'
import type {
  SetupAudioDevicesResponse,
  SetupAudioTestResponse,
  SetupCompletePayload,
  SetupCompleteResponse,
  SetupStatusResponse
} from '../../types/ipc'
import { bridgeSpawnOptions, resolveBridgePath, resolvePythonCommand } from '../bridgeResolver'

export interface ElectronSetupStatus extends SetupStatusResponse {
  background_voice_enabled: boolean
}

type SetupCompletedCallback = () => void | Promise<void>

// Allow for the local SQLite busy wait and config transaction lock in one check.
const STATUS_TIMEOUT_MS = 20_000
const STATUS_OUTPUT_LIMIT = 4096
const UNAVAILABLE = 'Setup service is unavailable.'
const INVALID_RESPONSE = 'Setup service returned an invalid response.'

function callSetupBridge(payload: Record<string, unknown>): Promise<Record<string, unknown>> {
  const statusRead = payload.command === 'status'
  return new Promise((resolve) => {
    const scriptPath = resolveBridgePath('rex_setup_bridge.py')

    const py = spawn(resolvePythonCommand(), [scriptPath], {
      ...bridgeSpawnOptions(),
      stdio: ['pipe', 'pipe', 'ignore']
    })

    let stdout = ''
    let settled = false
    const finish = (result: Record<string, unknown>): void => {
      if (settled) return
      settled = true
      clearTimeout(timer)
      resolve(result)
    }
    const stop = (message: string): void => {
      if (settled) return
      finish({ ok: false, error: message })
      py.kill('SIGKILL')
      py.stdin.destroy()
      py.stdout.destroy()
    }
    const timer = statusRead
      ? setTimeout(() => {
          stop('AskRex could not check setup in time. Close and reopen AskRex to try again.')
        }, STATUS_TIMEOUT_MS)
      : undefined

    py.stdout.setEncoding('utf8').on('data', (chunk: string) => {
      if (settled) return
      if (statusRead && stdout.length + chunk.length > STATUS_OUTPUT_LIMIT) {
        stop(INVALID_RESPONSE)
        return
      }
      stdout += chunk
    })

    py.on('close', (code) => {
      if (settled) return
      if (code !== 0) {
        finish({ ok: false, error: UNAVAILABLE })
        return
      }
      try {
        const parsed: unknown = JSON.parse(stdout)
        if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
          finish(parsed as Record<string, unknown>)
          return
        }
      } catch {
        // A malformed response is handled like any other invalid response.
      }
      finish({ ok: false, error: INVALID_RESPONSE })
    })

    py.on('error', () => {
      finish({ ok: false, error: 'Setup service could not be started.' })
    })
    py.stdin.on('error', () => {
      if (statusRead) {
        stop(UNAVAILABLE)
      } else {
        finish({ ok: false, error: UNAVAILABLE })
      }
    })
    py.stdin.end(JSON.stringify(payload))
  })
}

export async function readSetupStatus(): Promise<ElectronSetupStatus> {
  const result = await callSetupBridge({ command: 'status' })
  if (result.ok === false || typeof result.needs_setup !== 'boolean') {
    throw new Error(
      typeof result.error === 'string' ? result.error : 'Setup status is unavailable.'
    )
  }
  return {
    needs_setup: result.needs_setup,
    background_voice_enabled: result.background_voice_enabled === true
  }
}

export function registerSetupHandlers(onSetupCompleted?: SetupCompletedCallback): void {
  ipcMain.handle('rex:getSetupStatus', (): Promise<SetupStatusResponse> => readSetupStatus())

  ipcMain.handle(
    'rex:getSetupAudioDevices',
    (): Promise<SetupAudioDevicesResponse> =>
      callSetupBridge({ command: 'audio_devices' }) as unknown as Promise<SetupAudioDevicesResponse>
  )

  ipcMain.handle(
    'rex:testSetupAudioDevice',
    (_event, kind: 'microphone' | 'speaker', deviceIndex: number): Promise<SetupAudioTestResponse> =>
      callSetupBridge({
        command: 'test_audio_device',
        kind,
        device_index: deviceIndex
      }) as unknown as Promise<SetupAudioTestResponse>
  )

  ipcMain.handle(
    'rex:completeSetup',
    async (_event, payload: SetupCompletePayload): Promise<SetupCompleteResponse> => {
      const result = (await callSetupBridge({
        ...payload,
        command: 'complete'
      })) as unknown as SetupCompleteResponse
      if (!result.ok) {
        return result
      }

      if (!onSetupCompleted) {
        return { ...result, setup_saved: true, runtime_ready: true }
      }

      try {
        await onSetupCompleted()
        return { ...result, setup_saved: true, runtime_ready: true }
      } catch {
        return {
          ...result,
          setup_saved: true,
          runtime_ready: false,
          warning:
            'Setup was saved, but Rex could not finish starting. Close and reopen AskRex to continue.'
        }
      }
    }
  )
}
