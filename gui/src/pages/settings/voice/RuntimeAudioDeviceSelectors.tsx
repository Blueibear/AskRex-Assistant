import React from 'react'
import type { SetupAudioDevice, VoiceSettings } from '../../../types/ipc'
import { SavedIndicator } from '../shared'

export type RuntimeAudioInventory =
  | { status: 'checking' | 'unavailable' }
  | { status: 'ready'; devices: SetupAudioDevice[] }

interface RuntimeAudioDeviceSelectorsProps {
  form: Pick<VoiceSettings, 'microphoneDeviceIndex' | 'speakerDeviceIndex'>
  inventory: RuntimeAudioInventory
  onRefresh: () => void
  savedField: keyof VoiceSettings | null
  onChange: <K extends keyof VoiceSettings>(field: K, value: VoiceSettings[K]) => void
}

export function RuntimeAudioDeviceSelectors({
  form,
  inventory,
  onRefresh,
  savedField,
  onChange,
}: RuntimeAudioDeviceSelectorsProps): React.ReactElement {
  const devices = inventory.status === 'ready' ? inventory.devices : []
  const checking = inventory.status === 'checking'
  const microphones = devices.filter((device) => device.max_input_channels > 0)
  const speakers = devices.filter((device) => device.max_output_channels > 0)
  const microphoneUnlisted = form.microphoneDeviceIndex !== null &&
    !microphones.some((device) => device.index === form.microphoneDeviceIndex)
  const speakerUnlisted = form.speakerDeviceIndex !== null &&
    !speakers.some((device) => device.index === form.speakerDeviceIndex)

  return (
    <>
      <div className="mb-4 flex items-center gap-3">
        <button
          type="button"
          onClick={onRefresh}
          disabled={checking}
          className="rounded-lg border border-border px-3 py-2 text-sm disabled:opacity-50"
        >
          Refresh audio devices
        </button>
        <span role="status" className="text-xs text-text-secondary">
          {checking && 'Checking audio devices...'}
          {inventory.status === 'unavailable' && 'Could not list audio devices. Reconnect the device and try again.'}
          {inventory.status === 'ready' && devices.length === 0 && 'No audio devices were found.'}
        </span>
      </div>
      <div className="mb-5">
        <div className="flex items-center justify-between mb-1.5">
          <label htmlFor="microphoneDeviceIndex" className="text-sm font-medium text-text-primary">
            Microphone
          </label>
          <SavedIndicator visible={savedField === 'microphoneDeviceIndex'} />
        </div>
        <select
          id="microphoneDeviceIndex"
          value={form.microphoneDeviceIndex ?? ''}
          disabled={checking}
          onChange={(event) =>
            onChange(
              'microphoneDeviceIndex',
              event.target.value === '' ? null : Number(event.target.value),
            )
          }
          className="w-full bg-surface-raised border border-border rounded-lg px-3 py-2 text-sm text-text-primary focus:outline-none focus:ring-2 focus:ring-accent"
        >
          <option value="">System default</option>
          {microphoneUnlisted && (
            <option value={form.microphoneDeviceIndex ?? ''} disabled>
              {inventory.status === 'ready' ? 'Saved microphone unavailable' : 'Saved microphone not checked'}
            </option>
          )}
          {microphones.map((device) => (
            <option key={device.index} value={device.index}>
              {device.name}
            </option>
          ))}
        </select>
        <p className="mt-1 text-xs text-text-secondary">
          Changing this restarts only the Voice Agent so Rex can recover from a disconnected microphone.
        </p>
      </div>

      <div className="mb-5">
        <div className="flex items-center justify-between mb-1.5">
          <label htmlFor="speakerDeviceIndex" className="text-sm font-medium text-text-primary">
            Speaker
          </label>
          <SavedIndicator visible={savedField === 'speakerDeviceIndex'} />
        </div>
        <select
          id="speakerDeviceIndex"
          value={form.speakerDeviceIndex ?? ''}
          disabled={checking}
          onChange={(event) =>
            onChange(
              'speakerDeviceIndex',
              event.target.value === '' ? null : Number(event.target.value),
            )
          }
          className="w-full bg-surface-raised border border-border rounded-lg px-3 py-2 text-sm text-text-primary focus:outline-none focus:ring-2 focus:ring-accent"
        >
          <option value="">System default</option>
          {speakerUnlisted && (
            <option value={form.speakerDeviceIndex ?? ''} disabled>
              {inventory.status === 'ready' ? 'Saved speaker unavailable' : 'Saved speaker not checked'}
            </option>
          )}
          {speakers.map((device) => (
            <option key={device.index} value={device.index}>
              {device.name}
            </option>
          ))}
        </select>
        <p className="mt-1 text-xs text-text-secondary">
          Changing this restarts only the Voice Agent so playback recovery does not interrupt Rex Core.
        </p>
      </div>
    </>
  )
}
