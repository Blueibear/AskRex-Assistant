import { fileURLToPath } from 'node:url'
import { beforeEach, describe, expect, it, vi } from 'vitest'

const { mockReadRexConfig } = vi.hoisted(() => ({
  mockReadRexConfig: vi.fn(),
}))

vi.mock('../src/main/configStore', () => ({
  readRexConfig: mockReadRexConfig,
  getConfigDir: () => 'C:\\AskRex\\config',
}))

import { buildVoiceSettings, buildWakeWordStatus } from '../src/main/voiceSettings'

describe('background voice preference authority', () => {
  beforeEach(() => {
    mockReadRexConfig.mockReset()
  })

  it('reads setup background voice consent from canonical runtime config', () => {
    mockReadRexConfig.mockReturnValue({
      runtime: { background_voice_enabled: true },
    })

    expect(buildVoiceSettings({}).backgroundVoiceEnabled).toBe(true)
  })

  it('treats missing or non-boolean runtime consent as disabled', () => {
    mockReadRexConfig.mockReturnValue({ runtime: { background_voice_enabled: 'yes' } })
    expect(buildVoiceSettings({}).backgroundVoiceEnabled).toBe(false)
  })

  it('reads canonical Python audio device indices for replacement-device recovery', () => {
    mockReadRexConfig.mockReturnValue({
      audio: { input_device_index: 4, output_device_index: 7 },
    })

    const voice = buildVoiceSettings({})
    expect(voice.microphoneDeviceIndex).toBe(4)
    expect(voice.speakerDeviceIndex).toBe(7)
  })

  it('reports built-in wake as configuration instead of active listening', () => {
    mockReadRexConfig.mockReturnValue({})

    expect(buildWakeWordStatus({})).toMatchObject({
      status: 'built_in',
      statusLabel: 'Built-in wake word configured',
      detail: expect.stringContaining('checked when listening starts'),
    })
  })

  it('does not imply a missing explicit ONNX path can fall back at startup', () => {
    const missingFile = fileURLToPath(new URL('./missing-private-model.onnx', import.meta.url))
    mockReadRexConfig.mockReturnValue({
      wakeword: { backend: 'custom_onnx', model_path: missingFile },
    })

    const status = buildWakeWordStatus({})
    expect(status.status).toBe('missing_asset')
    expect(status.detail).toContain('Choose an existing ONNX model file')
    expect(status).not.toHaveProperty('fallbackActive')
    expect(status).not.toHaveProperty('assetPath')
  })

  it('distinguishes a custom file from a directory and leaves validation to startup', () => {
    mockReadRexConfig.mockReturnValue({})
    const settings = { wakeWordBackend: 'custom_onnx' }
    const directory = fileURLToPath(new URL('.', import.meta.url))
    const file = fileURLToPath(import.meta.url)

    expect(buildWakeWordStatus({ ...settings, wakeWordModelPath: directory }).assetExists).toBe(false)
    const status = buildWakeWordStatus({ ...settings, wakeWordModelPath: file })
    expect(status.assetExists).toBe(true)
    expect(status.detail).toContain('Runtime validation happens when the voice loop starts')
  })
})
