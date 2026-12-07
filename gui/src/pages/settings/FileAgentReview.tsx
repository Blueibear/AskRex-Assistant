import { useLayoutEffect, useRef, useState, type ReactElement } from 'react'
import type { FileAgentConsentResult, WorkspaceAgentRevision } from '../../types/ipc'

export function FileAgentReview({ agents, workspaceBusy }: {
  agents: WorkspaceAgentRevision[]
  workspaceBusy: boolean
}): ReactElement {
  const [agentId, setAgentId] = useState('')
  const [busy, setBusy] = useState(false)
  const [outcome, setOutcome] = useState<FileAgentConsentResult | null>(null)
  const pending = useRef<string | null>(null)
  const active = agents.filter(agent => agent.lifecycle === 'active')
  const agent = active.find(entry => entry.agentId === agentId)
  const selectedRevision = agent?.revision
  const expiresAt = (outcome?.status === 'saved' || outcome?.status === 'ready') ? outcome.expiresAt : null
  const blocked = busy || workspaceBusy

  useLayoutEffect(() => () => {
    const request = pending.current
    if (request) void window.rex.cancelAgentDraftConfirmation(request).catch(() => undefined)
  }, [selectedRevision, agentId])
  useLayoutEffect(() => () => { pending.current = null }, [])

  async function managePermission(request: (id: string) => Promise<FileAgentConsentResult>): Promise<void> {
    if (workspaceBusy || pending.current || document.hidden || !document.hasFocus()) return
    const requestId = crypto.randomUUID()
    pending.current = requestId
    setBusy(true)
    setOutcome(null)
    try {
      const result = await request(requestId)
      if (pending.current === requestId) setOutcome(result)
    } catch {
      if (pending.current === requestId) setOutcome({ status: 'unavailable' })
    } finally {
      if (pending.current === requestId) {
        pending.current = null
        setBusy(false)
      }
    }
  }

  return (
    <div className="space-y-2 border-t border-border pt-3" aria-busy={busy}>
      <h4 className="font-medium text-text-primary">Private file monitoring</h4>
      <p className="text-xs text-text-secondary">Allow changes to one file on this Windows PC to start read-only agent runs for one hour.</p>
      <label className="flex items-center justify-between gap-3">
        <span>Active agent</span>
        <select className="rounded border border-border bg-surface px-2 py-1" value={agent?.agentId ?? ''}
          disabled={blocked || active.length === 0}
          onChange={event => { setAgentId(event.target.value); setOutcome(null) }}>
          <option value="">Choose an agent</option>
          {active.map(({ agentId: id, name, scope }) => <option key={id} value={id}>{name} ({scope})</option>)}
        </select>
      </label>
      <div className="flex flex-wrap gap-2">
        <button type="button" className="rounded border border-border px-2 py-1 disabled:opacity-50"
          disabled={blocked || !agent} onClick={() => {
            if (agent) void managePermission(id => window.rex.saveFileAgentConsent(agent.agentId, agent.scope, agent.revision, id))
          }}>Review a file</button>
        <button type="button" className="rounded border border-border px-2 py-1 disabled:opacity-50"
          disabled={blocked} onClick={() => void managePermission(id => window.rex.getFileAgentConsent(id))}>Check permission</button>
        <button type="button" className="rounded border border-border px-2 py-1 disabled:opacity-50"
          disabled={blocked} onClick={() => void managePermission(id => window.rex.clearFileAgentConsent(id))}>Clear permission</button>
      </div>
      {expiresAt && <p role="status">Permission saved until {new Date(expiresAt).toLocaleString()}.</p>}
      {outcome?.status === 'ready' && expiresAt === null && <p role="status">No current file permission is saved.</p>}
      {outcome?.status === 'cleared' && <p role="status">File permission cleared.</p>}
      {outcome?.status === 'cancelled' && <p role="status">File permission request ended.</p>}
      {outcome?.status === 'unavailable' && <p role="status">AskRex could not confirm the file permission. Check the saved permission to see its current status.</p>}
    </div>
  )
}
