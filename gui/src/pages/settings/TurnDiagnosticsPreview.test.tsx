import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it, vi } from 'vitest'
import type { TurnDiagnosticExport, TurnDiagnosticPreview, TurnDiagnosticTrace } from '../../types/ipc'
import { TurnDiagnosticsView } from './TurnDiagnosticsPreview'

const trace: TurnDiagnosticTrace = {
  source: 'electron', outcome: 'failed', turns: 1, truncated: true, droppedDetails: 0,
  events: [
    { origin: 'turn', name: 'model_progress', offsetMs: 12.4, durationMs: null, details: { status: 'started' } },
    { origin: 'verification', name: 'independent_verification', offsetMs: 30, durationMs: 4, details: { outcome: 'unverified' } },
    { origin: 'resource', name: 'warm_lease', offsetMs: 31, durationMs: 812, details: { admission: 'loaded', wait: 'waited' } }
  ],
  failingStage: 'model',
  facts: ['The turn ended failed after the model stage.'],
  nextEvidence: ['Check the configured model provider.'],
  completeTimeline: false
}

function render(
  preview: TurnDiagnosticPreview | null, saved: TurnDiagnosticExport | null = null, loading = false
): string {
  return renderToStaticMarkup(
    <TurnDiagnosticsView loading={loading} saving={false} preview={preview} saved={saved}
      onShow={vi.fn()} onSave={vi.fn()} />
  )
}

describe('TurnDiagnosticsView (C4)', () => {
  it('offers only the read action before the owner asks', () => {
    const html = render(null)
    expect(html).toContain('Show my latest turn')
    expect(html).not.toContain('Save to a file')
  })

  it('distinguishes unavailable, off and nothing recorded', () => {
    expect(render({ status: 'unavailable' })).toContain('Turn diagnostics are unavailable')
    expect(render({ status: 'ready', enabled: false, trace: null })).toContain('turned off')
    const empty = render({ status: 'ready', enabled: true, trace: null })
    expect(empty).toContain('No finished turn of yours')
    expect(empty).not.toContain('Save to a file')
  })

  it('shows observed facts, next checks and a truncation note', () => {
    const html = render({ status: 'ready', enabled: true, trace })
    expect(html).toContain('Failed')
    expect(html).toContain('The turn ended failed after the model stage.')
    expect(html).toContain('Check the configured model provider.')
    expect(html).toContain('verification: independent_verification')
    expect(html).toContain('resource: warm_lease')
    expect(html).toContain('admission loaded, wait waited')
    expect(html).toContain('Some middle events were not kept.')
    expect(html).toContain('Save to a file')
  })

  it('claims a saved file only when the main process read it back', () => {
    const ready = { status: 'ready', enabled: true, trace } as const
    expect(render(ready, { status: 'saved', fileName: 'turn.json', sha256: 'a'.repeat(64) }))
      .toContain('Saved turn.json and confirmed it reads back correctly.')
    const unverified = render(ready, { status: 'unverified' })
    expect(unverified).toContain('could not be read back')
    expect(unverified).not.toContain('Saved ')
    expect(render(ready, { status: 'cancelled' })).toContain('Nothing was saved.')
    expect(render(ready, { status: 'expired' })).toContain('too old to save')
  })

  it('keeps a confirmed save visible after the preview itself is discarded', () => {
    const html = render(null, { status: 'saved', fileName: 'turn.json', sha256: 'b'.repeat(64) })
    expect(html).toContain('Saved turn.json and confirmed it reads back correctly.')
    expect(html).not.toContain('What was observed')
    expect(html).not.toContain('Save to a file')
  })
})
