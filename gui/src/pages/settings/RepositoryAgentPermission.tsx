import { useEffect, useRef, useState, type ReactElement } from 'react'
import type { AgentConsentResult, RepositoryArchiveSelection, WorkspaceAgent } from '../../types/ipc'
import { useAgentConsentStatus } from './useAgentPermissionStatus'

const archiveFields = [
  { field: 'repository', label: 'GitHub repository', placeholder: 'owner/repository', maxLength: 140 },
  { field: 'repositoryId', label: 'Repository ID', maxLength: 19 },
  { field: 'appId', label: 'GitHub App ID', maxLength: 19 },
  { field: 'installationId', label: 'Installation ID', maxLength: 19 }
] as const

export function RepositoryAgentPermission({ agents, workspaceBusy }: {
  agents: WorkspaceAgent[]
  workspaceBusy: boolean
}): ReactElement {
  const [agentId, setAgentId] = useState('')
  const [fields, setFields] = useState({ repository: '', repositoryId: '', appId: '', installationId: '' })
  const [busy, setBusy] = useState(false)
  const [reload, setReload] = useState(0)
  const [result, setResult] = useState<AgentConsentResult | null>(null)
  const pending = useRef<string | null>(null)
  const state = useAgentConsentStatus(window.rex.getRepositoryAgentConsent, busy || workspaceBusy, reload)
  const approval = state?.status === 'ready' ? state.approval : null
  const agent = agents.find(entry => entry.agentId === agentId)
  const ready = archiveFields.every(({ field }) => fields[field].trim())

  useEffect(() => () => {
    const request = pending.current
    pending.current = null
    if (request) void window.rex.cancelAgentDraftConfirmation(request).catch(() => undefined)
  }, [])

  async function change(selection: RepositoryArchiveSelection | null): Promise<void> {
    if (pending.current || workspaceBusy) return
    const request = crypto.randomUUID()
    pending.current = request
    setBusy(true)
    setResult(null)
    try {
      const value = await window.rex.setRepositoryAgentConsent(selection, request)
      if (pending.current === request && value.status !== 'cancelled') setResult(value)
    } catch {
      if (pending.current === request) setResult({ status: 'unavailable' })
    } finally {
      if (pending.current === request) {
        pending.current = null
        setBusy(false)
      }
    }
  }

  return (
    <div className="space-y-2 border-t border-border pt-3" aria-busy={busy || state === null}>
      <h4 className="font-medium text-text-primary">GitHub archive permission</h4>
      <p className="text-xs text-text-secondary">Use a GitHub App already configured for your Rex profile. While AskRex is running and permission is current, a fresh archive status change can start a private, read-only agent run.</p>
      {state === null && <p role="status">Checking archive permission</p>}
      {state?.status === 'ready' && <p role="status">
        {approval ? <>{approval.repository} is approved for {approval.name} ({approval.scope}) until {new Date(approval.expiresAt).toLocaleString()}.</>
          : 'No current archive permission.'}
      </p>}
      {state?.status === 'unavailable' && <div className="flex items-center justify-between gap-3">
        <p role="status">AskRex could not check archive permission.</p>
        <button type="button" className="rounded border border-border px-2 py-1"
          onClick={() => setReload(value => value + 1)}>Try again</button>
      </div>}
      <label className="flex items-center justify-between gap-3">
        <span>Active agent for archive checks</span>
        <select className="rounded border border-border bg-surface px-2 py-1" value={agent?.agentId ?? ''}
          disabled={busy || workspaceBusy || agents.length === 0}
          onChange={event => { setAgentId(event.target.value); setResult(null) }}>
          <option value="">Choose an agent</option>
          {agents.map(({ agentId: id, name, scope }) => <option key={id} value={id}>{name} ({scope})</option>)}
        </select>
      </label>
      {archiveFields.map(({ field, label, maxLength, ...options }) => <label key={field} className="flex items-center justify-between gap-3">
        <span>{label}</span>
        <input className="rounded border border-border bg-surface px-2 py-1"
          {...options} maxLength={maxLength} spellCheck={false} value={fields[field]} disabled={busy || workspaceBusy}
          inputMode={field === 'repository' ? 'text' : 'numeric'}
          onChange={event => { setFields({ ...fields, [field]: event.target.value }); setResult(null) }} />
      </label>)}
      <div className="flex flex-wrap gap-2">
        <button type="button" className="rounded border border-border px-2 py-1 disabled:opacity-50"
          disabled={!agent || !ready || busy || workspaceBusy}
          onClick={() => { if (agent && ready) void change({ agentId: agent.agentId, scope: agent.scope, ...fields }) }}>
          Review archive permission
        </button>
        <button type="button" className="rounded border border-border px-2 py-1 disabled:opacity-50"
          disabled={busy || workspaceBusy} onClick={() => void change(null)}>Clear archive permission</button>
      </div>
      {result?.status === 'saved' && <p role="status">Archive permission saved.</p>}
      {result?.status === 'cleared' && <p role="status">Archive permission cleared.</p>}
      {result?.status === 'unavailable' && <p role="status">AskRex could not confirm the archive permission change.</p>}
    </div>
  )
}
