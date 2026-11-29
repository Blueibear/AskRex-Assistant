import { describe, expect, it } from 'vitest'
import { readFileSync } from 'fs'
import { join } from 'path'

describe('wake-word microphone routing', () => {
  it('routes the device-label permission prompt through the foreground lease', () => {
    const page = readFileSync(join(__dirname, '../src/pages/VoicePage.tsx'), 'utf8')
    const voicePage = page.slice(page.indexOf('export function VoicePage'))
    const permission = voicePage.slice(voicePage.indexOf('const handleRequestMicPermission'), voicePage.indexOf('const onToggle'))

    expect(voicePage).toContain('const beginDeviceLabelCapture = useMicrophoneCapture()')
    expect(permission).toContain('beginDeviceLabelCapture({ audio: true, video: false })')
    expect(permission).toContain('if (!capture.signal.aborted)')
    expect(permission).toContain('capture.close()')
    expect(voicePage).not.toContain('getUserMedia')
  })

  it('propagates the selected microphone from the Voice page to the Python bridge', () => {
    const page = readFileSync(join(__dirname, '../src/pages/VoicePage.tsx'), 'utf8')
    const preload = readFileSync(join(__dirname, '../src/preload/index.ts'), 'utf8')
    const handler = readFileSync(join(__dirname, '../src/main/handlers/voice.ts'), 'utf8')
    const bridge = readFileSync(join(__dirname, '../../bridge/rex_voice_bridge.py'), 'utf8')

    expect(page).toContain('microphoneLabel')
    expect(page).toContain('selectedMicId')
    expect(preload).toContain(".invoke('rex:startVoice', options ?? {})")
    expect(handler).toContain("bridgeArgs.push('--microphone-label', microphoneLabel)")
    expect(handler).toContain("? ['-I', scriptPath, '--user', session.userId]")
    expect(bridge).toContain('_configured_input_device_index(active_settings)')
    expect(bridge).toContain('resolve_input_device_index_by_name(microphone_label)')
    expect(bridge).toContain('getattr(getattr(active_settings, "audio", None), "input_device", None)')
    expect(bridge).toContain('resolve_input_capture_rate(microphone_device_index, sample_rate)')
    expect(bridge).toContain('device_index=microphone_device_index')
    expect(bridge).toContain('capture_sample_rate=capture_sample_rate')
  })
})
