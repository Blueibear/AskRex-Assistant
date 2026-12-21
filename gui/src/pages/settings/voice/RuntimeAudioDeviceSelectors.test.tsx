import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { expect, it, vi } from 'vitest'
import { RuntimeAudioDeviceSelectors, type RuntimeAudioInventory } from './RuntimeAudioDeviceSelectors'

function renderInventory(inventory: RuntimeAudioInventory): string {
  return renderToStaticMarkup(
    <RuntimeAudioDeviceSelectors
      form={{ microphoneDeviceIndex: 3, speakerDeviceIndex: 4 }}
      inventory={inventory}
      onRefresh={vi.fn()}
      onChange={vi.fn()}
      savedField={null}
    />,
  )
}

it('shows missing saved devices as selected and lists them by name after a fresh scan', () => {
  const missing = renderInventory({ status: 'ready', devices: [] })
  expect(missing).toContain('No audio devices were found.')
  expect(missing).toContain('<option value="3" disabled="" selected="">Saved microphone unavailable</option>')
  expect(missing).toContain('<option value="4" disabled="" selected="">Saved speaker unavailable</option>')

  const refreshed = renderInventory({
    status: 'ready',
    devices: [
      { index: 3, name: 'USB microphone', max_input_channels: 1, max_output_channels: 0 },
      { index: 4, name: 'USB speaker', max_input_channels: 0, max_output_channels: 2 },
    ],
  })
  expect(refreshed).toContain('<option value="3" selected="">USB microphone</option>')
  expect(refreshed).toContain('<option value="4" selected="">USB speaker</option>')
  expect(refreshed).not.toContain('disabled=""')
})

it('distinguishes an incomplete scan from an empty device list', () => {
  const checking = renderInventory({ status: 'checking' })
  expect(checking).toMatch(/<button[^>]*disabled=""[^>]*>Refresh audio devices/)
  expect(checking).toContain('Checking audio devices')

  const unavailable = renderInventory({ status: 'unavailable' })
  expect(unavailable).toContain('Could not list audio devices.')
  expect(unavailable).toContain('Saved microphone not checked')
  expect(unavailable).not.toContain('No audio devices were found.')
  expect(unavailable).not.toMatch(/<button[^>]*disabled=""[^>]*>Refresh audio devices/)
})
