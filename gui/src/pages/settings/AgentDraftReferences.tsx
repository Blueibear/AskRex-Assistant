import { useLayoutEffect, useRef, useState, type ReactElement } from 'react'
import type { AgentDraftReferenceReview, WorkspaceAgentRevision } from '../../types/ipc'

const capabilities = {
  none: 'No capability rules',
  deny_only: 'Deny rules only',
  resolved: 'References found',
  invalid_binding: 'Invalid binding',
  unknown_capability: 'Unknown capability'
}
const skills = { none: 'None selected', resolved: 'Available', invalid_reference: 'Invalid reference', unavailable: 'Unavailable' }
const models = { none: 'No policy selected', local_policy: 'Local model', invalid_policy: 'Invalid policy', unsupported_provider: 'Unsupported provider' }
const configuredModels = {
  not_applicable: 'Not checked', route_unavailable: 'Unavailable',
  outside_allowlist: 'Outside allowed models', matches_configuration: 'Allowed by this draft'
}
const residentModels = {
  not_applicable: 'Not checked', unavailable: 'Status unavailable',
  route_unavailable: 'Matching route unavailable', cold: 'Not loaded', busy: 'Busy', ready: 'Ready'
}

export function AgentDraftReferences({ agent, disabled, removeCapability }: {
  agent: WorkspaceAgentRevision
  disabled: boolean
  removeCapability: (capabilityId: string) => void
}): ReactElement {
  const [result, setResult] = useState<AgentDraftReferenceReview>()
  const [busy, setBusy] = useState(false)
  const request = useRef<string | null>(null)
  const active = useRef(false)

  useLayoutEffect(() => {
    active.current = true
    return () => {
      active.current = false
      const requestId = request.current
      request.current = null
      if (requestId) void window.rex.cancelAgentDraftConfirmation(requestId).catch(() => undefined)
    }
  }, [])

  async function inspect(): Promise<void> {
    if (!active.current || disabled || request.current) return
    const requestId = crypto.randomUUID()
    request.current = requestId
    setBusy(true)
    setResult(undefined)
    let reply: AgentDraftReferenceReview
    try {
      reply = await window.rex.inspectAgentDraftReferences(agent.agentId, agent.scope, agent.revision, requestId)
    } catch {
      reply = { status: 'unavailable' }
    }
    if (request.current !== requestId) return
    request.current = null
    setBusy(false)
    setResult(reply)
  }

  return (
    <div className="space-y-2 text-xs text-text-secondary">
      <button type="button" className="rounded border border-border px-2 py-1"
        disabled={disabled || busy} onClick={() => void inspect()}>Check draft references</button>
      <div aria-live="polite">
        {busy && <p>Checking draft references</p>}
        {result?.status === 'conflict' && <p>The draft changed. Reload Settings to check the current revision.</p>}
        {result?.status === 'unavailable' && <p>AskRex could not check this draft.</p>}
        {result?.status === 'ready' && (
          <dl className="grid grid-cols-2 gap-x-2 gap-y-1">
            <dt>Capabilities</dt><dd>{capabilities[result.capabilities]}</dd>
            <dt>Skills</dt><dd>{skills[result.skills]}</dd>
            <dt>Model policy</dt><dd>{models[result.model]}</dd>
            <dt>Configured model</dt><dd>{configuredModels[result.configuredModel]}</dd>
            <dt>Resident model</dt><dd>{residentModels[result.residentModel]}</dd>
            <dt>Execution policy</dt><dd>{result.runtimePolicy === 'supported' ? 'Supported' : 'Invalid limits or unsupported settings'}</dd>
          </dl>
        )}
      </div>
      {result?.status === 'ready' && result.removableCapabilities && (
        <ul className="space-y-1" aria-label="Capabilities available for removal">
          {result.removableCapabilities.map(id => (
            <li key={id} className="flex flex-wrap items-center gap-2">
              <span>{id}</span>
              <button type="button" className="rounded border border-border px-2 py-1"
                aria-label={`Review removing ${id}`} disabled={disabled || busy}
                onClick={() => removeCapability(id)}>Review removal</button>
            </li>
          ))}
        </ul>
      )}
    </div>
  )
}
