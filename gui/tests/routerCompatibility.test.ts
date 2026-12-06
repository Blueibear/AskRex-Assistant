import { createElement as h } from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter, NavLink, Route, Routes, matchRoutes } from 'react-router-dom'
import { describe, expect, it } from 'vitest'

// The desktop renderer uses only absolute routes, NavLink and Routes. This
// renders those exact APIs under the installed React Router release so a
// dependency upgrade cannot silently change route matching or active links.
const appPaths = ['/home', '/home/devices', '/settings', '/settings/home-assistant', '/notifications']

function renderAt(path: string): string {
  return renderToString(
    h(
      MemoryRouter,
      { initialEntries: [path] },
      h(NavLink, {
        to: '/settings',
        className: ({ isActive }: { isActive: boolean }) => (isActive ? 'nav-active' : 'nav-idle')
      }, 'Settings'),
      h(
        Routes,
        null,
        ...appPaths.map((routePath) =>
          h(Route, { key: routePath, path: routePath, element: h('main', { 'data-route': routePath }) })
        )
      )
    )
  )
}

describe('desktop router compatibility', () => {
  it('matches each absolute desktop route exactly', () => {
    for (const path of appPaths) {
      const html = renderAt(path)
      expect(html).toContain(`data-route="${path}"`)
      expect(html.match(/data-route=/g)?.length).toBe(1)
    }
  })

  it('marks the parent Settings link active for nested settings routes only', () => {
    expect(renderAt('/settings/home-assistant')).toContain('nav-active')
    expect(renderAt('/settings')).toContain('nav-active')
    expect(renderAt('/home')).toContain('nav-idle')
  })

  it('renders no route for unknown or traversal-shaped paths', () => {
    for (const path of ['/unknown', '/settings/../../etc', '/settings%2F..%2Fadmin']) {
      expect(renderAt(path)).not.toContain('data-route=')
    }
    expect(matchRoutes(appPaths.map((path) => ({ path })), '/unknown')).toBeNull()
  })
})
