import { useLayoutEffect, useRef, useState, type ReactElement } from 'react'
import type { AgentActionOutcome, AgentRunHistoryResult, AgentRunSummary, WorkspaceAgent } from '../../types/ipc'

const OUTCOME: Record<AgentRunSummary['status'], string> = {
  running: 'Recorded as running',
  completed: 'Turn completed',
  failed: 'Turn failed',
  cancelled: 'Turn cancelled',
  interrupted: 'Interrupted. Outcome unknown.'
}
const ACTION_OUTCOME: Record<AgentActionOutcome, string> = {
  completed: 'Completed',
  verified: 'Verified',
  unverified: 'Attempted, result unverified',
  failed: 'Failed',
  cancelled: 'Cancelled'
}

function RecentRuns({ agent }: { agent: WorkspaceAgent }): ReactElement {
  const [history, setHistory] = useState<AgentRunHistoryResult | { status: 'loading' } | null>(null)
  const activeRequest = useRef<string | null>(null)
  const mounted = useRef(false)

  useLayoutEffect(() => {
    mounted.current = true
    function retire(): void {
      const id = activeRequest.current
      activeRequest.current = null
      if (id) void window.rex.cancelAgentRunHistory(id).catch(() => undefined)
    }
    function clear(): void {
      retire()
      setHistory(null)
    }
    function clearWhenHidden(): void {
      if (document.hidden) clear()
    }
    window.addEventListener('blur', clear)
    document.addEventListener('visibilitychange', clearWhenHidden)
    return () => {
      mounted.current = false
      window.removeEventListener('blur', clear)
      document.removeEventListener('visibilitychange', clearWhenHidden)
      retire()
    }
  }, [])

  async function readHistory(): Promise<void> {
    if (!mounted.current || document.hidden || activeRequest.current) return
    const id = crypto.randomUUID()
    activeRequest.current = id
    setHistory({ status: 'loading' })
    try {
      const result = await window.rex.listAgentRuns(id, agent.agentId, agent.scope)
      if (activeRequest.current === id) setHistory(result)
    } catch {
      if (activeRequest.current === id) setHistory({ status: 'unavailable' })
    } finally {
      if (activeRequest.current === id) activeRequest.current = null
    }
  }

  return (
    <>
      <button type="button" className="rounded border border-border px-2 py-1" disabled={history?.status === 'loading'}
        onClick={() => void readHistory()}>
        {history?.status === 'ready' ? 'Refresh runs' : 'Show recent runs'}
      </button>
      {history?.status === 'loading' && <p role="status">Reading recent runs</p>}
      {history?.status === 'unavailable' && <p role="status">AskRex could not read the agent's run history.</p>}
      {history?.status === 'ready' && (history.runs.length === 0
        ? <p role="status">No runs recorded for this agent.</p>
        : <ol className="space-y-1" aria-label="Recent runs, newest first">
          {history.runs.map(run => (
            <li key={run.runId} className="rounded border border-border bg-surface p-2">
              <span>{OUTCOME[run.status]}</span>
              {run.calendarStarted && <span className="ml-2 text-xs text-text-secondary">Started by calendar</span>}
              {run.inboxStarted && <span className="ml-2 text-xs text-text-secondary">Started by an Inbox addition</span>}
              {run.homeLightStarted && <span className="ml-2 text-xs text-text-secondary">Started by a Home Assistant light change</span>}
              {run.repositoryStarted && <span className="ml-2 text-xs text-text-secondary">Started by a GitHub repository archive change</span>}
              {run.timerStarted && <span className="ml-2 text-xs text-text-secondary">Started by a timer expiry</span>}
              {run.fileStarted && <span className="ml-2 text-xs text-text-secondary">Started by a private file change</span>}
              <span className="ml-2 text-xs text-text-secondary">
                Version {run.agentVersion}{run.durationMs === null ? '' : ` · ${run.durationMs.toLocaleString()} ms`}
              </span>
              <span className="mt-1 block text-xs text-text-secondary">
                {run.linkedActionCount === null ? 'Action count unavailable' :
                  `${run.linkedActionCount.toLocaleString()} linked ${run.linkedActionCount === 1 ? 'action' : 'actions'}`}
              </span>
              {run.actionOutcomes?.length ? (
                <ol className="ml-4 list-decimal text-xs text-text-secondary" aria-label="Recorded action outcomes">
                  {run.actionOutcomes.map((outcome, index) => (
                    <li key={index}>{outcome === null ? 'Outcome unknown' : ACTION_OUTCOME[outcome]}</li>
                  ))}
                </ol>
              ) : (run.linkedActionCount ?? 0) > 0 && (
                <span className="mt-1 block text-xs text-text-secondary">Action outcomes unavailable</span>
              )}
            </li>
          ))}
        </ol>)}
    </>
  )
}

export function AgentRunHistory({ agents, disabled }: { agents: WorkspaceAgent[]; disabled: boolean }): ReactElement {
  const [selectedId, setSelectedId] = useState('')
  const agent = agents.find(item => item.agentId === selectedId)
  return (
    <div className="space-y-2 border-t border-border pt-3">
      <h4 className="font-medium text-text-primary">Agent run history</h4>
      <label className="flex items-center justify-between gap-3">
        <span>Agent to inspect</span>
        <select className="rounded border border-border bg-surface px-2 py-1"
          value={agent?.agentId ?? ''} disabled={disabled} onChange={event => setSelectedId(event.target.value)}>
          <option value="">Choose an agent</option>
          {agents.map(({ agentId, name, scope }) => <option key={agentId} value={agentId}>{name} ({scope})</option>)}
        </select>
      </label>
      {agent && !disabled && <RecentRuns key={JSON.stringify([agent.agentId, agent.scope])} agent={agent} />}
    </div>
  )
}
