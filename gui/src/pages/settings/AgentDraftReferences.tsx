import { useLayoutEffect, useMemo, useRef, useState, type ReactElement } from 'react'
import { storedAutomationLabels } from '../../types/agentDraftAutomation'
import type { AgentDraftReferenceReview, AgentDraftUnsupportedPolicy, WorkspaceAgentRevision } from '../../types/ipc'
import { unsupportedAgentDraftPolicyLabels } from '../../types/ipc'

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

type DraftReferenceInspection = { result: AgentDraftReferenceReview }

export function AgentDraftReferences({ agent, disabled, addProcedure, removeProcedure, removeCapability,
  removeObsoleteProcedures, clearAutomation, clearPolicy }: {
  agent: WorkspaceAgentRevision
  disabled: boolean
  addProcedure: (name: string) => void
  removeProcedure: (name: string) => void
  removeCapability: (capabilityId: string | null) => void
  removeObsoleteProcedures: () => void
  clearAutomation: () => void
  clearPolicy: (policy: AgentDraftUnsupportedPolicy) => void
}): ReactElement {
  const [inspection, setInspection] = useState<DraftReferenceInspection>()
  const [busy, setBusy] = useState(false)
  const [procedureEntry, setProcedureEntry] = useState({ name: '' })
  const currentProcedureEntry = useRef(procedureEntry)
  const [focusEpoch, setFocusEpoch] = useState(0)
  const request = useRef<string | null>(null)
  const currentInspection = useRef<DraftReferenceInspection | null>(null)
  const activeVisit = useRef<symbol | null>(null)
  const visit = useMemo(() => disabled ? null : Symbol(String(focusEpoch)), [disabled, focusEpoch])
  const result = inspection?.result
  const procedureName = procedureEntry.name.trim()

  useLayoutEffect(() => {
    activeVisit.current = visit
    setInspection(undefined)
    setBusy(false)
    const clearedEntry = { name: '' }
    currentProcedureEntry.current = clearedEntry
    setProcedureEntry(clearedEntry)
    if (visit === null) return
    function retire(): void {
      activeVisit.current = null
      currentInspection.current = null
      const requestId = request.current
      request.current = null
      if (requestId) void window.rex.cancelAgentDraftConfirmation(requestId).catch(() => undefined)
    }
    function retireOnBlur(): void {
      retire()
      setFocusEpoch(epoch => epoch + 1)
    }
    window.addEventListener('blur', retireOnBlur)
    return () => {
      window.removeEventListener('blur', retireOnBlur)
      retire()
    }
  }, [visit])

  function canReview(): boolean {
    return !busy && visit !== null && activeVisit.current === visit && !document.hidden
      && document.hasFocus() && !request.current
  }

  async function inspect(): Promise<void> {
    if (!canReview()) return
    const requestId = crypto.randomUUID()
    request.current = requestId
    currentInspection.current = null
    setBusy(true)
    setInspection(undefined)
    let reply: AgentDraftReferenceReview
    try {
      reply = await window.rex.inspectAgentDraftReferences(agent.agentId, agent.scope, agent.revision, requestId)
    } catch {
      reply = { status: 'unavailable' }
    }
    if (request.current !== requestId) return
    request.current = null
    const checked = { result: reply }
    currentInspection.current = checked
    setBusy(false)
    setInspection(checked)
  }

  function reviewRemoval(remove: () => void): void {
    if (canReview() && currentInspection.current === inspection) remove()
  }

  function reviewProcedure(review: (name: string) => void): void {
    if (canReview() && currentProcedureEntry.current === procedureEntry && procedureName) review(procedureName)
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
            {result.approvalPolicyBlocked && <>
              <dt>Approval policy</dt>
              <dd>Saved approval policy is unsupported. This draft requires a supported policy before validation.</dd>
            </>}
            {result.delegationPolicyBlocked && <>
              <dt>Delegation policy</dt>
              <dd>Saved delegation policy is unsupported. This draft requires a supported policy before validation.</dd>
            </>}
            {result.storedAutomation && <>
              <dt>{storedAutomationLabels[result.storedAutomation]}</dt>
              <dd>Stored only. Manage live runs and Inbox notices in Context &amp; Privacy.</dd>
            </>}
          </dl>
        )}
      </div>
      {result?.status === 'ready' && result.storedAutomation && (
        <button type="button" className="rounded border border-border px-2 py-1"
          disabled={disabled || busy} onClick={() => reviewRemoval(clearAutomation)}>Review automation removal</button>
      )}
      {result?.status === 'ready' && result.unsupportedPolicies && (
        <ul className="space-y-1" aria-label="Unsupported draft policies">
          {result.unsupportedPolicies.map(policy => (
            <li key={policy}>
              <button type="button" className="rounded border border-border px-2 py-1"
                disabled={disabled || busy} onClick={() => reviewRemoval(() => clearPolicy(policy))}>
                {`Review removal of ${unsupportedAgentDraftPolicyLabels[policy]}`}
              </button>
            </li>
          ))}
        </ul>
      )}
      {result?.status === 'ready' && result.removableCapabilities && (
        <ul className="space-y-1" aria-label="Capabilities available for removal">
          {result.removableCapabilities.map(id => (
            <li key={id} className="flex flex-wrap items-center gap-2">
              <span>{id}</span>
              <button type="button" className="rounded border border-border px-2 py-1"
                aria-label={`Review removing ${id}`} disabled={disabled || busy}
                onClick={() => reviewRemoval(() => removeCapability(id))}>Review removal</button>
            </li>
          ))}
        </ul>
      )}
      {result?.status === 'ready' && result.unknownAllowanceCount !== undefined && (
        <div className="flex flex-wrap items-center gap-2">
          <span>Unrecognized allow rules ({result.unknownAllowanceCount})</span>
          <button type="button" className="rounded border border-border px-2 py-1"
            disabled={disabled || busy} onClick={() => reviewRemoval(() => removeCapability(null))}>Review unrecognized allowances</button>
        </div>
      )}
      {result?.status === 'ready' && result.obsoleteProcedureCount !== undefined && (
        <div className="flex flex-wrap items-center gap-2">
          <span>Obsolete procedure references ({result.obsoleteProcedureCount})</span>
          <button type="button" className="rounded border border-border px-2 py-1"
            disabled={disabled || busy} onClick={() => reviewRemoval(removeObsoleteProcedures)}>Review obsolete references</button>
        </div>
      )}
      <form className="flex flex-wrap items-end gap-2" onSubmit={event => {
        event.preventDefault()
        reviewProcedure(addProcedure)
      }}>
        <label className="flex flex-col gap-1">
          <span>Exact private procedure name</span>
          <input type="text" required maxLength={160} autoComplete="off"
            className="rounded border border-border bg-surface px-2 py-1"
            value={procedureEntry.name} disabled={disabled || busy}
            onChange={event => {
              if (!canReview()) return
              const entry = { name: event.target.value }
              currentProcedureEntry.current = entry
              setProcedureEntry(entry)
            }} />
        </label>
        <button type="submit" className="rounded border border-border px-2 py-1"
          disabled={disabled || busy || !procedureName}>Review adding link</button>
        <button type="button" className="rounded border border-border px-2 py-1"
          disabled={disabled || busy || !procedureName}
          onClick={() => reviewProcedure(removeProcedure)}>Review removing link</button>
      </form>
    </div>
  )
}
