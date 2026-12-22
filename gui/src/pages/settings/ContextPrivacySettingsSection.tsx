import React, { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { useToast } from '../../components/ui/Toast'
import type { ContextPrivacyResponse } from '../../types/ipc'
import { AgentWorkspaceAccess } from './AgentWorkspaceAccess'
import { DeferredSuggestionReview } from './DeferredSuggestionReview'
import { DreamingConflictReview } from './DreamingConflictReview'

type PrivacyCommand =
  | 'set_source_context'
  | 'update_upload_policy'
  | 'set_location_assist'
  | 'set_location_share'
  | 'set_proactive_assistance'
  | 'set_contextual_daily_limit'
  | 'set_dreaming_consent'
  | 'set_commute_destination_consent'
  | 'reset_dreaming_checkpoint'

function sourceLabel(sourceId: string): string {
  const raw = sourceId.split(':').at(-1) ?? sourceId
  return raw
    .replaceAll('_', ' ')
    .replaceAll('-', ' ')
    .replace(/\b\w/g, (letter) => letter.toUpperCase())
}

export function ContextPrivacySettingsSection(): React.ReactElement {
  const addToast = useToast()
  const [state, setState] = useState<ContextPrivacyResponse | null>(null)
  const [loading, setLoading] = useState(true)
  const [busy, setBusy] = useState(false)
  const [shareRecipient, setShareRecipient] = useState('')
  const visitOpen = useRef(false)
  const mutationPending = useRef(false)

  useLayoutEffect(() => {
    visitOpen.current = true
    return () => { visitOpen.current = false }
  }, [])

  const load = useCallback(async (): Promise<void> => {
    setLoading(true)
    try {
      const result = await window.rex.getContextPrivacy()
      if (!result.ok) throw new Error(result.error ?? 'Privacy settings are unavailable')
      setState(result)
    } catch (error) {
      addToast(`Context & Privacy: ${String(error)}`, 'error')
    } finally {
      setLoading(false)
    }
  }, [addToast])

  useEffect(() => {
    void load()
  }, [load])

  const connectedSources = useMemo(
    () =>
      (state?.sources ?? []).filter(
        (source) => source.source_type !== 'upload' && source.source_type !== 'location'
      ),
    [state]
  )

  async function mutate(command: PrivacyCommand, payload: Record<string, unknown>): Promise<void> {
    if (!visitOpen.current || mutationPending.current) return
    mutationPending.current = true
    setBusy(true)
    try {
      const result = await window.rex.updateContextPrivacy(command, payload)
      if (!result.ok) throw new Error(result.error ?? 'Privacy setting could not be changed')
      if (command === 'set_commute_destination_consent') {
        const enabled = result.commute_destination_consent
        if (typeof enabled !== 'boolean') throw new Error('Could not confirm commute destination sharing')
        setState(current => current && ({
          ...current,
          commute_destination_consents: current.commute_destination_consents?.map(choice =>
            choice.source_id === payload.source_id ? { ...choice, enabled } : choice
          )
        }))
      }
      if (command === 'reset_dreaming_checkpoint') addToast('Saved memory rehearsal progress cleared.', 'success')
      await load()
    } catch (error) {
      addToast(`Privacy setting: ${String(error)}`, 'error')
    } finally {
      mutationPending.current = false
      setBusy(false)
    }
  }

  if (loading && !state) {
    return <div className="p-6 text-sm text-text-secondary">Loading privacy settings…</div>
  }
  if (!state) {
    return <div className="p-6 text-sm text-text-secondary">Privacy settings are unavailable.</div>
  }

  return (
    <section className="max-w-3xl space-y-6 p-6">
      <div>
        <h2 className="text-lg font-semibold text-text-primary">Context & Privacy</h2>
        <p className="mt-1 text-sm text-text-secondary">
          Control what Rex may use to help you. These choices belong to your profile only.
        </p>
      </div>

      <div className="rounded-xl border border-border bg-surface-raised p-4">
        <div className="flex items-start justify-between gap-4">
          <div>
            <h3 className="text-sm font-semibold text-text-primary">Proactive assistance</h3>
            <p className="mt-1 text-xs text-text-secondary">
              Let Rex notice useful next steps from context you have already allowed.
            </p>
          </div>
          <input
            aria-label="Proactive assistance"
            type="checkbox"
            checked={Boolean(state.proactive_assistance)}
            disabled={busy}
            onChange={(event) =>
              void mutate('set_proactive_assistance', { enabled: event.target.checked })
            }
          />
        </div>
        <label className="mt-3 flex items-center justify-between gap-4 text-sm text-text-primary">
          Daily suggestion limit
          <select
            value={state.contextual_daily_limit ?? 2}
            disabled={!state.proactive_assistance || busy || loading}
            className="rounded-lg border border-border bg-bg px-2 py-2"
            onChange={(event) =>
              void mutate('set_contextual_daily_limit', { limit: Number(event.target.value) })
            }
          >
            <option value={1}>One per day</option>
            <option value={2}>Two per day</option>
          </select>
        </label>
        {(state.commute_destination_consents ?? []).map(choice => (
          <label key={choice.source_id} className="mt-3 flex items-center justify-between gap-4 text-sm text-text-primary">
            <span>
              Share the next calendar destination with {choice.provider_id} for {choice.kind} advice
            </span>
            <input
              type="checkbox"
              checked={choice.enabled}
              disabled={busy || loading}
              onChange={event => void mutate('set_commute_destination_consent', {
                source_id: choice.source_id,
                enabled: event.target.checked
              })}
            />
          </label>
        ))}
        {state.proactive_assistance && !busy && !loading && <DeferredSuggestionReview />}
      </div>
      {typeof state.dreaming_consent === 'boolean' && (
        <div className="space-y-3 rounded-xl border border-border bg-surface-raised p-4">
          <label className="flex items-start justify-between gap-4">
            <span>
              <span className="block text-sm font-semibold text-text-primary">Private memory rehearsal</span>
              <span className="mt-1 block text-xs text-text-secondary">
                Allow a local check for duplicate memories and possible disagreements. It preserves your original memories and automatic runs are disabled.
              </span>
            </span>
            <input
              type="checkbox"
              checked={state.dreaming_consent}
              disabled={busy}
              onChange={(event) => void mutate('set_dreaming_consent', { enabled: event.target.checked })}
            />
          </label>
          {state.dreaming_consent && !busy && !loading && <DreamingConflictReview />}
          {!state.dreaming_consent && (
            <button
              type="button"
              className="rounded-md border border-border px-3 py-1.5 text-sm text-text-primary disabled:opacity-50"
              disabled={busy || loading}
              onClick={() => void mutate('reset_dreaming_checkpoint', {})}
            >
              Clear saved rehearsal progress
            </button>
          )}
        </div>
      )}
      <AgentWorkspaceAccess />
      <div className="rounded-xl border border-border bg-surface-raised p-4">
        <h3 className="text-sm font-semibold text-text-primary">Connected context</h3>
        <p className="mt-1 text-xs text-text-secondary">
          Choose which connected sources Rex may use in ordinary future conversations.
        </p>
        <div className="mt-4 space-y-3">
          {connectedSources.length === 0 && (
            <div className="text-xs text-text-secondary">No connected context sources yet.</div>
          )}
          {connectedSources.map((source) => (
            <label key={source.source_id} className="flex items-center justify-between gap-4">
              <span>
                <span className="block text-sm text-text-primary">{sourceLabel(source.source_id)}</span>
                <span className="block text-xs text-text-secondary">
                  {source.source_id === 'memory:procedural_memory'
                    ? 'Names of verified read-only procedures for private local conversations'
                    : `Connected ${source.source_type}`}
                </span>
              </span>
              <span className="flex items-center gap-2 text-xs text-text-secondary">
                Use this in future conversations
                <input
                  type="checkbox"
                  checked={source.context_enabled}
                  disabled={busy || !source.mutable}
                  onChange={(event) =>
                    void mutate('set_source_context', {
                      source_id: source.source_id,
                      enabled: event.target.checked
                    })
                  }
                />
              </span>
            </label>
          ))}
        </div>
      </div>
      <div className="rounded-xl border border-border bg-surface-raised p-4">
        <h3 className="text-sm font-semibold text-text-primary">Uploaded information</h3>
        <p className="mt-1 text-xs text-text-secondary">
          Decide whether each file may shape future context and who may use it.
        </p>
        <div className="mt-4 space-y-4">
          {(state.uploads ?? []).length === 0 && (
            <div className="text-xs text-text-secondary">No owned uploads yet.</div>
          )}
          {(state.uploads ?? []).map((upload) => (
            <div key={upload.doc_id} className="rounded-lg border border-border p-3">
              <div className="text-sm font-medium text-text-primary">{upload.title}</div>
              <div className="mt-3 grid gap-3 sm:grid-cols-2">
                <label className="text-xs text-text-secondary">
                  Who can use this
                  <select
                    value={upload.audience_scope}
                    disabled={busy}
                    onChange={(event) =>
                      void mutate('update_upload_policy', {
                        doc_id: upload.doc_id,
                        audience_scope: event.target.value,
                        context_enabled: upload.context_enabled
                      })
                    }
                    className="mt-1 w-full rounded-lg border border-border bg-bg px-2 py-2"
                  >
                    <option value="private">Private to me</option>
                    <option value="household">Shared household</option>
                  </select>
                </label>
                <label className="flex items-center gap-2 text-xs text-text-secondary sm:self-end sm:pb-2">
                  <input
                    type="checkbox"
                    checked={upload.context_enabled}
                    disabled={busy}
                    onChange={(event) =>
                      void mutate('update_upload_policy', {
                        doc_id: upload.doc_id,
                        audience_scope: upload.audience_scope,
                        context_enabled: event.target.checked
                      })
                    }
                  />
                  Use this in future conversations
                </label>
              </div>
            </div>
          ))}
        </div>
      </div>

      <div className="rounded-xl border border-border bg-surface-raised p-4">
        <h3 className="text-sm font-semibold text-text-primary">Location</h3>
        <label className="mt-3 flex items-center justify-between gap-4 text-sm text-text-primary">
          <span>
            Use my location to help me
            <span className="mt-1 block text-xs text-text-secondary">
              Used only when a task or enabled proactive rule needs it.
            </span>
          </span>
          <input
            aria-label="Use my location to help me"
            type="checkbox"
            checked={Boolean(state.location?.location_assist)}
            disabled={busy}
            onChange={(event) =>
              void mutate('set_location_assist', { enabled: event.target.checked })
            }
          />
        </label>

        <div className="mt-5 border-t border-border pt-4">
          <div className="text-sm font-medium text-text-primary">Share my location with</div>
          <p className="mt-1 text-xs text-text-secondary">
            This is separate from location assistance. Add only a person you want Rex to tell.
          </p>
          <div className="mt-3 flex gap-2">
            <input
              aria-label="Location share recipient"
              value={shareRecipient}
              onChange={(event) => setShareRecipient(event.target.value)}
              placeholder="User ID"
              className="min-w-0 flex-1 rounded-lg border border-border bg-bg px-3 py-2 text-sm"
            />
            <button
              type="button"
              disabled={busy || !shareRecipient.trim()}
              onClick={() => {
                const recipient = shareRecipient.trim()
                setShareRecipient('')
                void mutate('set_location_share', {
                  recipient_user_id: recipient,
                  enabled: true
                })
              }}
              className="rounded-lg bg-accent px-3 py-2 text-sm font-medium text-white disabled:opacity-50"
            >
              Add
            </button>
          </div>
          <div className="mt-3 flex flex-wrap gap-2">
            {(state.location?.shared_with ?? []).map((recipient) => (
              <button
                type="button"
                key={recipient}
                disabled={busy}
                onClick={() =>
                  void mutate('set_location_share', {
                    recipient_user_id: recipient,
                    enabled: false
                  })
                }
                className="rounded-full border border-border px-3 py-1 text-xs text-text-secondary"
              >
                {recipient} ×
              </button>
            ))}
          </div>
        </div>
      </div>
    </section>
  )
}
