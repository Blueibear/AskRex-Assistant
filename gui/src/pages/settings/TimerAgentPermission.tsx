import { useEffect, useRef, useState, type ReactElement } from 'react'
import type { AgentConsentResult, WorkspaceAgent } from '../../types/ipc'
import { useAgentConsentStatus, useFocusedPermissionStatus } from './useAgentPermissionStatus'

export function TimerAgentPermission({ agents, workspaceBusy }: {
  agents: WorkspaceAgent[]
  workspaceBusy: boolean
}): ReactElement {
  const [agentId, setAgentId] = useState('')
  const [timerId, setTimerId] = useState('')
  const [busy, setBusy] = useState(false)
  const [reload, setReload] = useState(0)
  const [result, setResult] = useState<AgentConsentResult | null>(null)
  const pending = useRef<string | null>(null)
  const blocked = busy || workspaceBusy
  const consent = useAgentConsentStatus(window.rex.getTimerAgentConsent, blocked, reload)
  const candidates = useFocusedPermissionStatus(window.rex.listTimerAgentCandidates, blocked, reload)
  const timers = candidates?.status === 'ready' ? candidates.timers : []
  const approval = consent?.status === 'ready' ? consent.approval : null
  const agent = agents.find(entry => entry.agentId === agentId)
  const timer = timers.find(entry => entry.timerId === timerId)

  useEffect(() => () => {
    const request = pending.current
    pending.current = null
    if (request) void window.rex.cancelAgentDraftConfirmation(request).catch(() => undefined)
  }, [])

  async function change(target: WorkspaceAgent | null): Promise<void> {
    if (pending.current || workspaceBusy || (target && !timer)) return
    const request = crypto.randomUUID()
    pending.current = request
    setBusy(true)
    setResult(null)
    try {
      const value = await window.rex.setTimerAgentConsent(
        target?.agentId ?? null, target?.scope ?? null, target ? timerId : null, request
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
    <div className="space-y-2 border-t border-border pt-3" aria-busy={busy || consent === null || candidates === null}>
      <h4 className="font-medium text-text-primary">Timer agent permission</h4>
      <p className="text-xs text-text-secondary">One timer expiry can start a private, read-only run while AskRex Core is active.</p>
      {consent === null && <p role="status">Checking timer permission</p>}
      {consent?.status === 'ready' && <p role="status">
        {approval ? <>{approval.name} ({approval.scope}) has permission until {new Date(approval.expiresAt).toLocaleString()}.</>
          : 'No current timer permission.'}
      </p>}
      {(consent?.status === 'unavailable' || candidates?.status === 'unavailable') &&
        <p role="status">AskRex could not read your timer permissions or timers.</p>}
      {candidates?.status === 'ready' && timers.length === 0 &&
        <p role="status">Start a timer due within 24 hours to review permission.</p>}
      <label className="flex items-center justify-between gap-3">
        <span>Active agent</span>
        <select className="rounded border border-border bg-surface px-2 py-1" value={agent?.agentId ?? ''}
          disabled={blocked || agents.length === 0}
          onChange={event => { setAgentId(event.target.value); setResult(null) }}>
          <option value="">Choose an agent</option>
          {agents.map(({ agentId: id, name, scope }) => <option key={id} value={id}>{name} ({scope})</option>)}
        </select>
      </label>
      <label className="flex items-center justify-between gap-3">
        <span>Running timer</span>
        <select className="rounded border border-border bg-surface px-2 py-1" value={timer?.timerId ?? ''}
          disabled={blocked || timers.length === 0}
          onChange={event => { setTimerId(event.target.value); setResult(null) }}>
          <option value="">Choose a timer</option>
          {timers.map(({ timerId: id, name, deadlineAt }) =>
            <option key={id} value={id}>{name ?? 'Unnamed timer'} ({new Date(deadlineAt).toLocaleString()})</option>
          )}
        </select>
      </label>
      <div className="flex flex-wrap gap-2">
        <button type="button" className="rounded border border-border px-2 py-1 disabled:opacity-50"
          disabled={blocked || !agent || !timer} onClick={() => { if (agent) void change(agent) }}>Review timer permission</button>
        <button type="button" className="rounded border border-border px-2 py-1 disabled:opacity-50"
          disabled={blocked} onClick={() => void change(null)}>Clear timer permission</button>
        <button type="button" className="rounded border border-border px-2 py-1 disabled:opacity-50"
          disabled={blocked} onClick={() => setReload(value => value + 1)}>Refresh timers</button>
      </div>
      {result?.status === 'saved' && <p role="status">Timer permission saved.</p>}
      {result?.status === 'cleared' && <p role="status">Timer permission cleared.</p>}
      {result?.status === 'unavailable' && <p role="status">AskRex could not confirm the timer permission change.</p>}
    </div>
  )
}
