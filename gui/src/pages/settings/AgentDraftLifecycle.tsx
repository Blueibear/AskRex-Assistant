import { useLayoutEffect, useRef, useState, type ReactElement } from 'react'
import type { AgentDraftEditResult, AgentDraftLifecycleResult, AgentDraftTextField, AgentDraftTextResult, AgentRestriction, WorkspaceAgentRevision } from '../../types/ipc'
import { AgentDraftReferences } from './AgentDraftReferences'

const steps = {
  draft: { label: 'Draft', action: 'Validate draft' },
  validated: { label: 'Validated', action: 'Approve draft' },
  approved: { label: 'Approved', action: 'Activate agent' },
  active: { label: 'Active', action: null },
  paused: { label: 'Paused', action: 'Resume agent' },
  revoked: { label: 'Revoked', action: 'Approve again' }
} as const

const messages: Record<AgentDraftLifecycleResult['status'] | AgentDraftEditResult['status'], string> = {
  ready: 'Draft name saved.',
  archived: 'Draft archived.',
  validated: 'Draft validated. Review and approve it to continue.',
  approved: 'Approval saved. Activation is a separate step.',
  activated: 'Agent activated.',
  paused: 'Agent paused.',
  resumed: 'Agent resumed.',
  revoked: 'Agent approval revoked.',
  blocked: 'AskRex could not advance this agent. Check its references, workspace access, and local model readiness.',
  model_unavailable: 'Choose a supported local model in Models settings before saving it to this draft.',
  unavailable: 'AskRex could not confirm the change. Check the refreshed status before trying again.',
  cancelled: 'Confirmation cancelled.',
  conflict: 'The saved agent changed. Review its current status before trying again.'
}

type AgentChange = { kind: 'rename'; name: string } | { kind: 'archive' | 'model' } | { kind: AgentRestriction }
type DraftEditorField = AgentDraftTextField | (typeof limitFields)[number]['key'] | 'privateMemory' | 'clockAllowed'
const emptyDraft = { scope: '', name: '', purpose: '', instructions: '' }
const draftFields = [
  { key: 'name', label: 'Name', maxLength: 120 },
  { key: 'purpose', label: 'Purpose', maxLength: 160 },
  { key: 'instructions', label: 'Instructions', maxLength: 600 }
] as const
const textFields = draftFields.filter(field => field.key !== 'name')
const limitFields = [
  { key: 'wallSeconds', label: 'Run time limit (seconds)', name: 'run time limit', min: 1, max: 300,
    method: 'setAgentDraftWallLimit' },
  { key: 'toolCalls', label: 'Maximum tool calls per run', name: 'tool call limit', min: 0, max: 64,
    method: 'setAgentDraftToolLimit' },
  { key: 'inputTokens', label: 'Maximum input tokens per model request', name: 'input token limit', min: 0, max: 32768,
    method: 'setAgentDraftInputTokenLimit' },
  { key: 'outputTokens', label: 'Output token budget per run', name: 'output token budget', min: 0, max: 4096,
    method: 'setAgentDraftOutputTokenLimit' },
  { key: 'readRetries', label: 'Retries per read-only tool call', name: 'read-only retry limit', min: 0, max: 1,
    method: 'setAgentDraftReadRetryLimit' }
] as const

export function AgentDraftLifecycle({ agents, scopes, disabled, reload }: {
  agents: WorkspaceAgentRevision[] | undefined
  scopes: string[]
  disabled: boolean
  reload: () => Promise<void>
}): ReactElement | null {
  const [selectedId, setSelectedId] = useState('')
  const [editedName, setEditedName] = useState<{ revision: string; text: string }>()
  const [feedback, setFeedback] = useState('')
  const [busy, setBusy] = useState(false)
  const [newDraft, setNewDraft] = useState<typeof emptyDraft & { form: symbol }>()
  const currentCreateForm = useRef<symbol>()
  const [textEditor, setTextEditor] = useState<{
    requestId: string
    revision: string
    field: DraftEditorField
    saved: string | null
    value: string
  }>()
  const [loadingText, setLoadingText] = useState(false)
  const textRequest = useRef<string | null>(null)
  const currentEditor = useRef<string | null>(null)
  const pending = useRef<string | null>(null)
  const selected = agents?.find(agent => agent.agentId === selectedId)
  const name = editedName && editedName.revision === selected?.revision ? editedName.text : selected?.name ?? ''
  const editor = textEditor?.revision === selected?.revision ? textEditor : undefined

  useLayoutEffect(() => () => {
    const requestId = pending.current ?? textRequest.current
    textRequest.current = null
    pending.current = null
    currentEditor.current = null
    currentCreateForm.current = undefined
    if (requestId) void window.rex.cancelAgentDraftConfirmation(requestId).catch(() => undefined)
  }, [])

  function closeCreateForm(): void {
    currentCreateForm.current = undefined
    setNewDraft(undefined)
  }

  function updateCreateForm(change: Partial<typeof emptyDraft>): void {
    if (newDraft && newDraft.form === currentCreateForm.current && !pending.current) {
      setNewDraft({ ...newDraft, ...change })
    }
  }

  function closeDraftEditor(requestId?: string): void {
    if (requestId && !canUseDraftEditor(requestId)) return
    currentEditor.current = null
    setTextEditor(undefined)
  }

  function canUseDraftEditor(requestId: string): boolean {
    return !disabled && !pending.current && currentEditor.current === requestId
  }

  async function runChange(
    perform: (requestId: string) => Promise<AgentDraftLifecycleResult | AgentDraftEditResult>,
    draftAction?: 'create' | 'setModel' | 'removeCapability' | DraftEditorField,
    editorRequestId?: string
  ): Promise<void> {
    if (disabled || pending.current || textRequest.current) return
    if (editorRequestId && !canUseDraftEditor(editorRequestId)) return
    const requestId = crypto.randomUUID()
    pending.current = requestId
    setBusy(true)
    setFeedback('')
    let result: AgentDraftLifecycleResult | AgentDraftEditResult
    try {
      result = await perform(requestId)
    } catch {
      result = { status: 'unavailable' }
    }
    if (pending.current !== requestId) return
    const unconfirmedCreation = draftAction === 'create' && result.status === 'unavailable'
    if (unconfirmedCreation) closeCreateForm()
    if (result.status !== 'cancelled') {
      setEditedName(undefined)
      closeDraftEditor()
      await reload()
    }
    if (pending.current !== requestId) return
    pending.current = null
    setBusy(false)
    if (result.status === 'ready' && draftAction) {
      setSelectedId(result.draft.agentId)
      if (draftAction === 'create') closeCreateForm()
      const savedMessages = {
        create: 'Private agent draft saved.', setModel: 'Local model saved to the draft.',
        purpose: 'Draft purpose saved.', instructions: 'Draft instructions saved.',
        wallSeconds: 'Draft run time limit saved.', toolCalls: 'Draft tool call limit saved.',
        inputTokens: 'Draft input token limit saved.', outputTokens: 'Draft output token budget saved.',
        readRetries: 'Draft read-only retry limit saved.', privateMemory: 'Draft private memory setting saved.',
        clockAllowed: 'Draft clock setting saved.', removeCapability: 'Capability access removed from the draft.'
      }
      setFeedback(savedMessages[draftAction])
    } else if (unconfirmedCreation) {
      setFeedback('AskRex could not confirm the save. Check the agent list before creating another draft.')
    } else if (editorRequestId && result.status === 'unavailable') {
      setFeedback('AskRex could not confirm the save. Reopen the editor to check the saved value.')
    } else {
      setFeedback(messages[result.status])
    }
  }

  async function loadDraftText(agent: WorkspaceAgentRevision, field: DraftEditorField): Promise<void> {
    if (disabled || pending.current || textRequest.current) return
    closeDraftEditor()
    const request = crypto.randomUUID()
    textRequest.current = request
    setLoadingText(true)
    setFeedback('')
    const result = await window.rex.getAgentDraftText(agent.agentId, agent.scope, agent.revision, request)
      .catch((): AgentDraftTextResult => ({ status: 'unavailable' }))
    if (textRequest.current !== request) return
    textRequest.current = null
    setLoadingText(false)
    if (result.status === 'ready') {
      const value = result[field]
      const saved = value === null || value === undefined ? null : String(value)
      currentEditor.current = request
      setTextEditor({ requestId: request, revision: agent.revision, field, saved, value: saved ?? '' })
    } else setFeedback(messages[result.status])
  }

  function changeAgent(agent: WorkspaceAgentRevision, change?: AgentChange): void {
    const target = [agent.agentId, agent.scope, agent.revision] as const
    void runChange((requestId) => {
      if (change?.kind === 'rename') return window.rex.renameAgentDraft(...target, requestId, change.name)
      if (change?.kind === 'archive') return window.rex.archiveAgentDraft(...target, requestId)
      if (change?.kind === 'model') return window.rex.setAgentDraftModel(...target, requestId)
      if (change?.kind === 'pause' || change?.kind === 'revoke') {
        return window.rex.restrictAgent(...target, requestId, change.kind)
      }
      if (agent.lifecycle === 'draft') return window.rex.validateAgentDraft(...target, requestId)
      if (agent.lifecycle === 'validated') return window.rex.approveAgentDraft(...target, requestId)
      if (agent.lifecycle === 'paused') return window.rex.resumeAgent(...target, requestId)
      if (agent.lifecycle === 'revoked') return window.rex.reapproveAgent(...target, requestId)
      return window.rex.activateAgentDraft(...target, requestId)
    }, change?.kind === 'model' ? 'setModel' : undefined)
  }

  if (!agents?.length && !scopes.length && !feedback && !busy) return null
  const canCreate = newDraft && scopes.includes(newDraft.scope) && draftFields.every(({ key }) =>
    newDraft[key].trim() && !/[\p{C}\p{Zl}\p{Zp}]/u.test(newDraft[key]))
  return (
    <div className="space-y-2 border-t border-border pt-3" aria-busy={busy}>
      <h4 className="font-medium text-text-primary">Agent lifecycle</h4>
      {scopes.length > 0 && (newDraft ? (
        <form className="space-y-2" onSubmit={event => {
          event.preventDefault()
          if (!canCreate || newDraft.form !== currentCreateForm.current) return
          const { scope, name, purpose, instructions } = newDraft
          void runChange(
            requestId => window.rex.createAgentDraft(scope, requestId, name.trim(), purpose.trim(), instructions.trim()),
            'create'
          )
        }}>
          <label className="flex items-center justify-between gap-3">
            <span>Draft workspace</span>
            <select className="rounded border border-border bg-surface px-2 py-1"
              value={scopes.includes(newDraft.scope) ? newDraft.scope : ''} disabled={disabled || busy}
              onChange={event => updateCreateForm({ scope: event.target.value })} required>
              <option value="">Choose a workspace</option>
              {scopes.map(scope => <option key={scope} value={scope}>{scope}</option>)}
            </select>
          </label>
          {draftFields.map(({ key, label, maxLength }) => (
            <label key={key} className="block space-y-1">
              <span>{label}</span>
              <input type="text" className="block w-full rounded border border-border bg-surface px-2 py-1"
                value={newDraft[key]} maxLength={maxLength} required disabled={disabled || busy}
                onChange={event => updateCreateForm({ [key]: event.target.value })} />
            </label>
          ))}
          <p className="text-xs text-text-secondary">Keep passwords and other secrets out of agent instructions.</p>
          <div className="flex flex-wrap gap-2">
            <button type="submit" className="rounded border border-border px-2 py-1"
              disabled={disabled || busy || !canCreate}>Review new draft</button>
            <button type="button" className="rounded border border-border px-2 py-1"
              disabled={busy} onClick={() => {
                if (newDraft.form === currentCreateForm.current && !pending.current) closeCreateForm()
              }}>Close form</button>
          </div>
        </form>
      ) : (
        <button type="button" className="rounded border border-border px-2 py-1" disabled={disabled || busy}
          onClick={() => {
            if (disabled || pending.current || currentCreateForm.current) return
            const form = Symbol()
            currentCreateForm.current = form
            setFeedback('')
            setNewDraft({ ...emptyDraft, form, scope: scopes.length === 1 ? scopes[0] : '' })
          }}>
          New agent draft
        </button>
      ))}
      {Boolean(agents?.length) && (
        <label className="flex items-center justify-between gap-3">
          <span>Agent to review</span>
          <select className="rounded border border-border bg-surface px-2 py-1"
            value={selected?.agentId ?? ''} disabled={disabled || busy}
            onChange={event => {
              const requestId = textRequest.current
              textRequest.current = null
              if (requestId) void window.rex.cancelAgentDraftConfirmation(requestId).catch(() => undefined)
              setLoadingText(false)
              closeDraftEditor()
              setSelectedId(event.target.value)
              setEditedName(undefined)
              setFeedback('')
            }}>
            <option value="">Choose an agent</option>
            {agents?.map(({ agentId, name, scope }) => (
              <option key={agentId} value={agentId}>{name} ({scope})</option>
            ))}
          </select>
        </label>
      )}
      {selected && (
        <div className="flex items-center justify-between gap-3">
          <span>{steps[selected.lifecycle].label}</span>
          <div className="flex flex-wrap gap-2">
            {steps[selected.lifecycle].action && (
              <button type="button" className="rounded border border-border px-2 py-1"
                disabled={disabled || busy} onClick={() => void changeAgent(selected)}>
                {steps[selected.lifecycle].action}
              </button>
            )}
            {selected.lifecycle === 'active' && (
              <button type="button" className="rounded border border-border px-2 py-1"
                disabled={disabled || busy} onClick={() => void changeAgent(selected, { kind: 'pause' })}>Pause agent</button>
            )}
            {['approved', 'active', 'paused'].includes(selected.lifecycle) && (
              <button type="button" className="rounded border border-border px-2 py-1"
                disabled={disabled || busy} onClick={() => void changeAgent(selected, { kind: 'revoke' })}>Revoke approval</button>
            )}
          </div>
        </div>
      )}
      {selected?.lifecycle === 'draft' && (
        <>
          <form className="flex flex-wrap items-end gap-2" onSubmit={event => {
            event.preventDefault()
            const next = name.trim()
            if (next && next !== selected.name) void changeAgent(selected, { kind: 'rename', name: next })
          }}>
            <label className="flex flex-col gap-1">
              <span>Draft name</span>
              <input type="text" className="rounded border border-border bg-surface px-2 py-1"
                value={name} maxLength={120} disabled={disabled || busy}
                onChange={event => setEditedName({ revision: selected.revision, text: event.target.value })} />
            </label>
            <button type="submit" className="rounded border border-border px-2 py-1"
              disabled={disabled || busy || !name.trim() || name.trim() === selected.name}>Rename draft</button>
            <button type="button" className="rounded border border-border px-2 py-1"
              disabled={disabled || busy} onClick={() => changeAgent(selected, { kind: 'model' })}>
              Use configured local model
            </button>
            <button type="button" className="rounded border border-border px-2 py-1"
              disabled={disabled || busy} onClick={() => void changeAgent(selected, { kind: 'archive' })}>Archive draft</button>
          </form>
          <div className="flex flex-wrap gap-2">
            {!editor && <button type="button" className="rounded border border-border px-2 py-1"
              disabled={disabled || busy || loadingText} onClick={() => void loadDraftText(selected, 'clockAllowed')}>
              Review local clock access
            </button>}
            {editor?.field === 'clockAllowed' && (
              <div className="space-y-2">
                <p>{editor.saved === null ? 'The existing clock rules require separate review.'
                  : editor.saved === 'true' ? 'This draft allows reading the local clock.'
                    : 'This draft has no local clock access.'}</p>
                {editor.saved !== null && <button type="button" className="rounded border border-border px-2 py-1"
                  disabled={disabled || busy} onClick={() => void runChange(requestId => window.rex.setAgentDraftClock(
                    selected.agentId, selected.scope, selected.revision, requestId, editor.saved === 'false'
                  ), 'clockAllowed', editor.requestId)}>
                  {editor.saved === 'true' ? 'Review removing clock access' : 'Review allowing clock access'}
                </button>}
                <button type="button" className="rounded border border-border px-2 py-1"
                  disabled={disabled || busy} onClick={() => closeDraftEditor(editor.requestId)}>Close editor</button>
              </div>
            )}
            {!editor && <button type="button" className="rounded border border-border px-2 py-1"
              disabled={disabled || busy || loadingText} onClick={() => void loadDraftText(selected, 'privateMemory')}>
              Review private memory access
            </button>}
            {editor?.field === 'privateMemory' && (
              <div className="space-y-2">
                <p>{editor.saved === null ? 'This draft’s memory policy cannot be edited here.'
                  : editor.saved === 'true' ? 'Private memory access is allowed in this draft.'
                    : 'Private memory access is off in this draft.'}</p>
                {editor.saved !== null && <button type="button" className="rounded border border-border px-2 py-1"
                  disabled={disabled || busy} onClick={() => void runChange(requestId => window.rex.setAgentDraftPrivateMemory(
                    selected.agentId, selected.scope, selected.revision, requestId, editor.saved === 'false'
                  ), 'privateMemory', editor.requestId)}>
                  {editor.saved === 'true' ? 'Review turning off access' : 'Review allowing access'}
                </button>}
                <button type="button" className="rounded border border-border px-2 py-1"
                  disabled={disabled || busy} onClick={() => closeDraftEditor(editor.requestId)}>Close editor</button>
              </div>
            )}
            {textFields.map(({ key, label, maxLength }) => {
              if (editor?.field === key) {
                const text = editor.value.trim()
                const canSave = Boolean(text) && text !== editor.saved && !/[\p{C}\p{Zl}\p{Zp}]/u.test(text)
                return (
                  <form key={key} className="flex flex-wrap items-end gap-2" onSubmit={event => {
                    event.preventDefault()
                    if (!canSave) return
                    void runChange(requestId => window.rex.setAgentDraftText(
                      selected.agentId, selected.scope, selected.revision, requestId, key, text
                    ), key, editor.requestId)
                  }}>
                    <label className="flex min-w-0 flex-1 flex-col gap-1">
                      <span>{label}</span>
                      {editor.saved === null && <span className="text-xs">Legacy text cannot be shown here.</span>}
                      <input type="text" className="rounded border border-border bg-surface px-2 py-1"
                        value={editor.value} maxLength={maxLength} required disabled={disabled || busy}
                        onChange={event => {
                          if (canUseDraftEditor(editor.requestId)) setTextEditor({ ...editor, value: event.target.value })
                        }} />
                    </label>
                    <button type="submit" className="rounded border border-border px-2 py-1"
                      disabled={disabled || busy || !canSave}>Review {key}</button>
                    <button type="button" className="rounded border border-border px-2 py-1"
                      disabled={disabled || busy} onClick={() => closeDraftEditor(editor.requestId)}>Close editor</button>
                  </form>
                )
              }
              if (editor) return null
              return <button key={key} type="button" className="rounded border border-border px-2 py-1"
                disabled={disabled || busy || loadingText} onClick={() => void loadDraftText(selected, key)}>Edit {key}</button>
            })}
            {limitFields.map(({ key, label, name, min, max, method }) => {
              if (!editor) return (
                <button key={key} type="button" className="rounded border border-border px-2 py-1"
                  disabled={disabled || busy || loadingText} onClick={() => void loadDraftText(selected, key)}>
                  Edit {name}
                </button>
              )
              if (editor.field !== key) return null
              const value = Number(editor.value)
              const canSave = editor.value.trim() !== '' && Number.isInteger(value) &&
                value >= min && value <= max && String(value) !== editor.saved
              return (
                <form key={key} className="flex flex-wrap items-end gap-2" onSubmit={event => {
                  event.preventDefault()
                  if (!canSave) return
                  void runChange(requestId => window.rex[method](
                    selected.agentId, selected.scope, selected.revision, requestId, value
                  ), key, editor.requestId)
                }}>
                  <label className="flex flex-col gap-1">
                    <span>{label}</span>
                    <input type="number" min={min} max={max} step={1} required
                      className="rounded border border-border bg-surface px-2 py-1"
                      value={editor.value} disabled={disabled || busy}
                      onChange={event => {
                        if (canUseDraftEditor(editor.requestId)) setTextEditor({ ...editor, value: event.target.value })
                      }} />
                  </label>
                  <button type="submit" className="rounded border border-border px-2 py-1"
                    disabled={disabled || busy || !canSave}>Review {name}</button>
                  <button type="button" className="rounded border border-border px-2 py-1"
                    disabled={disabled || busy} onClick={() => closeDraftEditor(editor.requestId)}>Close editor</button>
                </form>
              )
            })}
          </div>
          {editor?.field === 'instructions' && (
            <p className="text-xs text-text-secondary">Keep passwords and other secrets out of agent instructions.</p>
          )}
          {(editor?.field === 'inputTokens' || editor?.field === 'outputTokens') && (
            <p className="text-xs text-text-secondary">A limit of zero blocks model requests for this agent.</p>
          )}
          <AgentDraftReferences key={`${selected.scope}:${selected.agentId}:${selected.revision}`}
            agent={selected} disabled={disabled || busy || loadingText}
            removeCapability={capabilityId => void runChange(requestId => window.rex.removeAgentDraftCapability(
              selected.agentId, selected.scope, selected.revision, requestId, capabilityId
            ), 'removeCapability')} />
        </>
      )}
      <p role="status">{busy ? 'Checking agent status' : loadingText ? 'Loading draft settings' : feedback}</p>
    </div>
  )
}
