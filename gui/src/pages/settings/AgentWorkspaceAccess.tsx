import React, { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'
import type { AgentMonitorRegistrationResult, AgentNoteResult, AgentWorkspacesResult, McpCatalogReviewResult, McpDraftEditResult, McpDraftsResult, WorkspaceAgent } from '../../types/ipc'
import type { AgentConsentResult, CalendarAgentConsentResult, CalendarConsentKind, DailyMonitorTime } from '../../types/ipc'
import { DesktopAgentComposer } from './DesktopAgentComposer'
import { AgentRunHistory } from './AgentRunHistory'
import { AgentDraftLifecycle } from './AgentDraftLifecycle'
import { AgentMonitorSchedule, MonitorTimeZones } from './AgentMonitorSchedule'
import { HomeLightAgentPermission } from './HomeLightAgentPermission'
import { RepositoryAgentPermission } from './RepositoryAgentPermission'
import { TimerAgentPermission } from './TimerAgentPermission'
import { FileAgentReview } from './FileAgentReview'
import { useAgentConsentStatus, useFocusedPermissionStatus } from './useAgentPermissionStatus'

let nextMcpRequestId = 0

function AgentMemoryNote({ agent }: { agent: WorkspaceAgent }): React.ReactElement {
  const { agentId, scope } = agent
  const [state, setState] = useState<AgentNoteResult | { status: 'loading' } | null>(null)
  const [draft, setDraft] = useState('')
  const [busy, setBusy] = useState(false)
  const [saved, setSaved] = useState(false)
  const [visit, setVisit] = useState(0)
  const currentVisit = useRef(0)
  const noteRequest = useRef<{ id: string; mayPublish: boolean } | null>(null)
  const mounted = useRef(false)

  useLayoutEffect(() => {
    mounted.current = true
    function hideNote(): void {
      // Retire queued controls even if focus returns before React renders the cleared note.
      currentVisit.current += 1
      setVisit(currentVisit.current)
      if (noteRequest.current) noteRequest.current.mayPublish = false
      setState(null)
      setDraft('')
      setSaved(false)
      setBusy(false)
    }
    function retireNote(): void {
      const requestId = noteRequest.current?.id
      noteRequest.current = null
      if (requestId) void window.rex.cancelAgentDraftConfirmation(requestId).catch(() => undefined)
    }
    function hideWhenHidden(): void {
      if (!document.hidden) return
      retireNote()
      hideNote()
    }
    window.addEventListener('blur', hideNote)
    document.addEventListener('visibilitychange', hideWhenHidden)
    return () => {
      mounted.current = false
      retireNote()
      window.removeEventListener('blur', hideNote)
      document.removeEventListener('visibilitychange', hideWhenHidden)
    }
  }, [])

  function noteIsVisible(): boolean {
    return mounted.current && visit === currentVisit.current && !document.hidden && document.hasFocus()
  }

  async function readNote(): Promise<void> {
    if (!noteIsVisible() || noteRequest.current !== null) return
    const request = { id: crypto.randomUUID(), mayPublish: true }
    noteRequest.current = request
    setState({ status: 'loading' })
    try {
      const result = await window.rex.getAgentNote(agentId, scope, request.id)
      if (noteRequest.current !== request || !request.mayPublish || !noteIsVisible()) return
      setState(result)
      setDraft(result.status === 'ready' ? result.note : '')
    } catch {
      if (noteRequest.current === request && request.mayPublish && noteIsVisible()) setState({ status: 'unavailable' })
    } finally {
      if (noteRequest.current === request) noteRequest.current = null
    }
  }

  async function save(): Promise<void> {
    if (state?.status !== 'ready' || draft.trim() === state.note || !noteIsVisible() || noteRequest.current !== null) return
    const request = { id: crypto.randomUUID(), mayPublish: true }
    noteRequest.current = request
    setBusy(true)
    setSaved(false)
    try {
      const result = await window.rex.setAgentNote(agentId, scope, draft.trim(), state.revision, request.id)
      if (noteRequest.current !== request || !request.mayPublish || !noteIsVisible() || result.status === 'cancelled') return
      setState(result)
      setDraft(result.status === 'ready' ? result.note : '')
      setSaved(result.status === 'ready')
    } catch {
      if (noteRequest.current !== request || !request.mayPublish || !noteIsVisible()) return
      setState({ status: 'unavailable' })
      setDraft('')
    } finally {
      if (noteRequest.current === request) {
        noteRequest.current = null
        setBusy(false)
      }
    }
  }

  if (state === null) return (
    <button type="button" className="rounded border border-border px-2 py-1"
      onClick={() => void readNote()}>Show private note</button>
  )
  if (state.status === 'loading') return <p role="status">Loading private note</p>
  if (state.status !== 'ready') {
    return (
      <div className="flex items-center justify-between gap-3">
        <p role="status">AskRex could not confirm the private note.</p>
        <button type="button" className="rounded border border-border px-2 py-1"
          onClick={() => void readNote()}>Reload note</button>
      </div>
    )
  }
  return (
    <form className="space-y-2" onSubmit={(event) => { event.preventDefault(); void save() }}>
      <label className="block space-y-1">
        <span>Private note</span>
        <input
          className="block w-full rounded border border-border bg-surface px-2 py-1"
          value={draft}
          maxLength={180}
          disabled={busy}
          onChange={(event) => {
            if (!noteIsVisible()) return
            setDraft(event.target.value)
            setSaved(false)
          }}
        />
      </label>
      <button type="submit" className="rounded border border-border px-2 py-1"
        disabled={busy || draft.trim() === state.note}>
        {draft.trim() ? 'Save note' : 'Clear note'}
      </button>
      {saved && <p role="status">{state.note ? 'Private note saved.' : 'Private note cleared.'}</p>}
    </form>
  )
}

export function DisabledMcpDrafts({ scope }: { scope: string }): React.ReactElement {
  const [result, setResult] = useState<McpDraftsResult | null>(null)
  const [review, setReview] = useState<{ serverId: string; result: McpCatalogReviewResult | null } | null>(null)
  const [editor, setEditor] = useState<{ creating: boolean; serverId: string; endpoint: string } | null>(null)
  const [editStatus, setEditStatus] = useState<{ creating: boolean; status: McpDraftEditResult['status'] } | null>(null)
  const [saving, setSaving] = useState(false)
  const pending = useRef<number | null>(null)
  const inventory = useRef<Extract<McpDraftsResult, { status: 'ready' }> | null>(null)
  const [retry, setRetry] = useState(0)

  useLayoutEffect(() => {
    let request: number | null = null
    function retire(): void {
      inventory.current = null
      if (request !== null) {
        void window.rex.cancelMcpDraftOperation(request).catch(() => {})
        request = null
      }
      pending.current = null
    }
    function clear(): void {
      retire()
      setResult(null)
      setReview(null)
      setEditor(null)
      setSaving(false)
    }
    function blur(): void {
      clear()
      setEditStatus(null)
    }
    function load(): void {
      clear()
      if (document.hidden || !document.hasFocus()) return
      const current = ++nextMcpRequestId
      request = current
      window.rex.listMcpDrafts(scope, current).then(
        (value) => {
          if (current !== request || document.hidden || !document.hasFocus()) return
          inventory.current = value.status === 'ready' ? value : null
          setResult(value)
        },
        () => {
          if (current === request && !document.hidden && document.hasFocus()) {
            setResult({ status: 'unavailable' })
          }
        }
      )
    }
    load()
    window.addEventListener('focus', load)
    window.addEventListener('blur', blur)
    document.addEventListener('visibilitychange', load)
    return () => {
      retire()
      window.removeEventListener('focus', load)
      window.removeEventListener('blur', blur)
      document.removeEventListener('visibilitychange', load)
    }
  }, [retry, scope])

  async function inspect(serverId: string): Promise<void> {
    if (result?.status !== 'ready' || inventory.current !== result || document.hidden || !document.hasFocus() ||
      pending.current !== null) return
    const requestId = ++nextMcpRequestId
    pending.current = requestId
    setReview({ serverId, result: null })
    const outcome = await window.rex.reviewMcpCatalog(scope, serverId, result.visit, requestId)
      .catch((): McpCatalogReviewResult => ({ status: 'unavailable' }))
    if (pending.current !== requestId) return
    pending.current = null
    if (document.hidden || !document.hasFocus()) {
      inventory.current = null
      setResult(null)
      setReview(null)
      return
    }
    setReview({ serverId, result: outcome })
  }

  async function saveEndpoint(): Promise<void> {
    if (!editor || result?.status !== 'ready' || inventory.current !== result || document.hidden ||
      !document.hasFocus() || pending.current !== null) return
    const requestId = ++nextMcpRequestId
    pending.current = requestId
    setEditStatus(null)
    setSaving(true)
    const save = editor.creating ? window.rex.createMcpDraft : window.rex.replaceMcpEndpoint
    const outcome = await save(
      scope, editor.serverId, result.visit, requestId, editor.endpoint.trim()
    ).catch((): McpDraftEditResult => ({ status: 'unavailable' }))
    if (pending.current !== requestId) return
    pending.current = null
    setSaving(false)
    setEditStatus({ creating: editor.creating, status: outcome.status })
    if (outcome.status === 'invalid' || outcome.status === 'cancelled') return
    inventory.current = null
    setResult(null)
    setRetry(value => value + 1)
  }

  if (result === null) return <p role="status">Loading saved MCP drafts</p>
  if (result.status === 'unavailable') {
    return (
      <div className="flex items-center justify-between gap-3">
        <p role="status">AskRex could not load the disabled MCP drafts.</p>
        <button type="button" className="rounded border border-border px-2 py-1"
          onClick={() => setRetry(value => value + 1)}>Try again</button>
      </div>
    )
  }
  const busy = saving || (review !== null && review.result === null)
  const form = editor && (
    <form className="space-y-2" aria-busy={saving}
      onSubmit={(event) => { event.preventDefault(); void saveEndpoint() }}>
      {editor.creating && (
        <label className="block space-y-1">
          <span>Server ID</span>
          <input className="block w-full rounded border border-border bg-surface px-2 py-1"
            value={editor.serverId} maxLength={48} required disabled={saving}
            aria-describedby="mcp-server-id-help"
            onChange={(event) => {
              setEditor({ ...editor, serverId: event.target.value })
              setEditStatus(null)
            }} />
          <span id="mcp-server-id-help" className="text-xs text-text-secondary">
            Start with a lowercase letter or number. Use lowercase letters, numbers, hyphens, or underscores.
          </span>
        </label>
      )}
      <label className="block space-y-1">
        <span>{editor.creating ? 'Loopback address' : 'New loopback address'}</span>
        <input className="block w-full rounded border border-border bg-surface px-2 py-1"
          value={editor.endpoint} maxLength={512} required disabled={saving}
          onChange={(event) => {
            setEditor({ ...editor, endpoint: event.target.value })
            setEditStatus(null)
          }} />
      </label>
      {editStatus?.status === 'invalid' && (
        <p role="status">
          {editor.creating && 'Check the server ID. '}
          Enter an HTTP or HTTPS address with 127.0.0.1 or [::1] and a path, such as /mcp.
        </p>
      )}
      <div className="flex gap-2">
        <button type="submit" className="rounded border border-border px-2 py-1"
          disabled={saving || !editor.serverId || !editor.endpoint.trim()}>
          {editor.creating ? 'Review new draft' : 'Review change'}
        </button>
        <button type="button" className="rounded border border-border px-2 py-1" disabled={saving}
          onClick={() => { setEditor(null); setEditStatus(null) }}>Cancel edit</button>
      </div>
    </form>
  )
  return (
    <>
      {editStatus?.status === 'saved' && <p role="status">
        {editStatus.creating ? 'Disabled draft saved.' : 'New address saved. The server remains disabled.'}
      </p>}
      {editStatus?.status === 'conflict' && <p role="status">
        {editStatus.creating ? 'This server ID is already in use.' : 'The saved draft changed. Review the current draft before editing again.'}
      </p>}
      {editStatus?.status === 'unavailable' && <p role="status">AskRex could not confirm the save.</p>}
      {(editStatus?.status === 'limit' || result.drafts.length === 64) && (
        <p role="status">This workspace has reached its 64-draft limit.</p>
      )}
      {result.drafts.length === 0 && <p>No disabled MCP drafts in this workspace.</p>}
      {editor?.creating ? form : result.drafts.length < 64 && (
        <button type="button" className="rounded border border-border px-2 py-1"
          disabled={busy || editor !== null}
          onClick={() => { setEditor({ creating: true, serverId: '', endpoint: '' }); setReview(null); setEditStatus(null) }}>
          Add disabled draft
        </button>
      )}
      {result.drafts.some(draft => draft.transport === 'http') && (
        <p className="text-xs text-text-secondary">
          Inspecting reads catalog names from the saved loopback server. This connection stays disabled.
        </p>
      )}
      <ul className="space-y-2">
        {result.drafts.map(({ serverId, transport }) => (
          <li key={serverId} className="space-y-1 break-all">
            <div className="flex items-center justify-between gap-3">
              <span>{serverId}</span>
              {transport === 'http' ? (
                <div className="flex flex-wrap gap-2">
                  <button type="button" className="rounded border border-border px-2 py-1"
                    aria-label={`Inspect catalog for ${serverId}`}
                    disabled={busy || editor !== null} onClick={() => void inspect(serverId)}>
                    Inspect catalog
                  </button>
                  <button type="button" className="rounded border border-border px-2 py-1"
                    aria-label={`Edit address for ${serverId}`} disabled={busy || editor !== null}
                    onClick={() => { setEditor({ creating: false, serverId, endpoint: '' }); setReview(null); setEditStatus(null) }}>
                    Edit address
                  </button>
                </div>
              ) : <span className="shrink-0 text-text-secondary">Local command</span>}
            </div>
            {editor && !editor.creating && editor.serverId === serverId && form}
            {review?.serverId === serverId && (
              <div className="text-xs text-text-secondary">
                {review.result === null && <p role="status">Reading catalog</p>}
                {review.result?.status === 'unavailable' && <p role="status">Catalog unavailable. Reload the workspace if the draft changed.</p>}
                {review.result?.status === 'ready' && (
                  <>
                    <p role="status">
                      {review.result.tools.length === 0 ? 'No valid tools listed.' : 'Declared tools (disabled).'}
                      {review.result.rejected > 0 && ` Rejected declarations: ${review.result.rejected}.`}
                    </p>
                    {review.result.tools.length > 0 && (
                      <ul className="list-disc pl-5">
                        {review.result.tools.map(name => <li key={name}>{name}</li>)}
                      </ul>
                    )}
                    {([
                      ['Resources', review.result.resources],
                      ['Prompts', review.result.prompts]
                    ] as const).map(([label, names]) => names !== null && (
                      <div key={label} className="mt-1">
                        <p>{label}{names.length === 0 && ' (none listed)'}</p>
                        {names.length > 0 && (
                          <ul className="list-disc pl-5">
                            {names.map((name, index) => <li key={index}>{name}</li>)}
                          </ul>
                        )}
                      </div>
                    ))}
                  </>
                )}
              </div>
            )}
          </li>
        ))}
      </ul>
    </>
  )
}

function InboxAgentPermissions({ agents, workspaceBusy }: { agents: WorkspaceAgent[]; workspaceBusy: boolean }): React.ReactElement {
  const [reload, setReload] = useState(0)
  const [busy, setBusy] = useState(false)
  const [agentId, setAgentId] = useState('')
  const [result, setResult] = useState<AgentConsentResult | null>(null)
  const pending = useRef<string | null>(null)
  const agent = agents.find(entry => entry.agentId === agentId)
  const state = useAgentConsentStatus(window.rex.getInboxAgentConsent, busy || workspaceBusy, reload)
  const approval = state?.status === 'ready' ? state.approval : null

  useEffect(() => () => {
    const request = pending.current
    pending.current = null
    if (request) void window.rex.cancelAgentDraftConfirmation(request).catch(() => undefined)
  }, [])

  async function change(target: WorkspaceAgent | null): Promise<void> {
    if (pending.current || workspaceBusy) return
    const request = crypto.randomUUID()
    pending.current = request
    setBusy(true)
    setResult(null)
    try {
      const value = await window.rex.setInboxAgentConsent(target?.agentId ?? null, target?.scope ?? null, request)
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
      <h4 className="font-medium text-text-primary">Email Inbox agent permission</h4>
      <p className="text-xs text-text-secondary">
        With permission, new Inbox additions can start a private, read-only agent run while AskRex Core is active.
      </p>
      {state === null && <p role="status">Checking Inbox agent approval</p>}
      {state?.status === 'ready' && <p role="status">
        {approval ? <>{approval.name} ({approval.scope}) is approved until {new Date(approval.expiresAt).toLocaleString()}.</>
          : 'No current Inbox agent approval.'}
      </p>}
      {state?.status === 'unavailable' && <div className="flex items-center justify-between gap-3">
        <p role="status">AskRex could not check Inbox agent approval.</p>
        <button type="button" className="rounded border border-border px-2 py-1"
          onClick={() => setReload(value => value + 1)}>Try again</button>
      </div>}
      <label className="flex items-center justify-between gap-3">
        <span>Active agent for email Inbox</span>
        <select className="rounded border border-border bg-surface px-2 py-1" value={agent?.agentId ?? ''}
          disabled={busy || workspaceBusy || agents.length === 0}
          onChange={(event) => { setAgentId(event.target.value); setResult(null) }}>
          <option value="">Choose an agent</option>
          {agents.map(({ agentId: id, name, scope }) => (
            <option key={id} value={id}>{name} ({scope})</option>
          ))}
        </select>
      </label>
      <div className="flex flex-wrap gap-2">
        <button type="button" className="rounded border border-border px-2 py-1 disabled:opacity-50"
          disabled={!agent || busy || workspaceBusy}
          onClick={() => { if (agent) void change(agent) }}>Review Inbox permission</button>
        <button type="button" className="rounded border border-border px-2 py-1 disabled:opacity-50"
          disabled={busy || workspaceBusy} onClick={() => void change(null)}>Clear Inbox permission</button>
      </div>
      {result?.status === 'saved' && <p role="status">Inbox permission saved.</p>}
      {result?.status === 'cleared' && <p role="status">Inbox permission cleared.</p>}
      {result?.status === 'unavailable' && <p role="status">AskRex could not confirm the Inbox permission change.</p>}
    </div>
  )
}

function CalendarPermissions({ agents, workspaceBusy }: { agents: WorkspaceAgent[]; workspaceBusy: boolean }): React.ReactElement {
  const [reload, setReload] = useState(0)
  const [busy, setBusy] = useState(false)
  const [changeUnconfirmed, setChangeUnconfirmed] = useState(false)
  const [agentId, setAgentId] = useState('')
  const [agentConsent, setAgentConsent] = useState<CalendarAgentConsentResult | null>(null)
  const pending = useRef<string | null>(null)
  const agent = agents.find(entry => entry.agentId === agentId)
  const state = useFocusedPermissionStatus(window.rex.getCalendarConsent, busy, reload)
  const approvalStatus = useAgentConsentStatus(window.rex.getCalendarAgentConsent, busy || workspaceBusy, reload)

  useEffect(() => () => {
    const request = pending.current
    pending.current = null
    if (request) void window.rex.cancelAgentDraftConfirmation(request).catch(() => undefined)
  }, [])

  async function change(kind: CalendarConsentKind, allowed: boolean): Promise<void> {
    if (pending.current) return
    const request = crypto.randomUUID()
    pending.current = request
    setBusy(true)
    setChangeUnconfirmed(false)
    try {
      const value = await window.rex.setCalendarConsent(kind, allowed, request)
      if (pending.current === request) setChangeUnconfirmed(value.status === 'unavailable')
    } catch {
      if (pending.current === request) setChangeUnconfirmed(true)
    } finally {
      if (pending.current === request) {
        pending.current = null
        setBusy(false)
      }
    }
  }

  async function changeAgent(target: WorkspaceAgent | null): Promise<void> {
    if (pending.current) return
    const request = crypto.randomUUID()
    pending.current = request
    setBusy(true)
    setAgentConsent(null)
    try {
      const result = await window.rex.setCalendarAgentConsent(target?.agentId ?? null, target?.scope ?? null, request)
      if (pending.current === request && result.status !== 'cancelled') setAgentConsent(result)
    } catch {
      if (pending.current === request) setAgentConsent({ status: 'unavailable' })
    } finally {
      if (pending.current === request) {
        pending.current = null
        setBusy(false)
      }
    }
  }

  return (
    <div className="space-y-2 border-t border-border pt-3" aria-busy={busy || state === null}>
      <h4 className="font-medium text-text-primary">Calendar permissions</h4>
      <p className="text-xs text-text-secondary">
        AskRex can check your assigned calendar and save upcoming event notices to your private mobile Inbox.
      </p>
      {changeUnconfirmed && <p role="status">AskRex could not confirm the calendar permission change.</p>}
      {state === null && <p role="status">Loading calendar permissions</p>}
      {state?.status === 'unavailable' && (
        <div className="flex items-center justify-between gap-3">
          <p role="status">AskRex could not confirm your calendar permissions.</p>
          <button type="button" className="rounded border border-border px-2 py-1"
            onClick={() => setReload(value => value + 1)}>Try again</button>
        </div>
      )}
      {state?.status === 'ready' && <>
        {!state.configured && <p role="status">Assign a local ICS file or HTTPS calendar feed to your profile to allow background access.</p>}
        {state.paused && <p role="status">Unattended work is paused.</p>}
        {([
          ['monitor', 'Background calendar reads', state.monitorExpiresAt],
          ['notify', 'Private mobile notices', state.notifyExpiresAt]
        ] as const).map(([kind, label, expires]) => (
          <div key={kind} className="flex items-center justify-between gap-3">
            <div>
              <p>{label}</p>
              {expires && <p className="text-xs text-text-secondary">Expires {new Date(expires).toLocaleString()}</p>}
            </div>
            <button type="button" className="rounded border border-border px-2 py-1 disabled:opacity-50"
              disabled={busy || (!expires && (!state.configured || state.paused))}
              aria-label={`${expires ? 'Revoke' : 'Allow for 24 hours:'} ${label}`}
              onClick={() => void change(kind, expires === null)}>
              {expires ? 'Revoke' : 'Allow for 24 hours'}
            </button>
          </div>
        ))}
        <div className="space-y-2 border-t border-border pt-2">
          <h5 className="font-medium">Calendar agent permission</h5>
          <p className="text-xs text-text-secondary">Allow one active agent to run read-only checks when eligible events on your reviewed calendar start.</p>
          <p role="status">
            {approvalStatus?.status === 'ready'
              ? approvalStatus.approval
                ? `${approvalStatus.approval.name} (${approvalStatus.approval.scope}) is approved until ${new Date(approvalStatus.approval.expiresAt).toLocaleString()}.`
                : 'No current calendar agent approval.'
              : approvalStatus?.status === 'unavailable'
                ? 'AskRex could not check current calendar agent approval.'
                : 'Checking calendar agent approval'}
          </p>
          {approvalStatus?.status === 'unavailable' && (
            <button type="button" className="rounded border border-border px-2 py-1"
              onClick={() => setReload(value => value + 1)}>Retry approval status</button>
          )}
          <label className="flex items-center justify-between gap-3">
            <span>Active agent</span>
            <select className="rounded border border-border bg-surface px-2 py-1"
              value={agent?.agentId ?? ''} disabled={busy || agents.length === 0}
              onChange={(event) => { setAgentId(event.target.value); setAgentConsent(null) }}>
              <option value="">Choose an agent</option>
              {agents.map(({ agentId: id, name, scope }) => (
                <option key={id} value={id}>{name} ({scope})</option>
              ))}
            </select>
          </label>
          <div className="flex flex-wrap gap-2">
            <button type="button" className="rounded border border-border px-2 py-1 disabled:opacity-50"
              disabled={busy || !agent || !state.monitorExpiresAt || state.paused}
              onClick={() => { if (agent) void changeAgent(agent) }}>Review permission</button>
            <button type="button" className="rounded border border-border px-2 py-1 disabled:opacity-50"
              disabled={busy} onClick={() => void changeAgent(null)}>Clear saved agent permission</button>
          </div>
          {agentConsent?.status === 'saved' && <p role="status">
            Permission saved. Expires {new Date(agentConsent.expiresAt).toLocaleString()}.
          </p>}
          {agentConsent?.status === 'cleared' && <p role="status">Calendar agent permission cleared.</p>}
          {agentConsent?.status === 'unavailable' && <p role="status">AskRex could not confirm calendar agent permission.</p>}
        </div>
      </>}
    </div>
  )
}

export function AgentWorkspaceAccess(): React.ReactElement {
  const [result, setResult] = useState<AgentWorkspacesResult | null>(null)
  const [busy, setBusy] = useState(false)
  const [refresh, setRefresh] = useState(0)
  const [monitorResult, setMonitorResult] = useState<AgentMonitorRegistrationResult | 'inbox_allowed' | 'inbox_revoked' | null>(null)
  const monitoring = useFocusedPermissionStatus(window.rex.getScheduledMonitoring, busy, refresh)
  const [memoryAgentId, setMemoryAgentId] = useState('')
  const [localAgentId, setLocalAgentId] = useState('')
  const [mcpScope, setMcpScope] = useState('')
  const [workspaceError, setWorkspaceError] = useState(false)
  const workspaceRequest = useRef<string | null>(null)
  const inventoryRequest = useRef<string | null>(null)
  const inventoryNeedsRefresh = useRef(true)
  const mounted = useRef(false)
  const granted = result?.status === 'ready' ? result.workspaces.filter(item => item.allowed) : []
  const visibleMcpScope = granted.some(item => item.scope === mcpScope) ? mcpScope : ''
  const memoryAgent = result?.status === 'ready'
    ? result.memoryAgents.find(agent => agent.agentId === memoryAgentId)
    : undefined
  const localAgents = result?.status === 'ready' ? result.localAgents ?? [] : []
  const localAgent = localAgents.find(agent => agent.agentId === localAgentId)
  const draftScopes = result?.status === 'ready' && result.definitionsAvailable
    ? result.workspaces.filter(workspace => workspace.allowed).map(workspace => workspace.scope) : []

  const retireInventory = useCallback((): void => {
    const request = inventoryRequest.current
    inventoryRequest.current = null
    if (request) void window.rex.cancelAgentWorkspaceList(request).catch(() => undefined)
  }, [])

  const reloadWorkspaces = useCallback(async (): Promise<void> => {
    if (!mounted.current) return
    inventoryNeedsRefresh.current = true
    if (document.hidden || !document.hasFocus()) return
    retireInventory()
    const request = crypto.randomUUID()
    inventoryRequest.current = request
    const current = (): boolean =>
      inventoryRequest.current === request && !document.hidden && document.hasFocus()
    try {
      const updated = await window.rex.listAgentWorkspaces(request)
      if (current()) {
        inventoryNeedsRefresh.current = false
        setResult(updated)
      }
    } catch {
      if (current()) {
        inventoryNeedsRefresh.current = false
        setResult({ status: 'unavailable' })
      }
    } finally {
      if (inventoryRequest.current === request) inventoryRequest.current = null
    }
  }, [retireInventory])

  useLayoutEffect(() => {
    mounted.current = true
    function refreshWhenActive(): void {
      if (inventoryNeedsRefresh.current && !inventoryRequest.current) void reloadWorkspaces()
    }
    function visibilityChanged(): void {
      if (!document.hidden) {
        refreshWhenActive()
        return
      }
      retireInventory()
      inventoryNeedsRefresh.current = true
      setResult(null)
      setMemoryAgentId('')
      setLocalAgentId('')
      setMcpScope('')
    }
    window.addEventListener('blur', retireInventory)
    window.addEventListener('focus', refreshWhenActive)
    document.addEventListener('visibilitychange', visibilityChanged)
    return () => {
      mounted.current = false
      retireInventory()
      window.removeEventListener('blur', retireInventory)
      window.removeEventListener('focus', refreshWhenActive)
      document.removeEventListener('visibilitychange', visibilityChanged)
    }
  }, [reloadWorkspaces, retireInventory])

  useEffect(() => {
    void reloadWorkspaces()
  }, [refresh, reloadWorkspaces])

  useLayoutEffect(() => () => {
    const request = workspaceRequest.current
    workspaceRequest.current = null
    if (request) void window.rex.cancelAgentDraftConfirmation(request).catch(() => undefined)
  }, [])

  async function createWorkspace(): Promise<void> {
    if (!mounted.current || document.hidden || !document.hasFocus() || workspaceRequest.current !== null) return
    const request = crypto.randomUUID()
    workspaceRequest.current = request
    setBusy(true)
    setWorkspaceError(false)
    try {
      const created = await window.rex.createFirstAgentWorkspace(request)
      if (workspaceRequest.current !== request) return
      if (created.status === 'unavailable') setWorkspaceError(true)
      if (created.status === 'created' || created.status === 'conflict') {
        await reloadWorkspaces()
      }
    } catch {
      if (workspaceRequest.current === request) setWorkspaceError(true)
    } finally {
      if (workspaceRequest.current === request) {
        workspaceRequest.current = null
        setBusy(false)
      }
    }
  }

  async function changeAccess(scope: string, allowed: boolean): Promise<void> {
    if (!mounted.current || document.hidden || !document.hasFocus() || workspaceRequest.current !== null) return
    const request = crypto.randomUUID()
    workspaceRequest.current = request
    setBusy(true)
    try {
      const value = await window.rex.setAgentWorkspaceAccess(scope, allowed, request)
      if (workspaceRequest.current !== request || value.status === 'cancelled') return
      if (value.status === 'saved') {
        setResult(null)
        await reloadWorkspaces()
      } else {
        invalidateWorkspaceChange()
      }
    } catch {
      if (workspaceRequest.current === request) invalidateWorkspaceChange()
    } finally {
      if (workspaceRequest.current === request) {
        workspaceRequest.current = null
        setBusy(false)
      }
    }

    function invalidateWorkspaceChange(): void {
      retireInventory()
      inventoryNeedsRefresh.current = document.hidden
      if (!document.hidden) setResult({ status: 'unavailable' })
    }
  }

  async function changeMonitor(id: string, action: 'schedule' | 'resume' | 'allow' | 'revoke', daily?: DailyMonitorTime): Promise<void> {
    if (!mounted.current || document.hidden || !document.hasFocus() || workspaceRequest.current !== null) return
    const request = crypto.randomUUID()
    workspaceRequest.current = request
    setBusy(true)
    setMonitorResult(null)
    try {
      const value = action === 'schedule' || action === 'resume'
        ? await window.rex.registerAgentMonitor(id, action === 'resume', request, daily)
        : await window.rex.setMonitorInboxConsent(id, action === 'allow', request)
      if (workspaceRequest.current !== request || value === 'cancelled') return
      setMonitorResult(value)
      setRefresh(previous => previous + 1)
    } catch {
      if (workspaceRequest.current === request) setMonitorResult('unavailable')
    } finally {
      if (workspaceRequest.current === request) {
        workspaceRequest.current = null
        setBusy(false)
      }
    }
  }

  async function changeMonitoring(allowed: boolean): Promise<void> {
    if (!mounted.current || document.hidden || !document.hasFocus() || workspaceRequest.current !== null) return
    const request = crypto.randomUUID()
    workspaceRequest.current = request
    setBusy(true)
    setMonitorResult(null)
    try {
      const updated = await window.rex.setScheduledMonitoring(allowed, request)
      if (workspaceRequest.current !== request || updated.status === 'cancelled') return
      if (updated.status === 'unavailable') setMonitorResult('unavailable')
      setRefresh(previous => previous + 1)
    } catch {
      if (workspaceRequest.current === request) setMonitorResult('unavailable')
    } finally {
      if (workspaceRequest.current === request) {
        workspaceRequest.current = null
        setBusy(false)
      }
    }
  }

  return (
    <div className="rounded-xl border border-border bg-surface-raised p-4">
      <h3 className="text-sm font-semibold text-text-primary">Agent workspace access</h3>
      <p className="mt-1 text-xs text-text-secondary">
        Choose where agents can run under your profile. Each agent still needs its own approval and permissions.
      </p>
      <div className="mt-3 space-y-2 text-sm" aria-busy={busy || result === null}>
        {result === null && <p role="status">Loading workspaces</p>}
        {result?.status === 'unavailable' && (
          <div className="flex items-center justify-between gap-3">
            <p role="status">AskRex could not confirm workspace access.</p>
            <button type="button" className="rounded border border-border px-2 py-1" onClick={() => {
              setResult(null)
              setRefresh((value) => value + 1)
            }}>Try again</button>
          </div>
        )}
        {result?.status === 'ready' && (
          <>
            {!result.definitionsAvailable && <p role="status">Agent definitions are unavailable. You can still remove existing access.</p>}
            {result.definitionsAvailable && result.workspaces.length === 0 && (
              <div className="space-y-2">
                <p>Create a private workspace to save your first agent draft.</p>
                <button type="button" disabled={busy} className="rounded border border-border px-2 py-1 disabled:opacity-50"
                  onClick={() => void createWorkspace()}>
                  Create private workspace
                </button>
                {workspaceError && <p role="status">AskRex could not confirm workspace creation.</p>}
              </div>
            )}
            {result.workspaces.map(({ scope, allowed }) => (
              <label key={scope} className="flex items-center justify-between gap-3 break-all">
                <span>{scope}</span>
                <input
                  type="checkbox"
                  checked={allowed}
                  disabled={busy}
                  onChange={(event) => void changeAccess(scope, event.target.checked)}
                />
              </label>
            ))}
          </>
        )}
        <AgentDraftLifecycle key={JSON.stringify(draftScopes)}
          agents={result?.status === 'ready' ? result.agentRevisions : undefined}
          memoryAgents={result?.status === 'ready' ? result.memoryAgents : undefined} scopes={draftScopes}
          disabled={busy} reload={reloadWorkspaces} />
        <CalendarPermissions agents={localAgents} workspaceBusy={busy} />
        <InboxAgentPermissions agents={localAgents} workspaceBusy={busy} />
        <HomeLightAgentPermission agents={localAgents} workspaceBusy={busy} />
        <RepositoryAgentPermission agents={localAgents} workspaceBusy={busy} />
        <TimerAgentPermission agents={localAgents} workspaceBusy={busy} />
        <FileAgentReview agents={result?.status === 'ready' ? result.agentRevisions ?? [] : []} workspaceBusy={busy} />
        {result?.status === 'ready' && result.memoryAgents.length > 0 && (
          <div className="space-y-2 border-t border-border pt-3">
            <h4 className="font-medium text-text-primary">Private agent memory</h4>
            <p className="text-xs text-text-secondary">
              A note gives this agent context during local, interactive turns. Keep passwords and other secrets out of notes.
            </p>
            <label className="flex items-center justify-between gap-3">
              <span>Agent</span>
              <select className="rounded border border-border bg-surface px-2 py-1"
                value={memoryAgent?.agentId ?? ''} disabled={busy}
                onChange={(event) => setMemoryAgentId(event.target.value)}>
                <option value="">Choose an agent</option>
                {result.memoryAgents.map(({ agentId, name, scope }) => (
                  <option key={agentId} value={agentId}>{name} ({scope})</option>
                ))}
              </select>
            </label>
            {memoryAgent && <AgentMemoryNote key={`${memoryAgent.agentId}:${memoryAgent.scope}`} agent={memoryAgent} />}
          </div>
        )}
        {localAgents.length > 0 && (
          <div className="space-y-2 border-t border-border pt-3">
            <h4 className="font-medium text-text-primary">Run a local agent</h4>
            <label className="flex items-center justify-between gap-3">
              <span>Local agent</span>
              <select
                className="rounded border border-border bg-surface px-2 py-1"
                value={localAgent?.agentId ?? ''}
                disabled={busy}
                onChange={(event) => setLocalAgentId(event.target.value)}
              >
                <option value="">Choose an agent</option>
                {localAgents.map(({ agentId, name, scope }) => (
                  <option key={agentId} value={agentId}>{name} ({scope})</option>
                ))}
              </select>
            </label>
            {localAgent && <DesktopAgentComposer key={`${localAgent.agentId}:${localAgent.scope}`} agent={localAgent} />}
          </div>
        )}
        {result?.status === 'ready' && !!result.agentRevisions?.length && (
          <AgentRunHistory agents={result.agentRevisions} disabled={busy} />
        )}
        {granted.length > 0 && (
          <div className="space-y-2 border-t border-border pt-3">
            <h4 className="font-medium text-text-primary">Disabled MCP drafts</h4>
            <label className="flex items-center justify-between gap-3">
              <span>Workspace</span>
              <select className="rounded border border-border bg-surface px-2 py-1"
                value={visibleMcpScope} disabled={busy} onChange={event => setMcpScope(event.target.value)}>
                <option value="">Choose a workspace</option>
                {granted.map(({ scope }) => <option key={scope} value={scope}>{scope}</option>)}
              </select>
            </label>
            {visibleMcpScope && <DisabledMcpDrafts key={visibleMcpScope} scope={visibleMcpScope} />}
          </div>
        )}
        <div className="space-y-2 border-t border-border pt-3">
          <h4 className="font-medium text-text-primary">Scheduled monitoring</h4>
          {monitoring === null && <p role="status">Loading monitoring permission</p>}
          {monitoring?.status === 'unavailable' && (
            <div className="flex items-center justify-between gap-3">
              <p role="status">AskRex could not confirm the monitoring permission.</p>
              <button type="button" className="rounded border border-border px-2 py-1"
                onClick={() => setRefresh(previous => previous + 1)}>Try again</button>
            </div>
          )}
          {monitoring?.status === 'ready' && (
            <>
              <p role="status">
                {monitoring.paused ? 'Unattended work is paused.'
                  : monitoring.expiresAt ? `Permission expiry: ${new Date(monitoring.expiresAt).toLocaleString()}`
                  : 'Scheduled monitoring is off.'}
              </p>
              {(monitoring.expiresAt || !monitoring.paused) && (
                <button
                  type="button"
                  className="rounded border border-border px-2 py-1"
                  disabled={busy}
                  onClick={() => void changeMonitoring(monitoring.expiresAt === null)}
                >
                  {monitoring.expiresAt ? 'Revoke monitoring' : 'Allow monitoring for 24 hours'}
                </button>
              )}
              {monitoring.expiresAt && !monitoring.paused && result?.status === 'ready'
                ? <>
                    <MonitorTimeZones />
                    {result.monitorCandidates.map(agent => (
                      <AgentMonitorSchedule key={agent.agentId} agent={agent} disabled={busy}
                        review={daily => void changeMonitor(agent.agentId, agent.paused ? 'resume' : 'schedule', daily)} />
                    ))}
                  </> : null}
            </>
          )}
          {result?.status === 'ready' && result.monitorInbox?.map(({ jobId, name, scope, expiresAt }) => (
            <div key={jobId} className="flex items-center justify-between gap-3 break-all">
              <span>
                {name} ({scope})
                {expiresAt && <span className="block text-xs text-text-secondary">Inbox notices until {new Date(expiresAt).toLocaleString()}</span>}
              </span>
              <button
                type="button"
                className="rounded border border-border px-2 py-1"
                disabled={busy || (!expiresAt && (monitoring?.status !== 'ready' || monitoring.paused))}
                onClick={() => void changeMonitor(jobId, expiresAt ? 'revoke' : 'allow')}
              >
                {expiresAt ? 'Turn off Inbox notices' : 'Allow Inbox notices'}
              </button>
            </div>
          ))}
          {monitorResult === 'scheduled' && <p role="status">Monitor schedule saved. You can manage it in Tasks.</p>}
          {monitorResult === 'resumed' && <p role="status">Monitoring resumed. See Tasks for the next run.</p>}
          {monitorResult === 'inbox_allowed' && <p role="status">Inbox notices allowed for 24 hours.</p>}
          {monitorResult === 'inbox_revoked' && <p role="status">Inbox notices turned off.</p>}
          {monitorResult === 'unavailable' && <p role="status">AskRex could not confirm the change.</p>}
        </div>
      </div>
    </div>
  )
}
