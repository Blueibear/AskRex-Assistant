import { useEffect, useRef, useState, type ReactElement } from 'react'
import type { DesktopSuggestionReview } from '../../types/ipc'

export function DeferredSuggestionReview(): ReactElement {
  const active = useRef<string | null>(null)
  const [loading, setLoading] = useState(false)
  const [result, setResult] = useState<DesktopSuggestionReview | null>(null)

  useEffect(() => {
    function retire(): void {
      const id = active.current
      active.current = null
      if (id) void window.rex.cancelDesktopSuggestionReview(id).catch(() => undefined)
    }
    function hide(): void {
      retire()
      setLoading(false)
      setResult(null)
    }
    window.addEventListener('blur', hide)
    return () => {
      window.removeEventListener('blur', hide)
      retire()
    }
  }, [])

  async function review(): Promise<void> {
    if (active.current) return
    const id = crypto.randomUUID()
    active.current = id
    setLoading(true)
    setResult(null)
    try {
      const response = await window.rex.reviewDesktopSuggestions(id)
      if (active.current === id) setResult(response)
    } catch {
      if (active.current === id) setResult({ status: 'unavailable' })
    } finally {
      if (active.current === id) {
        active.current = null
        setLoading(false)
      }
    }
  }

  return (
    <div className="mt-4 space-y-2 border-t border-border pt-3">
      <button type="button" disabled={loading} onClick={() => void review()}
        className="rounded-md border border-border px-3 py-1.5 text-sm text-text-primary disabled:opacity-50">
        Review deferred suggestions
      </button>
      <div role="status" className="text-xs text-text-secondary">
        {loading && 'Checking for deferred suggestions…'}
        {result?.status === 'unavailable' && 'Suggestions are unavailable. Check that Rex Core is running.'}
        {result?.status === 'ready' && result.items.length === 0 && 'You have no deferred suggestions to review.'}
      </div>
      {result?.status === 'ready' && result.items.length > 0 && (
        <ul className="list-disc space-y-1 pl-5 text-sm text-text-primary">
          {result.items.map((item, index) => <li className="break-words" key={index}>{item}</li>)}
        </ul>
      )}
    </div>
  )
}
