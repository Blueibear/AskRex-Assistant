import { useEffect, useRef, useState, type FormEvent, type ReactElement } from 'react'
import type { WorkspaceAgent } from '../../types/ipc'

export function DesktopAgentComposer({ agent }: { agent: WorkspaceAgent }): ReactElement {
  const [text, setText] = useState('')
  const [busy, setBusy] = useState(false)
  const [status, setStatus] = useState('')
  const [reply, setReply] = useState('')
  const currentRequest = useRef<{ id: string; motion: boolean } | null>(null)

  useEffect(() => {
    function retire(): void {
      const id = currentRequest.current?.id
      currentRequest.current = null
      if (id) void window.rex.cancelDesktopAgent(id).catch(() => undefined)
    }

    function onBlur(): void {
      setReply('')
      // Electron main owns focus handling while its native motion review is open.
      if (currentRequest.current?.motion) return
      setStatus(currentRequest.current ? 'Run closed when AskRex lost focus.' : '')
      if (currentRequest.current) {
        setBusy(false)
      }
      retire()
    }

    window.addEventListener('blur', onBlur)
    return () => {
      window.removeEventListener('blur', onBlur)
      retire()
    }
  }, [])

  async function run(motion: boolean): Promise<void> {
    if (currentRequest.current || (!motion && !text.trim())) return
    const id = crypto.randomUUID()
    currentRequest.current = { id, motion }
    setBusy(true)
    setReply('')
    setStatus(motion ? 'Review the request on this computer, then check the iPhone.' : 'Running local agent')
    try {
      const result = motion
        ? await window.rex.requestDesktopAgentMotion(id, agent.agentId, agent.scope)
        : await window.rex.runDesktopAgent(id, agent.agentId, agent.scope, text)
      if (currentRequest.current?.id !== id) return
      if (result.status === 'ready') {
        setReply(result.reply)
        setStatus(motion ? 'iPhone request ended' : 'Reply ready')
      } else {
        setStatus(motion ? 'The motion request ended or was unavailable.'
          : 'Agent unavailable. Check that Rex Core is running and workspace access is current.')
      }
    } catch {
      if (currentRequest.current?.id === id) setStatus('AskRex could not run this agent.')
    } finally {
      if (currentRequest.current?.id === id) {
        currentRequest.current = null
        setBusy(false)
      }
    }
  }

  function submit(event: FormEvent<HTMLFormElement>): void {
    event.preventDefault()
    void run(false)
  }

  function cancel(): void {
    const id = currentRequest.current?.id
    if (!id) return
    currentRequest.current = null
    setBusy(false)
    setStatus('Run closed')
    void window.rex.cancelDesktopAgent(id).catch(() => undefined)
  }

  return (
    <form className="space-y-2" onSubmit={submit}>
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
        <button type="button" className="rounded border border-border px-2 py-1" disabled={busy} onClick={() => void run(true)}>
          Review iPhone motion request
        </button>
        {busy && <button type="button" className="rounded border border-border px-2 py-1" onClick={cancel}>Cancel</button>}
      </div>
      <p className="text-xs text-text-secondary" role="status">{status}</p>
      {reply && <div className="whitespace-pre-wrap break-words rounded border border-border bg-surface p-2">{reply}</div>}
    </form>
  )
}
