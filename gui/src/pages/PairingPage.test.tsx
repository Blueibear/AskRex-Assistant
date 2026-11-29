import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { expect, it } from 'vitest'
import { PairingPage } from './PairingPage'

it('shows the supported paired feeds and starts every optional grant unchecked', () => {
  const html = renderToStaticMarkup(<PairingPage />)
  expect(html).toContain('see your scheduled tasks and reminders')
  expect(html).toContain('view and mark your notifications as read')
  expect(html).toContain('see detailed Rex system status')
  expect(html).toContain('see your workflow draft titles')
  expect(html).toContain('see pending draft reviews in Automations')
  const options = html.match(/<input[^>]+type="checkbox"[^>]*>/g) ?? []
  expect(options).toHaveLength(8)
  expect(options.every((option) => !option.includes('checked'))).toBe(true)
})
