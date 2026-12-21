import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { createMemoryRouter, RouterProvider } from 'react-router-dom'
import { expect, it } from 'vitest'
import { ToastProvider } from '../components/ui/Toast'
import { SettingsPage } from './SettingsPage'

it('selects Voice when the route changes within the open Settings page', async () => {
  const router = createMemoryRouter([{ path: '/settings', element: <SettingsPage /> }], {
    initialEntries: ['/settings?section=about'],
  })
  const render = (): string => renderToStaticMarkup(
    <ToastProvider><RouterProvider router={router} /></ToastProvider>,
  )
  const activeCategory = (html: string): string | undefined =>
    html.match(/<button aria-current="page"[^>]*>.*?<\/span>([^<]+)<\/button>/)?.[1]

  try {
    expect(activeCategory(render())).toBe('About')
    await router.navigate('/settings?section=voice', { replace: true })
    expect(activeCategory(render())).toBe('Voice')
  } finally {
    router.dispose()
  }
})
