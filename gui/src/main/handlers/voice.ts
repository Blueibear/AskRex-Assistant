import { app, BrowserWindow, ipcMain } from 'electron'
import { spawn } from 'child_process'
import type { ChildProcess } from 'child_process'
import { bridgeSpawnOptions, resolveBridgePath, resolvePythonCommand } from '../bridgeResolver'
import { appendElectronLog } from './logs'
import { privateSessionPayload, type ElectronSessionIdentity } from '../sessionIdentity'
import type { VoiceStateUpdate, WakeDetectorStatus } from '../../types/ipc'

let voiceProcess: ChildProcess | null = null
let voiceStartup: { result: Promise<VoiceStartResult>; cancellation: AbortController } | null = null
let currentVoiceState = 'idle'
let wakeDetector: WakeDetectorStatus | undefined

type BridgeResult<T> = T & { ok: boolean; error?: string }
type VoiceStartOptions = { microphoneLabel?: string }
type VoiceStartResult = { ok: boolean; error?: string }
type VoiceBridgeEvent = {
  type: string
  state?: string
  text?: string
  role?: string
  timestamp?: number
  status?: string
  turn_id?: string
  sequence?: number
  terminal?: boolean
  extra?: Record<string, unknown>
  code?: string
}
type VoiceBridgeEventContext = {
  process: ChildProcess
  settleStartup: (result: VoiceStartResult) => void
  failStartup: (error: string, terminal?: boolean) => void
  setStartupStatus: (status: string) => void
}
type VoiceBridgeEventHandler = (
  event: VoiceBridgeEvent,
  context: VoiceBridgeEventContext
) => void

const VOICE_STATES = new Set([
  'idle', 'wake_listening', 'listening', 'followup_listening', 'processing', 'speaking',
  'cooldown', 'thinking', 'executing', 'done', 'error'
])
const VOICE_STATUSES = new Set([
  'importing_rex', 'importing_assistant', 'importing_voice_loop', 'importing_wakeword_detector',
  'loading_config', 'initializing_services', 'loading_plugins', 'creating_assistant',
  'initializing_microphone', 'loading_wakeword_detector', 'initializing_stt', 'initializing_tts',
  'initializing_acknowledgement', 'arming_wake_listener', 'request_captured', 'preparing_voice',
  'voice_playback_complete'
])
const VOICE_BRIDGE_LOG_EVENTS = new Set([
  'wakeword_listener_configured', 'wakeword_detector_instance_ready', 'wakeword_detected',
  'wakeword_backend_fallback_disabled', 'wakeword_backend_fallback_activated',
  'wake_listen_armed', 'voice_bridge_tts_path_selected', 'voice_bridge_tts_path_result'
])
const VOICE_ERROR_MESSAGES = new Map([
  ['microphone_unavailable', 'Microphone unavailable. Reconnect or select a microphone in Voice settings, then check your operating-system microphone permissions.'],
  ['speaker_unavailable', 'Speaker output unavailable. Reconnect or select an output device in Voice settings, then check your operating-system sound output.'],
  ['dependencies_unavailable', 'Voice dependencies are unavailable. Check Voice settings and repair the AskRex installation if the problem continues.'],
  ['wake_model_unavailable', 'The wake-word model could not be loaded. Check the wake-word selection in Voice settings and try again.'],
  ['wake_model_inaccessible', 'The wake-word file could not be accessed. Check file permissions or choose an accessible file in Voice settings.'],
  ['wake_detector_inference_failed', 'The wake-word detector stopped processing audio. Check the wake-word selection in Voice settings, then start listening again.'],
  ['wake_listener_timeout', 'The wake-word listener did not start. Check the microphone and wake-word selection in Voice settings.']
])

function normalizeMicrophoneLabel(options: VoiceStartOptions | undefined): string | undefined {
  const label = typeof options?.microphoneLabel === 'string' ? options.microphoneLabel.trim() : ''
  return label ? label.slice(0, 256) : undefined
}

function resolveBridgeScript(scriptName: string): string {
  return resolveBridgePath(scriptName)
}

function normalizeBridgeVoiceState(state: string): string {
  if (state === 'thinking' || state === 'executing') return 'processing'
  if (state === 'done') return 'idle'
  return state
}

function formatVoiceStatus(status: string): string {
  return status.replace(/_/g, ' ').replace(/\b\w/g, (char) => char.toUpperCase())
}

function broadcastVoiceEvent(channel: string, data: unknown): void {
  for (const window of BrowserWindow.getAllWindows()) {
    const contents = window.webContents
    if (!contents.isDestroyed()) {
      contents.send(channel, data)
    }
  }
}

function setVoiceState(state: string): void {
  currentVoiceState = state
  if (state === 'error' || !voiceProcess) wakeDetector = undefined
  broadcastVoiceEvent('rex:voiceState', getCurrentVoiceUpdate())
}

function parseVoiceBridgeEvent(line: string): VoiceBridgeEvent | null {
  try {
    const parsed = JSON.parse(line) as unknown
    if (typeof parsed !== 'object' || parsed === null) return null
    const event = parsed as VoiceBridgeEvent
    return typeof event.type === 'string' ? event : null
  } catch {
    return null
  }
}

function handleVoiceReadyEvent(
  _event: VoiceBridgeEvent,
  context: VoiceBridgeEventContext
): void {
  appendElectronLog('INFO', 'GUI voice bridge reported wake listener ready', {
    event: 'voice_bridge_ready',
    pid: context.process.pid
  })
  context.settleStartup({ ok: true })
}

function handleVoiceStatusEvent(
  event: VoiceBridgeEvent,
  context: VoiceBridgeEventContext
): void {
  if (!event.status || !VOICE_STATUSES.has(event.status)) return
  context.setStartupStatus(event.status.replace(/_/g, ' '))
  appendElectronLog('DEBUG', 'GUI voice bridge status', {
    event: 'voice_bridge_status',
    status: event.status,
    pid: context.process.pid
  })
  broadcastVoiceEvent('rex:voiceStatus', {
    status: event.status,
    label: formatVoiceStatus(event.status)
  })
}

function handleVoiceTurnStatusEvent(event: VoiceBridgeEvent): void {
  if (
    !event.status ||
    typeof event.turn_id !== 'string' ||
    typeof event.sequence !== 'number' ||
    typeof event.terminal !== 'boolean'
  ) {
    return
  }
  broadcastVoiceEvent('rex:turnStatus', {
    turn_id: event.turn_id,
    sequence: event.sequence,
    status: event.status,
    terminal: event.terminal
  })
}

function handleVoiceLogEvent(event: VoiceBridgeEvent, context: VoiceBridgeEventContext): void {
  const code = event.extra?.event
  if (code === 'wakeword_detector_selected') {
    const backend = event.extra?.backend
    const fallbackReason = event.extra?.fallback_reason
    if (backend !== 'openwakeword' && backend !== 'custom_onnx' && backend !== 'custom_embedding') return
    if (fallbackReason !== null && (
      backend !== 'openwakeword' || (
        fallbackReason !== 'asset_missing_or_empty' && fallbackReason !== 'asset_load_failed' &&
        fallbackReason !== 'asset_unreadable' && fallbackReason !== 'custom_model_unreliable' &&
        fallbackReason !== 'builtin_keyword_unavailable'
      )
    )) return
    if (wakeDetector?.backend === backend && wakeDetector.fallbackReason === fallbackReason) return
    wakeDetector = { backend, fallbackReason }
    appendElectronLog('INFO', 'GUI wake-word detector selected', {
      event: code, backend, fallbackReason, pid: context.process.pid
    })
    broadcastVoiceEvent('rex:voiceState', getCurrentVoiceUpdate())
    return
  }
  if (typeof code === 'string' && VOICE_BRIDGE_LOG_EVENTS.has(code)) {
    appendElectronLog('INFO', 'GUI voice bridge milestone', { event: code, pid: context.process.pid })
  }
}

function handleVoiceStateEvent(
  event: VoiceBridgeEvent,
  context: VoiceBridgeEventContext
): void {
  if (!event.state || !VOICE_STATES.has(event.state)) return
  const normalizedState = normalizeBridgeVoiceState(event.state)
  setVoiceState(normalizedState)
  appendElectronLog('DEBUG', 'GUI voice bridge state', {
    event: 'voice_bridge_state',
    state: normalizedState,
    raw_state: event.state,
    pid: context.process.pid
  })
  if (normalizedState === 'wake_listening') {
    appendElectronLog('INFO', 'GUI voice bridge wake listen acknowledged', {
      event: 'voice_listen_acknowledged',
      pid: context.process.pid
    })
  }
}

function handleVoiceTranscriptEvent(
  event: VoiceBridgeEvent,
  context: VoiceBridgeEventContext
): void {
  const transcript = {
    text: event.text ?? '',
    role: event.role ?? 'rex',
    timestamp: event.timestamp ?? Date.now()
  }
  appendElectronLog('INFO', 'GUI voice bridge transcript event', {
    event: 'voice_bridge_transcript',
    role: transcript.role === 'user' || transcript.role === 'rex' ? transcript.role : 'unknown',
    text_chars: typeof transcript.text === 'string' ? transcript.text.length : 0,
    pid: context.process.pid
  })
  broadcastVoiceEvent('rex:voiceTranscript', transcript)
}

function handleVoiceErrorEvent(event: VoiceBridgeEvent, context: VoiceBridgeEventContext): void {
  const guidance = event.code && VOICE_ERROR_MESSAGES.get(event.code)
  const error = guidance || 'The voice session encountered a problem. Check your audio and wake-word selections in Voice settings.'
  appendElectronLog('ERROR', 'GUI voice bridge error event', {
    event: 'voice_bridge_error',
    code: guidance ? event.code : 'voice_pipeline_error',
    pid: context.process.pid
  })
  context.failStartup(error, event.code === 'wake_detector_inference_failed')
}

const VOICE_BRIDGE_EVENT_HANDLERS = new Map<string, VoiceBridgeEventHandler>([
  ['ready', handleVoiceReadyEvent],
  ['status', handleVoiceStatusEvent],
  ['turn_status', handleVoiceTurnStatusEvent],
  ['log', handleVoiceLogEvent],
  ['state', handleVoiceStateEvent],
  ['transcript', handleVoiceTranscriptEvent],
  ['error', handleVoiceErrorEvent]
])

function dispatchVoiceBridgeEvent(
  event: VoiceBridgeEvent,
  context: VoiceBridgeEventContext
): void {
  VOICE_BRIDGE_EVENT_HANDLERS.get(event.type)?.(event, context)
}

function killVoiceProcess(): void {
  const py = voiceProcess
  voiceProcess = null
  voiceStartup?.cancellation.abort()
  setVoiceState('idle')
  if (py) {
    appendElectronLog('INFO', 'Stopping GUI voice bridge process', {
      event: 'voice_bridge_stop_requested',
      pid: py.pid
    })
    try {
      py.stdin?.write(JSON.stringify({ command: 'stop' }) + '\n')
      py.stdin?.end()
    } catch {
      py.kill()
    }
  }
}

export function registerVoiceHandlers(session: ElectronSessionIdentity): void {
  ipcMain.handle(
    'rex:startVoice',
    async (event, options?: VoiceStartOptions): Promise<VoiceStartResult> => {
    if (voiceStartup) return voiceStartup.result
    if (voiceProcess) {
      const existingState = getCurrentVoiceState()
      if (existingState !== 'idle' && existingState !== 'error') {
        appendElectronLog('INFO', 'GUI wake listen request reused existing voice bridge process', {
          event: 'voice_listen_reused',
          pid: voiceProcess.pid,
          state: existingState
        })
        event.sender.send('rex:voiceState', getCurrentVoiceUpdate())
        return { ok: true }
      }
      appendElectronLog('WARNING', 'Restarting unarmed GUI voice bridge process', {
        event: 'voice_bridge_restart_unarmed',
        pid: voiceProcess.pid,
        state: existingState
      })
      killVoiceProcess()
    }

    const scriptPath = resolveBridgeScript('rex_voice_bridge.py')
    const voiceBridgeOptions = bridgeSpawnOptions()
    const microphoneLabel = normalizeMicrophoneLabel(options)
    appendElectronLog('INFO', 'GUI wake listen requested by renderer', {
      event: 'voice_listen_requested'
    })

    // A packaged bridge must not inherit arbitrary user-site modules.  The
    // managed runtime contains the bridge dependencies, so isolated mode is
    // both sufficient and required for the installed voice path.
    const bridgeArgs = app.isPackaged
      ? ['-I', scriptPath, '--user', session.userId]
      : [scriptPath, '--user', session.userId]
    if (microphoneLabel) {
      bridgeArgs.push('--microphone-label', microphoneLabel)
    }
    const py = spawn(resolvePythonCommand(), bridgeArgs, {
      ...voiceBridgeOptions,
      stdio: ['pipe', 'pipe', 'ignore']
    })

    voiceProcess = py
    setVoiceState('starting')
    appendElectronLog('INFO', 'GUI voice bridge process spawned', {
      event: 'voice_bridge_spawned',
      pid: py.pid
    })

    const cancellation = new AbortController()
    const result = new Promise<VoiceStartResult>((resolve) => {
      let startupSettled = false
      let startupStatus = 'starting bridge process'

      function settleStartup(result: VoiceStartResult): void {
        if (startupSettled) return
        startupSettled = true
        clearTimeout(startupTimer)
        if (voiceStartup?.cancellation === cancellation) voiceStartup = null
        appendElectronLog(result.ok ? 'INFO' : 'ERROR', 'GUI voice bridge startup settled', {
          event: 'voice_bridge_startup_settled',
          ok: result.ok,
          stage: startupStatus,
          pid: py.pid
        })
        resolve(result)
      }

      function failStartup(error: string, terminal = false): void {
        if (voiceProcess !== py) {
          settleStartup({ ok: false, error })
          return
        }
        broadcastVoiceEvent('rex:voiceError', { error })
        if (!startupSettled || terminal) {
          voiceProcess = null
          setVoiceState('error')
          try {
            py.kill()
          } catch {
            // Process may already be gone.
          }
          settleStartup({ ok: false, error })
        }
      }

      const startupTimer = setTimeout(() => {
        failStartup(`Voice bridge did not become ready within 90 seconds while ${startupStatus}. Check Voice settings and try again.`)
      }, 90_000)
      cancellation.signal.addEventListener('abort', () => {
        settleStartup({ ok: false, error: 'Voice startup was cancelled.' })
      }, { once: true })

      let lineBuffer = ''

      const bridgeEventContext: VoiceBridgeEventContext = {
        process: py,
        settleStartup,
        failStartup,
        setStartupStatus: (status) => {
          startupStatus = status
        }
      }

      py.stdout.on('data', (chunk: Buffer) => {
        if (voiceProcess !== py) return
        lineBuffer += chunk.toString()
        const lines = lineBuffer.split('\n')
        lineBuffer = lines.pop() ?? ''
        for (const line of lines) {
          if (voiceProcess !== py) break
          const event = parseVoiceBridgeEvent(line.trim())
          if (event) dispatchVoiceBridgeEvent(event, bridgeEventContext)
        }
      })

      py.on('close', (code) => {
        appendElectronLog('INFO', 'GUI voice bridge process closed', {
          event: 'voice_bridge_closed',
          code,
          pid: py.pid
        })
        if (voiceProcess === py) {
          voiceProcess = null
          if (startupSettled && code !== 0) {
            broadcastVoiceEvent('rex:voiceError', {
              error: 'Wake listening stopped unexpectedly. Check Voice settings and start listening again.'
            })
          }
          setVoiceState(startupSettled && code === 0 ? 'idle' : 'error')
        }
        if (!startupSettled) {
          settleStartup({
            ok: false,
            error: 'Voice bridge exited before wake-word mode was ready. Check Voice settings and try again.'
          })
        }
      })

      py.on('error', () => {
        appendElectronLog('ERROR', 'GUI voice bridge process failed to spawn', {
          event: 'voice_bridge_spawn_error',
          pid: py.pid
        })
        failStartup('Failed to start the voice bridge. Check Voice settings or repair the AskRex installation.')
      })
    })
    voiceStartup = { result, cancellation }
    return result
  })

  ipcMain.handle('rex:stopVoice', async (): Promise<{ ok: boolean }> => {
    killVoiceProcess()
    return { ok: true }
  })

  ipcMain.handle('rex:listVoices', async (_event, provider: string): Promise<{ ok: boolean; voices: unknown[]; error?: string }> => {
    const scriptPath = resolveBridgeScript('rex_voices_bridge.py')
    return new Promise((resolve) => {
      const py = spawn(resolvePythonCommand(), [scriptPath], {
        ...bridgeSpawnOptions(),
        stdio: ['pipe', 'pipe', 'pipe']
      })
      let stdout = ''
      let stderr = ''
      py.stdout.on('data', (chunk: Buffer) => {
        stdout += chunk.toString()
      })
      py.stderr.on('data', (chunk: Buffer) => {
        stderr += chunk.toString()
      })
      py.on('close', (code) => {
        if (code !== 0 && stdout.trim() === '') {
          resolve({
            ok: false,
            voices: [],
            error: stderr || `Bridge exited with code ${code}`
          })
          return
        }
        try {
          const result = JSON.parse(stdout.trim()) as {
            ok: boolean
            voices?: unknown[]
            error?: string
          }
          resolve({
            ok: result.ok,
            voices: result.voices ?? [],
            error: result.error
          })
        } catch {
          resolve({
            ok: false,
            voices: [],
            error: stderr || 'Failed to parse response'
          })
        }
      })
      py.on('error', (err) => {
        resolve({
          ok: false,
          voices: [],
          error: `Failed to start bridge: ${err.message}`
        })
      })
      py.stdin?.write(JSON.stringify({ provider }) + '\n')
      py.stdin?.end()
    })
  })

  ipcMain.handle('rex:previewVoice', async (_event, provider: string, voiceId: string): Promise<{ ok: boolean; audio_base64?: string; error?: string }> => {
    const scriptPath = resolveBridgeScript('rex_voice_sample_bridge.py')
    return new Promise((resolve) => {
      const py = spawn(resolvePythonCommand(), [scriptPath], {
        ...bridgeSpawnOptions(),
        stdio: ['pipe', 'pipe', 'pipe']
      })
      let stdout = ''
      let stderr = ''
      py.stdout.on('data', (chunk: Buffer) => {
        stdout += chunk.toString()
      })
      py.stderr.on('data', (chunk: Buffer) => {
        stderr += chunk.toString()
      })
      py.on('close', (code) => {
        if (code !== 0 && stdout.trim() === '') {
          resolve({
            ok: false,
            error: stderr || `Bridge exited with code ${code}`
          })
          return
        }
        try {
          const result = JSON.parse(stdout.trim()) as {
            ok: boolean
            audio_base64?: string
            error?: string
          }
          resolve(result)
        } catch {
          resolve({ ok: false, error: stderr || 'Failed to parse response' })
        }
      })
      py.on('error', (err) => {
        resolve({
          ok: false,
          error: `Failed to start bridge: ${err.message}`
        })
      })
      py.stdin?.write(JSON.stringify({ provider, voice_id: voiceId }) + '\n')
      py.stdin?.end()
    })
  })

  ipcMain.handle(
    'rex:synthesizeSpeech',
    async (
      _event,
      provider: string,
      voiceId: string,
      text: string
    ): Promise<{ ok: boolean; audio_base64?: string; error?: string }> => {
      const scriptPath = resolveBridgeScript('rex_voice_sample_bridge.py')
      return new Promise((resolve) => {
        const py = spawn(resolvePythonCommand(), [scriptPath], {
          ...bridgeSpawnOptions(),
          stdio: ['pipe', 'pipe', 'pipe']
        })
        let stdout = ''
        let stderr = ''
        py.stdout.on('data', (chunk: Buffer) => {
          stdout += chunk.toString()
        })
        py.stderr.on('data', (chunk: Buffer) => {
          stderr += chunk.toString()
        })
        py.on('close', (code) => {
          try {
            const result = JSON.parse(stdout.trim()) as {
              ok: boolean
              audio_base64?: string
              error?: string
            }
            resolve(result)
          } catch {
            resolve({
              ok: false,
              error: stderr || `Speech bridge exited with code ${code}`
            })
          }
        })
        py.on('error', (error) => {
          resolve({ ok: false, error: `Failed to start speech bridge: ${error.message}` })
        })
        py.stdin?.write(JSON.stringify({ provider, voice_id: voiceId, text, mode: 'response' }))
        py.stdin?.end()
      })
    }
  )

  ipcMain.handle(
    'rex:logVoiceTiming',
    (_event, turnId: string, stage: string, durationMs: number): { ok: boolean } => {
      appendElectronLog('INFO', 'Hold-to-Talk stage completed', {
        event: 'hold_to_talk_stage_timing',
        turn_id: turnId,
        stage,
        duration_ms: Math.max(0, Math.round(durationMs))
      })
      return { ok: true }
    }
  )

  ipcMain.handle(
    'rex:listWakeWords',
    async (): Promise<{
      ok: boolean
      wake_words: unknown[]
      error?: string
      warning?: string
    }> => {
      const scriptPath = resolveBridgeScript('rex_wakeword_list_bridge.py')
      return new Promise((resolve) => {
        const py = spawn(resolvePythonCommand(), [scriptPath], {
          ...bridgeSpawnOptions(),
          stdio: ['pipe', 'pipe', 'pipe']
        })
        let stdout = ''
        let stderr = ''
        py.stdout.on('data', (chunk: Buffer) => {
          stdout += chunk.toString()
        })
        py.stderr.on('data', (chunk: Buffer) => {
          stderr += chunk.toString()
        })
        py.on('close', (code) => {
          if (code !== 0 && stdout.trim() === '') {
            resolve({
              ok: false,
              wake_words: [],
              error: stderr || `Bridge exited with code ${code}`
            })
            return
          }
          try {
            const result = JSON.parse(stdout.trim()) as {
              ok: boolean
              wake_words?: unknown[]
              error?: string
              warning?: string
            }
            resolve({
              ok: result.ok,
              wake_words: result.wake_words ?? [],
              error: result.error,
              warning: result.warning
            })
          } catch {
            resolve({
              ok: false,
              wake_words: [],
              error: stderr || 'Failed to parse response'
            })
          }
        })
        py.on('error', (err) => {
          resolve({
            ok: false,
            wake_words: [],
            error: `Failed to start bridge: ${err.message}`
          })
        })
        py.stdin?.write('{}')
        py.stdin?.end()
      })
    }
  )

  ipcMain.handle(
    'rex:uploadCustomVoice',
    async (
      _event,
      filePath: string,
      voiceName: string
    ): Promise<{
      ok: boolean
      voice_id?: string
      voice_name?: string
      duration?: number
      error?: string
    }> => {
      const scriptPath = resolveBridgeScript('rex_voice_upload_bridge.py')
      return new Promise((resolve) => {
        const py = spawn(resolvePythonCommand(), [scriptPath], {
          ...bridgeSpawnOptions(),
          stdio: ['pipe', 'pipe', 'pipe']
        })
        let stdout = ''
        let stderr = ''
        py.stdout.on('data', (chunk: Buffer) => {
          stdout += chunk.toString()
        })
        py.stderr.on('data', (chunk: Buffer) => {
          stderr += chunk.toString()
        })
        py.on('close', (code) => {
          if (code !== 0 && stdout.trim() === '') {
            resolve({
              ok: false,
              error: stderr || `Bridge exited with code ${code}`
            })
            return
          }
          try {
            const result = JSON.parse(stdout.trim()) as {
              ok: boolean
              voice_id?: string
              voice_name?: string
              duration?: number
              error?: string
            }
            resolve(result)
          } catch {
            resolve({ ok: false, error: stderr || 'Failed to parse response' })
          }
        })
        py.on('error', (err) => {
          resolve({
            ok: false,
            error: `Failed to start bridge: ${err.message}`
          })
        })
        py.stdin?.write(JSON.stringify({ file_path: filePath, voice_name: voiceName }) + '\n')
        py.stdin?.end()
      })
    }
  )

  ipcMain.handle(
    'rex:previewWakeWordSample',
    async (
      _event,
      wakeWordId: string
    ): Promise<{
      ok: boolean
      audio_base64?: string
      has_sample?: boolean
      error?: string
    }> => {
      const scriptPath = resolveBridgeScript('rex_wakeword_sample_bridge.py')
      return new Promise((resolve) => {
        const py = spawn(resolvePythonCommand(), [scriptPath], {
          ...bridgeSpawnOptions(),
          stdio: ['pipe', 'pipe', 'pipe']
        })
        let stdout = ''
        let stderr = ''
        py.stdout.on('data', (chunk: Buffer) => {
          stdout += chunk.toString()
        })
        py.stderr.on('data', (chunk: Buffer) => {
          stderr += chunk.toString()
        })
        py.on('close', (code) => {
          if (code !== 0 && stdout.trim() === '') {
            resolve({
              ok: false,
              error: stderr || `Bridge exited with code ${code}`
            })
            return
          }
          try {
            const result = JSON.parse(stdout.trim()) as {
              ok: boolean
              audio_base64?: string
              has_sample?: boolean
              error?: string
            }
            resolve(result)
          } catch {
            resolve({ ok: false, error: stderr || 'Failed to parse response' })
          }
        })
        py.on('error', (err) => {
          resolve({
            ok: false,
            error: `Failed to start bridge: ${err.message}`
          })
        })
        py.stdin?.write(JSON.stringify({ wake_word_id: wakeWordId }) + '\n')
        py.stdin?.end()
      })
    }
  )

  ipcMain.handle(
    'rex:trainWakeWord',
    async (
      _event,
      phrase: string,
      positiveSamples: number[][],
      negativeSamples: number[][]
    ): Promise<{
      ok: boolean
      model_path?: string
      phrase?: string
      error?: string
    }> => {
      const scriptPath = resolveBridgeScript('rex_wakeword_train_bridge.py')
      return new Promise((resolve) => {
        const py = spawn(resolvePythonCommand(), [scriptPath], {
          ...bridgeSpawnOptions(),
          stdio: ['pipe', 'pipe', 'pipe']
        })
        let stdout = ''
        let stderr = ''
        py.stdout.on('data', (chunk: Buffer) => {
          stdout += chunk.toString()
        })
        py.stderr.on('data', (chunk: Buffer) => {
          stderr += chunk.toString()
        })
        py.on('close', (code) => {
          if (code !== 0 && stdout.trim() === '') {
            resolve({
              ok: false,
              error: stderr || `Bridge exited with code ${code}`
            })
            return
          }
          try {
            const result = JSON.parse(stdout.trim()) as {
              ok: boolean
              model_path?: string
              phrase?: string
              error?: string
            }
            resolve(result)
          } catch {
            resolve({ ok: false, error: stderr || 'Failed to parse response' })
          }
        })
        py.on('error', (err) => {
          resolve({
            ok: false,
            error: `Failed to start bridge: ${err.message}`
          })
        })
        py.stdin?.write(
          JSON.stringify({
            phrase,
            positive_samples: positiveSamples,
            negative_samples: negativeSamples
          }) + '\n'
        )
        py.stdin?.end()
      })
    }
  )

  ipcMain.handle('rex:getVoiceEnrollments', async (): Promise<BridgeResult<{ active_user_id: string; enrollments: unknown[] }>> => {
    return callEnrollmentBridge({
      ...privateSessionPayload(session, { action: 'list' })
    }) as Promise<BridgeResult<{ active_user_id: string; enrollments: unknown[] }>>
  })

  ipcMain.handle('rex:enrollVoice', async (_event, userId: string, samples: number[][]): Promise<BridgeResult<{ enrollment?: unknown }>> => {
    if (userId !== session.userId) {
      return {
        ok: false,
        error: 'Voice enrollment must match the authenticated Electron user'
      }
    }
    return callEnrollmentBridge(
      privateSessionPayload(session, {
        action: 'enroll',
        user_id: session.userId,
        samples
      })
    )
  })

  ipcMain.handle('rex:deleteVoiceEnrollment', async (_event, userId: string): Promise<BridgeResult<{ deleted?: boolean }>> => {
    if (userId !== session.userId) {
      return {
        ok: false,
        error: 'Voice enrollment must match the authenticated Electron user'
      }
    }
    return callEnrollmentBridge(
      privateSessionPayload(session, {
        action: 'delete',
        user_id: session.userId
      })
    )
  })
}

export function getCurrentVoiceState(): string {
  if ((!voiceProcess || voiceProcess.exitCode !== null) && currentVoiceState !== 'error') {
    return 'idle'
  }
  return currentVoiceState
}

export function getCurrentVoiceUpdate(): VoiceStateUpdate {
  const state = getCurrentVoiceState()
  return wakeDetector && state !== 'idle' && state !== 'error'
    ? { state, wakeDetector }
    : { state }
}

function callEnrollmentBridge(payload: Record<string, unknown>): Promise<BridgeResult<Record<string, unknown>>> {
  const scriptPath = resolveBridgeScript('rex_voice_enrollment_bridge.py')
  return new Promise((resolve) => {
    const py = spawn(resolvePythonCommand(), [scriptPath], {
      ...bridgeSpawnOptions(),
      stdio: ['pipe', 'pipe', 'pipe']
    })
    let stdout = ''
    let stderr = ''

    py.stdout.on('data', (chunk: Buffer) => {
      stdout += chunk.toString()
    })
    py.stderr.on('data', (chunk: Buffer) => {
      stderr += chunk.toString()
    })
    py.on('close', (code) => {
      if (code !== 0 && stdout.trim() === '') {
        resolve({
          ok: false,
          error: stderr || `Bridge exited with code ${code}`
        })
        return
      }
      try {
        resolve(JSON.parse(stdout.trim()) as BridgeResult<Record<string, unknown>>)
      } catch {
        resolve({ ok: false, error: stderr || 'Failed to parse response' })
      }
    })
    py.on('error', (err) => {
      resolve({ ok: false, error: `Failed to start bridge: ${err.message}` })
    })
    py.stdin?.write(JSON.stringify(payload) + '\n')
    py.stdin?.end()
  })
}
