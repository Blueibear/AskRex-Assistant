import { useLayoutEffect, useMemo, useRef, useState, type ReactElement } from 'react'
import { draftAutomationFields, storedAutomationLabels, type AgentDraftAutomationField } from '../../types/agentDraftAutomation'
import type { AgentDraftEditResult, AgentDraftLifecycleResult, AgentDraftTextField, AgentDraftTextResult, AgentRestriction, WorkspaceAgent, WorkspaceAgentRevision } from '../../types/ipc'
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
  private_memory_withdrawn: 'Private memory use stopped. The agent status is unchanged and its saved notes are kept.',
  blocked: 'AskRex could not advance this agent. Check its references, workspace access, and local model readiness.',
  model_unavailable: 'Choose a supported local model in Models settings before saving it to this draft.',
  procedure_unavailable: 'No single eligible procedure matched. Check its exact name and the capability allowances for this draft.',
  unavailable: 'AskRex could not confirm the change. Check the refreshed status before trying again.',
  cancelled: 'Confirmation cancelled.',
  conflict: 'The saved agent changed. Review its current status before trying again.'
}

type AgentChange = { kind: 'rename'; name: string } | { kind: 'archive' | 'model' } | { kind: AgentRestriction }
type DraftEditorField = AgentDraftTextField | (typeof limitFields)[number]['key'] |
  'privateMemory' | 'clockAllowed' | 'motionAllowed' | AgentDraftAutomationField
type DraftEditor = {
  requestId: string
  visit: symbol
  field: DraftEditorField
  saved: string | null
  value: string
}
const automationFields = ['manualTrigger', 'inboxNotice'] as const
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

type DraftFieldRenderer = {
  selected: WorkspaceAgentRevision
  editor: DraftEditor | undefined
  disabled: boolean
  busy: boolean
  loadingText: boolean
  currentEditor: { current: DraftEditor | null }
  loadDraftText: (agent: WorkspaceAgentRevision, field: DraftEditorField) => Promise<void>
  closeDraftEditor: (requestId?: string) => void
  updateDraftEditorValue: (requestId: string, value: string) => void
  runChange: (
    perform: (requestId: string) => Promise<AgentDraftLifecycleResult | AgentDraftEditResult>,
    draftAction?: DraftEditorField,
    editorRequestId?: string
  ) => Promise<void>
}

// Keep visit ownership and request admission in AgentDraftLifecycle.
function renderDraftFieldEditors({
  selected, editor, disabled, busy, loadingText, currentEditor,
  loadDraftText, closeDraftEditor, updateDraftEditorValue, runChange
}: DraftFieldRenderer): ReactElement {
  return (
    <div className="flex flex-wrap gap-2">
      {automationFields.map(field => {
        const { group, name: setting } = draftAutomationFields[field]
        if (!editor) return (
          <button key={field} type="button" className="rounded border border-border px-2 py-1"
            disabled={disabled || busy || loadingText} onClick={() => void loadDraftText(selected, field)}>
            Edit draft {group}
          </button>
        )
        if (editor.field !== field) return null
        const add = editor.saved === 'false'
        const target = editor.saved === null ? `existing ${group}` : setting
        return (
          <div key={field} className="space-y-2">
            <p>{editor.saved === null ? `This draft has existing ${group} you can remove.`
              : add ? `This draft has no saved ${setting}.` : `This draft has a saved ${setting}.`}</p>
            <p className="text-xs text-text-secondary">Draft settings stay inactive.</p>
            <button type="button" className="rounded border border-border px-2 py-1"
              disabled={disabled || busy} onClick={() => void runChange(requestId => window.rex.setAgentDraftAutomation(
                selected.agentId, selected.scope, selected.revision, requestId, field, add
              ), field, editor.requestId)}>
              Review {add ? 'adding' : 'removing'} {target}
            </button>
            <button type="button" className="ml-2 rounded border border-border px-2 py-1"
              disabled={disabled || busy} onClick={() => closeDraftEditor(editor.requestId)}>Close editor</button>
          </div>
        )
      })}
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
        disabled={disabled || busy || loadingText} onClick={() => void loadDraftText(selected, 'motionAllowed')}>
        Review iPhone motion access
      </button>}
      {editor?.field === 'motionAllowed' && (
        <div className="space-y-2">
          <p>{editor.saved === null ? 'The existing iPhone motion rules require separate review.'
            : editor.saved === 'true' ? 'This draft lets the agent ask for one iPhone gyroscope reading at a time.'
              : 'This draft has no iPhone motion access.'}</p>
          {editor.saved !== null && <button type="button" className="rounded border border-border px-2 py-1"
            disabled={disabled || busy} onClick={() => void runChange(requestId => window.rex.setAgentDraftMotion(
              selected.agentId, selected.scope, selected.revision, requestId, editor.saved === 'false'
            ), 'motionAllowed', editor.requestId)}>
            {editor.saved === 'true' ? 'Review removing iPhone motion access' : 'Review allowing iPhone motion access'}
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
              if (!canSave || currentEditor.current !== editor) return
              void runChange(requestId => window.rex.setAgentDraftText(
                selected.agentId, selected.scope, selected.revision, requestId, key, text
              ), key, editor.requestId)
            }}>
              <label className="flex min-w-0 flex-1 flex-col gap-1">
                <span>{label}</span>
                {editor.saved === null && <span className="text-xs">Legacy text cannot be shown here.</span>}
                <input type="text" className="rounded border border-border bg-surface px-2 py-1"
                  value={editor.value} maxLength={maxLength} required disabled={disabled || busy}
                  onChange={event => updateDraftEditorValue(editor.requestId, event.target.value)} />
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
              if (!canSave || currentEditor.current !== editor) return
            void runChange(requestId => window.rex[method](
              selected.agentId, selected.scope, selected.revision, requestId, value
            ), key, editor.requestId)
          }}>
            <label className="flex flex-col gap-1">
              <span>{label}</span>
              <input type="number" min={min} max={max} step={1} required
                className="rounded border border-border bg-surface px-2 py-1"
                value={editor.value} disabled={disabled || busy}
                onChange={event => updateDraftEditorValue(editor.requestId, event.target.value)} />
            </label>
            <button type="submit" className="rounded border border-border px-2 py-1"
              disabled={disabled || busy || !canSave}>Review {name}</button>
            <button type="button" className="rounded border border-border px-2 py-1"
              disabled={disabled || busy} onClick={() => closeDraftEditor(editor.requestId)}>Close editor</button>
          </form>
        )
      })}
    </div>
  )
}

export function AgentDraftLifecycle({ agents, memoryAgents = [], scopes, disabled, reload }: {
  agents: WorkspaceAgentRevision[] | undefined
  memoryAgents?: WorkspaceAgent[]
  scopes: string[]
  disabled: boolean
  reload: () => Promise<void>
}): ReactElement | null {
  const [selectedId, setSelectedId] = useState('')
  const [editedName, setEditedName] = useState<{ revision: string; text: string }>()
  const currentEditedName = useRef<typeof editedName>()
  const [feedback, setFeedback] = useState('')
  const [busy, setBusy] = useState(false)
  const [newDraft, setNewDraft] = useState<typeof emptyDraft & { form: symbol }>()
  const currentCreateForm = useRef<typeof newDraft>()
  const [textEditor, setTextEditor] = useState<DraftEditor>()
  const [loadingText, setLoadingText] = useState(false)
  const [focusEpoch, setFocusEpoch] = useState(0)
  const textRequest = useRef<string | null>(null)
  const activeTextVisit = useRef<symbol | null>(null)
  const currentEditor = useRef<DraftEditor | null>(null)
  const pending = useRef<{ id: string; awaitingResult: boolean } | null>(null)
  const activeSaveVisit = useRef<symbol | null>(null)
  const selected = agents?.find(agent => agent.agentId === selectedId)
  const name = editedName && editedName.revision === selected?.revision ? editedName.text : selected?.name ?? ''
  const saveKey = disabled ? null : JSON.stringify([selectedId, selected?.scope, selected?.revision, selected?.lifecycle])
  const saveVisit = useMemo(() => saveKey === null ? null : Symbol(), [saveKey])
  const textVisit = useMemo(() => saveVisit !== null && selected?.lifecycle === 'draft' ? Symbol(String(focusEpoch)) : null,
    [saveVisit, selected?.lifecycle, focusEpoch])
  const editor = textEditor?.visit === textVisit ? textEditor : undefined

  useLayoutEffect(() => () => {
    const request = pending.current
    pending.current = null
    currentCreateForm.current = undefined
    if (request?.awaitingResult) void window.rex.cancelAgentDraftConfirmation(request.id).catch(() => undefined)
  }, [])

  useLayoutEffect(() => {
    activeSaveVisit.current = saveVisit
    return () => {
      activeSaveVisit.current = null
      const request = pending.current
      // A verified save can replace the revision when its own reload finishes.
      if (!request?.awaitingResult) return
      pending.current = null
      setBusy(false)
      void window.rex.cancelAgentDraftConfirmation(request.id).catch(() => undefined)
    }
  }, [saveVisit])

  useLayoutEffect(() => {
    activeTextVisit.current = textVisit
    setTextEditor(undefined)
    setLoadingText(false)
    if (textVisit === null) return
    function retireOnBlur(): void {
      retireTextVisit()
      setFocusEpoch(epoch => epoch + 1)
    }
    window.addEventListener('blur', retireOnBlur)
    return () => {
      window.removeEventListener('blur', retireOnBlur)
      retireTextVisit()
    }
  }, [textVisit])

  function retireTextVisit(): void {
    activeTextVisit.current = null
    currentEditor.current = null
    const requestId = textRequest.current
    textRequest.current = null
    if (requestId) void window.rex.cancelAgentDraftConfirmation(requestId).catch(() => undefined)
  }

  function setCreateForm(form?: typeof newDraft): void {
    currentCreateForm.current = form
    setNewDraft(form)
  }

  function closeCreateForm(): void {
    setCreateForm()
  }

  function updateCreateForm(change: Partial<typeof emptyDraft>): void {
    const current = currentCreateForm.current
    if (current && newDraft?.form === current.form && !pending.current) {
      setCreateForm({ ...current, ...change })
    }
  }

  function setDraftName(entry?: typeof editedName): void {
    currentEditedName.current = entry
    setEditedName(entry)
  }

  function canUseDraftName(): boolean {
    return textVisit !== null && activeTextVisit.current === textVisit &&
      !document.hidden && document.hasFocus() && !pending.current
  }

  function closeDraftEditor(requestId?: string): void {
    if (requestId && !canUseDraftEditor(requestId)) return
    currentEditor.current = null
    setTextEditor(undefined)
  }

  function canUseDraftEditor(requestId: string): boolean {
    return !disabled && !document.hidden && document.hasFocus() &&
      !pending.current && currentEditor.current?.requestId === requestId
  }

  function updateDraftEditorValue(requestId: string, value: string): void {
    const current = currentEditor.current
    if (current?.requestId !== requestId || !canUseDraftEditor(requestId) || current.value === value) return
    const next = { ...current, value }
    currentEditor.current = next
    setTextEditor(next)
  }

  async function runChange(
    perform: (requestId: string) => Promise<AgentDraftLifecycleResult | AgentDraftEditResult>,
    draftAction?: 'create' | 'clone' | 'setModel' | 'removeCapability' | 'addProcedure' | 'removeProcedure' |
      'removeObsoleteProcedures' | 'clearAutomation' | 'clearPolicy' | DraftEditorField,
    editorRequestId?: string
  ): Promise<void> {
    if (saveVisit === null || activeSaveVisit.current !== saveVisit || document.hidden || !document.hasFocus() ||
      pending.current || textRequest.current) return
    if (editorRequestId && !canUseDraftEditor(editorRequestId)) return
    const requestId = crypto.randomUUID()
    const request = { id: requestId, awaitingResult: true }
    pending.current = request
    setBusy(true)
    setFeedback('')
    let result: AgentDraftLifecycleResult | AgentDraftEditResult
    try {
      result = await perform(requestId)
    } catch {
      result = { status: 'unavailable' }
    }
    if (pending.current !== request) return
    request.awaitingResult = false
    const unconfirmedCreation = draftAction === 'create' && result.status === 'unavailable'
    if (unconfirmedCreation) closeCreateForm()
    if (result.status !== 'cancelled') {
      setDraftName()
      closeDraftEditor()
      await reload()
    }
    if (pending.current !== request) return
    pending.current = null
    setBusy(false)
    if (result.status === 'ready' && draftAction) {
      setSelectedId(result.draft.agentId)
      if (draftAction === 'create') closeCreateForm()
      const savedMessages = {
        create: 'Private agent draft saved.',
        clone: 'Copy saved as a new draft. Choose its model and tools before validating it.',
        setModel: 'Local model saved to the draft.',
        purpose: 'Draft purpose saved.', instructions: 'Draft instructions saved.',
        wallSeconds: 'Draft run time limit saved.', toolCalls: 'Draft tool call limit saved.',
        inputTokens: 'Draft input token limit saved.', outputTokens: 'Draft output token budget saved.',
        readRetries: 'Draft read-only retry limit saved.', privateMemory: 'Draft private memory setting saved.',
        clockAllowed: 'Draft clock setting saved.', motionAllowed: 'Draft iPhone motion setting saved.',
        removeCapability: 'Capability access removed from the draft.',
        addProcedure: 'Private procedure linked to the draft.',
        removeProcedure: 'Procedure link removed. The stored procedure is kept.',
        removeObsoleteProcedures: 'Obsolete procedure references removed from the draft.',
        clearAutomation: 'Saved automation settings removed from the draft.',
        clearPolicy: 'Saved policy removed from the draft.',
        manualTrigger: 'Draft trigger settings saved. They stay inactive.',
        inboxNotice: 'Draft notification settings saved. They stay inactive.'
      }
      setFeedback(savedMessages[draftAction])
    } else if (unconfirmedCreation) {
      setFeedback('AskRex could not confirm the save. Check the agent list before creating another draft.')
    } else if (editorRequestId && result.status === 'unavailable') {
      setFeedback('AskRex could not confirm the save. Reopen the editor to check the saved value.')
    } else if (draftAction === 'removeProcedure' && result.status === 'procedure_unavailable') {
      setFeedback('No single linked procedure matched. Check the exact name of the procedure linked to this draft.')
    } else if (result.status === 'validated' && result.storedAutomation) {
      setFeedback(`${messages.validated} ${storedAutomationLabels[result.storedAutomation]} stay inactive.`)
    } else {
      setFeedback(messages[result.status])
    }
  }

  async function loadDraftText(agent: WorkspaceAgentRevision, field: DraftEditorField): Promise<void> {
    if (textVisit === null || activeTextVisit.current !== textVisit || document.hidden || !document.hasFocus() ||
      pending.current || textRequest.current) return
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
      if ((field === 'manualTrigger' || field === 'inboxNotice') && value === undefined) {
        setFeedback('Could not read the saved draft setting.')
        return
      }
      const saved = value === null || value === undefined ? null : String(value)
      const next = { requestId: request, visit: textVisit, field, saved, value: saved ?? '' }
      currentEditor.current = next
      setTextEditor(next)
    } else setFeedback(messages[result.status])
  }

  function changeAgent(agent: WorkspaceAgentRevision, change?: AgentChange): void {
    const target = [agent.agentId, agent.scope, agent.revision] as const
    void runChange((requestId) => {
      if (change?.kind === 'rename') return window.rex.renameAgentDraft(...target, requestId, change.name)
      if (change?.kind === 'archive') return window.rex.archiveAgentDraft(...target, requestId)
      if (change?.kind === 'model') return window.rex.setAgentDraftModel(...target, requestId)
      if (change?.kind === 'pause' || change?.kind === 'revoke' || change?.kind === 'private_memory') {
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
          if (!canCreate || newDraft !== currentCreateForm.current) return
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
                if (newDraft.form === currentCreateForm.current?.form && !pending.current) closeCreateForm()
              }}>Close form</button>
          </div>
        </form>
      ) : (
        <button type="button" className="rounded border border-border px-2 py-1" disabled={disabled || busy}
          onClick={() => {
            if (disabled || pending.current || currentCreateForm.current) return
            setFeedback('')
            setCreateForm({ ...emptyDraft, form: Symbol(), scope: scopes.length === 1 ? scopes[0] : '' })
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
              if (saveVisit === null || activeSaveVisit.current !== saveVisit || pending.current ||
                event.target.value === selectedId) return
              activeSaveVisit.current = null
              retireTextVisit()
              setLoadingText(false)
              closeDraftEditor()
              setSelectedId(event.target.value)
              setDraftName()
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
            {['approved', 'active', 'paused', 'revoked'].includes(selected.lifecycle) &&
              memoryAgents.some(agent => agent.agentId === selected.agentId && agent.scope === selected.scope) && (
              <button type="button" className="rounded border border-border px-2 py-1"
                disabled={disabled || busy} onClick={() => void changeAgent(selected, { kind: 'private_memory' })}>
                Stop private memory use
              </button>
            )}
          </div>
        </div>
      )}
      {selected?.lifecycle === 'draft' && (
        <>
          <form className="flex flex-wrap items-end gap-2" onSubmit={event => {
            event.preventDefault()
            if (!canUseDraftName() || editedName?.revision !== selected.revision ||
                currentEditedName.current !== editedName) return
            const next = name.trim()
            if (next && next !== selected.name) void changeAgent(selected, { kind: 'rename', name: next })
          }}>
            <label className="flex flex-col gap-1">
              <span>Draft name</span>
              <input type="text" className="rounded border border-border bg-surface px-2 py-1"
                value={name} maxLength={120} disabled={disabled || busy}
                onChange={event => {
                  if (canUseDraftName()) setDraftName({ revision: selected.revision, text: event.target.value })
                }} />
            </label>
            <button type="submit" className="rounded border border-border px-2 py-1"
              disabled={disabled || busy || !name.trim() || name.trim() === selected.name}>Rename draft</button>
            <button type="button" className="rounded border border-border px-2 py-1"
              disabled={disabled || busy} onClick={() => changeAgent(selected, { kind: 'model' })}>
              Use configured local model
            </button>
            <button type="button" className="rounded border border-border px-2 py-1"
              disabled={disabled || busy} onClick={() => void changeAgent(selected, { kind: 'archive' })}>Archive draft</button>
            <button type="button" className="rounded border border-border px-2 py-1"
              disabled={disabled || busy} onClick={() => {
                const copyName = `${selected.name} copy`.slice(0, 120).trim()
                void runChange(requestId => window.rex.cloneAgentDraft(
                  selected.agentId, selected.scope, selected.revision, requestId, copyName
                ), 'clone')
              }}>Duplicate draft</button>
          </form>
          {renderDraftFieldEditors({
            selected, editor, disabled, busy, loadingText, currentEditor,
            loadDraftText, closeDraftEditor, updateDraftEditorValue, runChange
          })}
          {editor?.field === 'instructions' && (
            <p className="text-xs text-text-secondary">Keep passwords and other secrets out of agent instructions.</p>
          )}
          {(editor?.field === 'inputTokens' || editor?.field === 'outputTokens') && (
            <p className="text-xs text-text-secondary">A limit of zero blocks model requests for this agent.</p>
          )}
          <AgentDraftReferences key={`${selected.scope}:${selected.agentId}:${selected.revision}`}
            agent={selected} disabled={disabled || busy || loadingText}
            addProcedure={name => void runChange(requestId => window.rex.addAgentDraftProcedure(
              selected.agentId, selected.scope, selected.revision, requestId, name
            ), 'addProcedure')}
            removeProcedure={name => void runChange(requestId => window.rex.removeAgentDraftProcedure(
              selected.agentId, selected.scope, selected.revision, requestId, name
            ), 'removeProcedure')}
            removeCapability={capabilityId => void runChange(requestId => window.rex.removeAgentDraftCapability(
              selected.agentId, selected.scope, selected.revision, requestId, capabilityId
            ), 'removeCapability')}
            removeObsoleteProcedures={() => void runChange(requestId => window.rex.removeObsoleteAgentDraftProcedures(
              selected.agentId, selected.scope, selected.revision, requestId
            ), 'removeObsoleteProcedures')}
            clearPolicy={policy => void runChange(requestId => window.rex.clearAgentDraftPolicy(
              selected.agentId, selected.scope, selected.revision, requestId, policy
            ), 'clearPolicy')}
            clearAutomation={() => void runChange(requestId => window.rex.clearAgentDraftAutomation(
              selected.agentId, selected.scope, selected.revision, requestId
            ), 'clearAutomation')} />
        </>
      )}
      <p role="status">{busy ? 'Checking agent status' : loadingText ? 'Loading draft settings' : feedback}</p>
    </div>
  )
}
