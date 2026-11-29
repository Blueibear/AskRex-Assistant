import { useEffect, useRef, useState, type FormEvent, type ReactElement } from 'react'
import type { WorkspaceAgent } from '../../types/ipc'

export function DesktopAgentComposer({ agent }: { agent: WorkspaceAgent }): ReactElement {
  const [text, setText] = useState('')
  const [busy, setBusy] = useState(false)
  const [status, setStatus] = useState('')
  const [reply, setReply] = useState('')
  const currentRequest = useRef<string | null>(null)

  useEffect(() => {
    function retire(): void {
      const id = currentRequest.current
      currentRequest.current = null
      if (id) void window.rex.cancelDesktopAgent(id).catch(() => undefined)
    }

    function onBlur(): void {
      setStatus(currentRequest.current ? 'Run closed when AskRex lost focus.' : '')
      if (currentRequest.current) {
        setBusy(false)
      }
      setReply('')
      retire()
    }

    window.addEventListener('blur', onBlur)
    return () => {
      window.removeEventListener('blur', onBlur)
      retire()
    }
  }, [])

  async function submit(event: FormEvent<HTMLFormElement>): Promise<void> {
    event.preventDefault()
    if (currentRequest.current || !text.trim()) return
    const id = crypto.randomUUID()
    currentRequest.current = id
    setBusy(true)
    setReply('')
    setStatus('Running local agent')
    try {
      const result = await window.rex.runDesktopAgent(id, agent.agentId, agent.scope, text)
      if (currentRequest.current !== id) return
      if (result.status === 'ready') {
        setReply(result.reply)
        setStatus('Reply ready')
      } else {
        setStatus('Agent unavailable. Check that Rex Core is running and workspace access is current.')
      }
    } catch {
      if (currentRequest.current === id) setStatus('AskRex could not run this agent.')
    } finally {
      if (currentRequest.current === id) {
        currentRequest.current = null
        setBusy(false)
      }
    }
  }

  function cancel(): void {
    const id = currentRequest.current
    if (!id) return
    currentRequest.current = null
    setBusy(false)
    setStatus('Run closed')
    void window.rex.cancelDesktopAgent(id).catch(() => undefined)
  }

  return (
    <form className="space-y-2" onSubmit={(event) => void submit(event)}>
      <label className="block">
        <span>Message for {agent.name}</span>
        <textarea
          className="mt-1 block w-full rounded border border-border bg-surface p-2"
          rows={3}
          maxLength={4096}
          value={text}
          disabled={busy}
          onChange={(event) => setText(event.target.value)}
        />
      </label>
      <div className="flex gap-2">
        <button type="submit" className="rounded border border-border px-2 py-1" disabled={busy || !text.trim()}>
          Run agent
        </button>
        {busy && <button type="button" className="rounded border border-border px-2 py-1" onClick={cancel}>Cancel</button>}
      </div>
      <p className="text-xs text-text-secondary" role="status">{status}</p>
      {reply && <div className="whitespace-pre-wrap break-words rounded border border-border bg-surface p-2">{reply}</div>}
    </form>
  )
}
