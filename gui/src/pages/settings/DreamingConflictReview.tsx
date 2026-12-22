import { useLayoutEffect, useRef, useState, type ReactElement } from 'react'
import type { DreamingReview } from '../../types/ipc'

export function DreamingConflictReview(): ReactElement {
  const active = useRef<symbol | null>(null)
  const [state, setState] = useState<DreamingReview | 'loading' | 'unavailable' | null>(null)

  useLayoutEffect(() => {
    const hide = (): void => {
      active.current = null
      setState(null)
    }
    window.addEventListener('blur', hide)
    return () => {
      active.current = null
      window.removeEventListener('blur', hide)
    }
  }, [])

  async function review(): Promise<void> {
    if (active.current || !document.hasFocus()) return
    const request = Symbol()
    active.current = request
    setState('loading')
    try {
      const result = await window.rex.reviewDreamingConflicts()
      if (active.current === request && document.hasFocus()) {
        setState(result.ok && result.dreaming_review ? result.dreaming_review : 'unavailable')
      }
    } catch {
      if (active.current === request && document.hasFocus()) setState('unavailable')
    } finally {
      if (active.current === request) {
        active.current = null
        if (!document.hasFocus()) setState(null)
      }
    }
  }

  const result = typeof state === 'object' ? state : null
  return (
    <div className="space-y-2">
      <button
        type="button"
        disabled={state === 'loading'}
        onClick={() => void review()}
        className="rounded-md border border-border px-3 py-1.5 text-sm text-text-primary disabled:opacity-50"
      >
        Review possible disagreements
      </button>
      <div role="status" className="text-xs text-text-secondary">
        {state === 'loading' && 'Checking saved rehearsal results...'}
        {state === 'unavailable' && 'Memory review is unavailable. You can try again.'}
        {result?.status === 'pending' && 'There are no current rehearsal results for these memories yet.'}
        {result?.status === 'ready' && (
          result.complete
            ? result.conflicts.length === 0 && 'No possible disagreements were found.'
            : 'The rehearsal is still in progress.'
        )}
        {result?.has_more && 'Showing the first 10 possible disagreements.'}
      </div>
      {!!result?.conflicts.length && (
        <ul className="space-y-2 text-sm text-text-primary">
          {result.conflicts.map((pair, pairIndex) => (
            <li key={pairIndex} className="space-y-2 rounded-md border border-border p-3">
              {pair.map((observation, observationIndex) => (
                <div key={observationIndex}>
                  <p className="break-words whitespace-pre-wrap"><bdi>{observation.text}</bdi></p>
                  <p className="text-xs text-text-secondary">
                    {observation.source === 'desktop' ? 'Desktop' : 'Command line'} ·{' '}
                    <time dateTime={observation.created_at}>
                      {new Date(observation.created_at).toLocaleString()}
                    </time>
                  </p>
                </div>
              ))}
            </li>
          ))}
        </ul>
      )}
    </div>
  )
}
