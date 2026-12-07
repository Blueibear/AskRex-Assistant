import { useEffect, useRef, useState, type ReactElement } from 'react'
import type { AgentConsentResult, WorkspaceAgent } from '../../types/ipc'
import { useAgentConsentStatus } from './useAgentPermissionStatus'

export function HomeLightAgentPermission({ agents, workspaceBusy }: {
  agents: WorkspaceAgent[]
  workspaceBusy: boolean
}): ReactElement {
  const [agentId, setAgentId] = useState('')
  const [entityId, setEntityId] = useState('')
  const [busy, setBusy] = useState(false)
  const [reload, setReload] = useState(0)
  const [result, setResult] = useState<AgentConsentResult | null>(null)
  const pending = useRef<string | null>(null)
  const state = useAgentConsentStatus(window.rex.getHomeLightAgentConsent, busy || workspaceBusy, reload)
  const approval = state?.status === 'ready' ? state.approval : null
  const agent = agents.find(entry => entry.agentId === agentId)
  const validLight = entityId === entityId.trim() && /^light\.[a-z0-9_]{1,64}$/.test(entityId)

  useEffect(() => () => {
    const request = pending.current
    pending.current = null
    if (request) void window.rex.cancelAgentDraftConfirmation(request).catch(() => undefined)
  }, [])

  async function change(target: WorkspaceAgent | null): Promise<void> {
    if (pending.current || workspaceBusy || (target && !validLight)) return
    const request = crypto.randomUUID()
    pending.current = request
    setBusy(true)
    setResult(null)
    try {
      const value = await window.rex.setHomeLightAgentConsent(
        target?.agentId ?? null, target?.scope ?? null, target ? entityId : null, request
      )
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
      <h4 className="font-medium text-text-primary">Home Assistant light permission</h4>
      <p className="text-xs text-text-secondary">A fresh on/off change can start a private, read-only agent run while AskRex Core is active.</p>
      {state === null && <p role="status">Checking light permission</p>}
      {state?.status === 'ready' && <p role="status">
        {approval ? <>{approval.entityId} is approved for {approval.name} ({approval.scope}) until {new Date(approval.expiresAt).toLocaleString()}.</>
          : 'No current light permission.'}
      </p>}
      {state?.status === 'unavailable' && <div className="flex items-center justify-between gap-3">
        <p role="status">AskRex could not check light permission.</p>
        <button type="button" className="rounded border border-border px-2 py-1"
          onClick={() => setReload(value => value + 1)}>Try again</button>
      </div>}
      <label className="flex items-center justify-between gap-3">
        <span>Active agent for the light</span>
        <select className="rounded border border-border bg-surface px-2 py-1" value={agent?.agentId ?? ''}
          disabled={busy || workspaceBusy || agents.length === 0}
          onChange={event => { setAgentId(event.target.value); setResult(null) }}>
          <option value="">Choose an agent</option>
          {agents.map(({ agentId: id, name, scope }) => <option key={id} value={id}>{name} ({scope})</option>)}
        </select>
      </label>
      <label className="flex items-center justify-between gap-3">
        <span>Home Assistant entity ID</span>
        <input className="rounded border border-border bg-surface px-2 py-1"
          placeholder="light.kitchen" maxLength={70} spellCheck={false} value={entityId} disabled={busy || workspaceBusy}
          onChange={event => { setEntityId(event.target.value); setResult(null) }} />
      </label>
      <div className="flex flex-wrap gap-2">
        <button type="button" className="rounded border border-border px-2 py-1 disabled:opacity-50"
          disabled={!agent || !validLight || busy || workspaceBusy}
          onClick={() => { if (agent) void change(agent) }}>Review light permission</button>
        <button type="button" className="rounded border border-border px-2 py-1 disabled:opacity-50"
          disabled={busy || workspaceBusy} onClick={() => void change(null)}>Clear light permission</button>
      </div>
      {result?.status === 'saved' && <p role="status">Light permission saved.</p>}
      {result?.status === 'cleared' && <p role="status">Light permission cleared.</p>}
      {result?.status === 'unavailable' && <p role="status">AskRex could not confirm the light permission change.</p>}
    </div>
  )
}
