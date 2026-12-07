import React, { useEffect, useRef, useState, type ReactElement } from 'react'
import type { TurnDiagnosticExport, TurnDiagnosticPreview } from '../../types/ipc'

const OUTCOME_LABELS: Record<string, string> = {
  completed: 'Finished',
  empty: 'Finished with nothing to say',
  failed: 'Failed',
  cancelled: 'Cancelled',
  timeout: 'Timed out'
}

/** Matches the main process: how long focus may take to return after its native dialogs. */
const FOCUS_RETURN_GRACE_MS = 750

const EXPORT_MESSAGES: Record<Exclude<TurnDiagnosticExport['status'], 'saved'>, string> = {
  cancelled: 'Nothing was saved.',
  expired: 'This preview is too old to save. Show it again first.',
  unverified: 'The file was written but could not be read back, so it may be incomplete.',
  unavailable: 'The diagnostic could not be saved. Show it again and retry.'
}

/**
 * Shows the signed-in owner's latest finished turn from Rex Core's opt-in recorder.
 * The preview belongs to this visit only: leaving the window discards it.
 */
export function TurnDiagnosticsPreview(): ReactElement {
  const visit = useRef<string | null>(null)
  const busy = useRef(false)
  const reviewing = useRef(false)
  const hideVisit = useRef<() => void>(() => undefined)
  const focusCheck = useRef<number | undefined>(undefined)
  const [loading, setLoading] = useState(false)
  const [saving, setSaving] = useState(false)
  const [preview, setPreview] = useState<TurnDiagnosticPreview | null>(null)
  const [saved, setSaved] = useState<TurnDiagnosticExport | null>(null)

  useEffect(() => {
    function retire(): void {
      const id = visit.current
      visit.current = null
      busy.current = false
      if (id) void window.rex.cancelTurnDiagnostics(id).catch(() => undefined)
    }
    // keepOutcome leaves a finished save's content-free result visible after the preview goes.
    function hide(keepOutcome = false): void {
      // Electron main owns focus handling while its native save review is open.
      if (reviewing.current) return
      retire()
      setLoading(false)
      setSaving(false)
      setPreview(null)
      if (!keepOutcome) setSaved(null)
    }
    const onBlur = (): void => hide()
    hideVisit.current = () => hide(true)
    window.addEventListener('blur', onBlur)
    return () => {
      window.removeEventListener('blur', onBlur)
      window.clearTimeout(focusCheck.current)
      hideVisit.current = () => undefined
      retire()
    }
  }, [])

  async function show(): Promise<void> {
    if (busy.current) return
    const previous = visit.current
    if (previous) void window.rex.cancelTurnDiagnostics(previous).catch(() => undefined)
    const id = crypto.randomUUID()
    visit.current = id
    busy.current = true
    setLoading(true)
    setPreview(null)
    setSaved(null)
    try {
      const response = await window.rex.previewTurnDiagnostics(id)
      if (visit.current === id) setPreview(response)
    } catch {
      if (visit.current === id) setPreview({ status: 'unavailable' })
    } finally {
      if (visit.current === id) {
        busy.current = false
        setLoading(false)
      }
    }
  }

  async function save(): Promise<void> {
    const id = visit.current
    if (!id || busy.current) return
    busy.current = true
    reviewing.current = true
    setSaving(true)
    setSaved(null)
    try {
      const response = await window.rex.exportTurnDiagnostics(id)
      if (visit.current === id) setSaved(response)
    } catch {
      if (visit.current === id) setSaved({ status: 'unavailable' })
    } finally {
      reviewing.current = false
      if (visit.current === id) {
        busy.current = false
        setSaving(false)
      }
      // A blur during the native dialogs was deferred; leave the visit if focus never returns.
      window.clearTimeout(focusCheck.current)
      focusCheck.current = window.setTimeout(() => {
        if (!document.hasFocus()) hideVisit.current()
      }, FOCUS_RETURN_GRACE_MS)
    }
  }

  return (
    <TurnDiagnosticsView loading={loading} saving={saving} preview={preview} saved={saved}
      onShow={() => void show()} onSave={() => void save()} />
  )
}

interface TurnDiagnosticsViewProps {
  loading: boolean
  saving: boolean
  preview: TurnDiagnosticPreview | null
  saved: TurnDiagnosticExport | null
  onShow: () => void
  onSave: () => void
}

/** Presentation only: every value shown comes from the main-process projection. */
export function TurnDiagnosticsView(
  { loading, saving, preview, saved, onShow, onSave }: TurnDiagnosticsViewProps
): ReactElement {
  const trace = preview?.status === 'ready' ? preview.trace : null
  return (
    <div className="border-t border-border pt-6 mt-6">
      <h3 className="mb-1 text-sm font-semibold text-text-primary">Turn diagnostics</h3>
      <p className="mb-4 text-xs text-text-secondary">
        Shows where your most recent request to Rex stopped, using stage names and timings only.
        It never includes what you said or what Rex replied.
      </p>
      <button type="button" disabled={loading || saving} onClick={onShow}
        className="rounded-lg border border-border bg-bg px-4 py-2 text-sm font-medium text-text-primary transition-colors hover:bg-surface-raised disabled:opacity-50 focus:outline-none">
        Show my latest turn
      </button>
      <div role="status" className="mt-3 text-xs text-text-secondary">
        {loading && 'Checking Rex Core…'}
        {preview?.status === 'unavailable' &&
          'Turn diagnostics are unavailable. Check that Rex Core is running and you are signed in.'}
        {preview?.status === 'ready' && !preview.enabled &&
          'Turn diagnostics are turned off in Rex settings, so nothing has been recorded.'}
        {preview?.status === 'ready' && preview.enabled && !trace &&
          'No finished turn of yours was recorded in the last 15 minutes.'}
      </div>
      {trace && (
        <div className="mt-2 space-y-3 rounded-lg border border-border p-3 text-sm text-text-primary">
          <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1 text-xs">
            <dt className="text-text-secondary">Outcome</dt>
            <dd>{OUTCOME_LABELS[trace.outcome] ?? trace.outcome}</dd>
            <dt className="text-text-secondary">Observed at stage</dt>
            <dd>{trace.failingStage ?? 'None'}</dd>
            <dt className="text-text-secondary">Started from</dt>
            <dd>{trace.source ?? 'Unknown'}</dd>
          </dl>
          <div>
            <h4 className="text-xs font-semibold">What was observed</h4>
            <ul className="list-disc space-y-1 pl-5 text-xs">
              {trace.facts.map((fact, index) => <li className="break-words" key={index}>{fact}</li>)}
            </ul>
          </div>
          {trace.nextEvidence.length > 0 && (
            <div>
              <h4 className="text-xs font-semibold">What to check next</h4>
              <ul className="list-disc space-y-1 pl-5 text-xs">
                {trace.nextEvidence.map((item, index) => <li className="break-words" key={index}>{item}</li>)}
              </ul>
            </div>
          )}
          <details className="text-xs">
            <summary className="cursor-pointer">Timeline ({trace.events.length} events)</summary>
            <table className="mt-2 w-full text-left">
              <thead>
                <tr><th scope="col">After</th><th scope="col">Stage</th><th scope="col">Details</th></tr>
              </thead>
              <tbody>
                {trace.events.map((event, index) => (
                  <tr key={index}>
                    <td>{event.offsetMs.toFixed(0)} ms</td>
                    <td>{event.origin === 'turn' ? event.name : `${event.origin}: ${event.name}`}</td>
                    <td>{Object.entries(event.details).map(([key, value]) => `${key} ${value}`).join(', ')}</td>
                  </tr>
                ))}
              </tbody>
            </table>
            {trace.truncated && <p className="mt-1">Some middle events were not kept.</p>}
          </details>
          <button type="button" disabled={saving || loading} onClick={onSave}
            className="rounded-lg border border-border bg-bg px-4 py-2 text-xs font-medium text-text-primary transition-colors hover:bg-surface-raised disabled:opacity-50 focus:outline-none">
            Save to a file…
          </button>
          <div role="status" className="text-xs text-text-secondary">
            {saving && 'Waiting for your review…'}
          </div>
        </div>
      )}
      {saved && (
        <div role="status" className="mt-2 text-xs text-text-secondary">
          {saved.status === 'saved'
            ? `Saved ${saved.fileName} and confirmed it reads back correctly.`
            : EXPORT_MESSAGES[saved.status]}
        </div>
      )}
    </div>
  )
}
